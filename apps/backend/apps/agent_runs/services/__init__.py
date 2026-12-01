"""NEX Agent Runs — Lifecycle Service.

Centralizes all AgentRun status transitions, timestamp management, event
recording, and audit logging. No view, serializer, or external module
should mutate run status directly.

Transition map:
    QUEUED      → RUNNING           (Phase 2 dispatch)
    QUEUED      → CANCELLED         (cancellation request)
    RUNNING     → COMPLETED         (Phase 2 success)
    RUNNING     → FAILED            (Phase 2 failure)
    RUNNING     → WAITING_APPROVAL  (Phase 2 approval gate)
    RUNNING     → CANCELLED         (cancellation during run)
    WAITING_APPROVAL → RUNNING      (Phase 2 approval granted)
    WAITING_APPROVAL → CANCELLED    (cancellation during approval wait)

Terminal states: COMPLETED, FAILED, CANCELLED — no further transitions.

Concurrency: all transitions use SELECT FOR UPDATE inside a transaction
to prevent race conditions between concurrent Django workers.

Phase 2 cancellation handoff:
    When a RUNNING run is cancelled, Phase 2 will add a call to:
        AgentRuntimeClient.post(f"/api/v1/tasks/{run.id}/cancel")
    This will signal the FastAPI agent runtime to abort the active workflow.
    See TODO comments in cancel_run() below.
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import transaction
from django.utils import timezone as django_timezone
from rest_framework.exceptions import ValidationError

from apps.audit_logs.models import SecurityAuditEvent

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Valid transition table
# ---------------------------------------------------------------------------

_VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "cancelled"}),
    "running": frozenset({"completed", "failed", "waiting_approval", "cancelled"}),
    "waiting_approval": frozenset({"running", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


class AgentRunLifecycleError(Exception):
    """Raised when an invalid lifecycle operation is attempted."""


class AgentRunLifecycleService:
    """
    Authoritative service for AgentRun lifecycle management.

    All public methods operate inside database transactions and enforce the
    valid transition map above. No external caller should call
    AgentRun.save() directly for status or timestamp changes.
    """

    @classmethod
    def create_run(
        cls,
        *,
        user: Any,
        command: str,
        title: str = "",
        task_description: str = "",
        source: str = "web",
        config: dict[str, Any] | None = None,
        target_path: str = "",
        commit_sha: str = "",
        repository: Any = None,
        correlation_id: str = "",
        request: Any = None,
    ) -> Any:
        """
        Create a new AgentRun in QUEUED status.

        Does NOT start execution — that is a Phase 2 concern.
        Records a 'created' AgentRunEvent and a SecurityAuditEvent.

        Returns:
            AgentRun: the newly created run record.
        """
        # Import here to avoid circular imports at module load
        from apps.agent_runs.models import AgentRun, AgentRunEvent

        with transaction.atomic():
            run = AgentRun.objects.create(
                user=user,
                command=command,
                title=title,
                task_description=task_description,
                source=source,
                config=config or {},
                target_path=target_path,
                commit_sha=commit_sha,
                repository=repository,
                status=AgentRun.Status.QUEUED,
            )

            cid = cls._resolve_correlation_id(correlation_id, request)

            cls._record_run_event(
                run=run,
                event_type=AgentRunEvent.EventType.CREATED,
                actor=user,
                metadata={
                    "command": command,
                    "source": source,
                    "has_repository": repository is not None,
                    "has_target_path": bool(target_path),
                },
                correlation_id=cid,
            )

        # Audit event outside the atomic block to avoid holding the lock
        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.AGENT_RUN_CREATED,
            user=user,
            request=request,
            correlation_id=cid,
            metadata={
                "run_id": str(run.id),
                "command": command,
                "source": source,
            },
        )

        logger.info(
            "Agent run created",
            extra={
                "run_id": str(run.id),
                "command": command,
                "user_id": str(user.id),
                "source": source,
                "correlation_id": cid,
            },
        )

        return run

    @classmethod
    def cancel_run(
        cls,
        *,
        run: Any,
        actor: Any,
        correlation_id: str = "",
        request: Any = None,
    ) -> Any:
        """
        Cancel an eligible run atomically.

        Idempotent: if the run is already cancelled, returns it unchanged
        with no error.

        Raises:
            AgentRunLifecycleError: if the run is in a non-cancellable terminal state
                                    (completed or failed).

        Phase 2 TODO: when status was RUNNING, signal the FastAPI agent runtime:
            AgentRuntimeClient().post(f"/api/v1/tasks/{run.id}/cancel")
        """
        from apps.agent_runs.models import AgentRun, AgentRunEvent

        cid = cls._resolve_correlation_id(correlation_id, request)

        with transaction.atomic():
            # Re-fetch with row lock to prevent concurrent state mutations
            locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)

            # Idempotent: already cancelled — return cleanly
            if locked_run.status == AgentRun.Status.CANCELLED:
                logger.info(
                    "Cancel run requested on already-cancelled run (idempotent)",
                    extra={
                        "run_id": str(locked_run.id),
                        "user_id": str(actor.id),
                        "correlation_id": cid,
                    },
                )
                return locked_run

            # Terminal non-cancellable states
            if locked_run.status in {AgentRun.Status.COMPLETED, AgentRun.Status.FAILED}:
                raise AgentRunLifecycleError(
                    f"Cannot cancel run {locked_run.id} in terminal state '{locked_run.status}'."
                )

            prior_status = locked_run.status

            # Record cancellation_requested event before transitioning
            cls._record_run_event(
                run=locked_run,
                event_type=AgentRunEvent.EventType.CANCELLATION_REQUESTED,
                actor=actor,
                metadata={"prior_status": prior_status},
                correlation_id=cid,
            )

            # Apply cancellation
            now = django_timezone.now()
            locked_run.status = AgentRun.Status.CANCELLED
            locked_run.cancelled_at = now
            locked_run.completed_at = now
            locked_run.error = {
                "code": "cancelled_by_user",
                "message": "Run was cancelled by the user.",
                "cancelled_by": str(actor.id),
            }
            locked_run.save(
                update_fields=["status", "cancelled_at", "completed_at", "error", "updated_at"]
            )

            cls._record_run_event(
                run=locked_run,
                event_type=AgentRunEvent.EventType.CANCELLED,
                actor=actor,
                metadata={
                    "prior_status": prior_status,
                    "cancelled_by_user_id": str(actor.id),
                },
                correlation_id=cid,
            )

        # Audit event outside atomic block
        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.AGENT_RUN_CANCELLED,
            user=actor,
            request=request,
            correlation_id=cid,
            metadata={
                "run_id": str(locked_run.id),
                "command": locked_run.command,
                "prior_status": prior_status,
            },
        )

        logger.info(
            "Agent run cancelled",
            extra={
                "run_id": str(locked_run.id),
                "prior_status": prior_status,
                "user_id": str(actor.id),
                "correlation_id": cid,
            },
        )

        # Signal FastAPI execution coordinator if active
        try:
            from apps.api.runtime_client import runtime_client
            runtime_client.cancel_execution(str(locked_run.id), correlation_id=cid)
        except Exception as exc:
            logger.warning(
                "Notice: Runtime cancel signal skipped/failed for run %s: %s",
                locked_run.id,
                exc,
            )

        return locked_run

    @classmethod
    def resolve_approval(
        cls,
        *,
        run: Any,
        actor: Any,
        approved: bool,
        reason: str = "",
        correlation_id: str = "",
        request: Any = None,
    ) -> Any:
        """
        Resolve a pending human approval decision for a run in WAITING_APPROVAL status.

        If approved=True:
            Transitions run status from WAITING_APPROVAL -> RUNNING.
            Emits 'run.approval.granted' event.
            Notifies FastAPI runtime to resume LangGraph execution from checkpoint.
        If approved=False:
            Transitions run status from WAITING_APPROVAL -> CANCELLED.
            Emits 'run.approval.rejected' event.
            Notifies FastAPI runtime that execution is terminated.
        """
        from apps.agent_runs.models import AgentRun
        from apps.api.runtime_client import runtime_client

        cid = cls._resolve_correlation_id(correlation_id, request)

        with transaction.atomic():
            locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
            if locked_run.status != AgentRun.Status.WAITING_APPROVAL:
                raise AgentRunLifecycleError(
                    f"Run {locked_run.id} is not awaiting approval (current status: '{locked_run.status}')."
                )

            now = django_timezone.now()
            if approved:
                locked_run.status = AgentRun.Status.RUNNING
                locked_run.save(update_fields=["status", "updated_at"])
                cls._record_run_event(
                    run=locked_run,
                    event_type="run.approval.granted",
                    actor=actor,
                    metadata={"actor_id": str(actor.id), "reason": reason},
                    correlation_id=cid,
                )
            else:
                locked_run.status = AgentRun.Status.CANCELLED
                locked_run.completed_at = now
                locked_run.cancelled_at = now
                locked_run.error = {
                    "code": "approval_rejected",
                    "message": f"Operation rejected: {reason}" if reason else "Operation was rejected by reviewer.",
                    "rejected_by": str(actor.id),
                }
                locked_run.save(update_fields=["status", "cancelled_at", "completed_at", "error", "updated_at"])
                cls._record_run_event(
                    run=locked_run,
                    event_type="run.approval.rejected",
                    actor=actor,
                    metadata={"actor_id": str(actor.id), "reason": reason},
                    correlation_id=cid,
                )

        # Notify runtime outside atomic block
        try:
            runtime_client.resume_execution(
                run_id=str(locked_run.id),
                approved=approved,
                reason=reason,
                actor_id=str(actor.id),
                command=locked_run.command,
                correlation_id=cid,
            )
        except Exception as exc:
            logger.warning(
                "Notice: Runtime resume call failed/skipped for run %s: %s",
                locked_run.id,
                exc,
            )

        return locked_run

    @classmethod
    def dispatch_run(
        cls,
        *,
        run: Any,
        actor: Any = None,
        timeout_seconds: float | None = None,
        correlation_id: str = "",
        request: Any = None,
    ) -> dict[str, Any]:
        """
        Dispatch an eligible QUEUED run to the FastAPI Agent Runtime for execution.

        Validates that the run is in QUEUED status before dispatching.
        Calls AgentRuntimeClient.dispatch_execution().
        If accepted by FastAPI, returns the runtime acceptance response.
        """
        from apps.agent_runs.models import AgentRun
        from apps.api.runtime_client import runtime_client

        cid = cls._resolve_correlation_id(correlation_id, request)

        with transaction.atomic():
            locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
            if locked_run.status != AgentRun.Status.QUEUED:
                raise AgentRunLifecycleError(
                    f"Run {locked_run.id} cannot be dispatched from status '{locked_run.status}' (must be 'queued')."
                )

        repo_id = str(locked_run.repository.id) if locked_run.repository else None
        effective_timeout = timeout_seconds
        if effective_timeout is None and isinstance(locked_run.config, dict):
            effective_timeout = locked_run.config.get("timeout_seconds")

        dispatch_res = runtime_client.dispatch_execution(
            run_id=str(locked_run.id),
            command=locked_run.command,
            task_description=locked_run.task_description,
            target_path=locked_run.target_path,
            repository_id=repo_id,
            commit_sha=locked_run.commit_sha,
            config=locked_run.config or {},
            timeout_seconds=effective_timeout,
            correlation_id=cid,
        )

        logger.info(
            "Agent run dispatched to runtime",
            extra={
                "run_id": str(locked_run.id),
                "command": locked_run.command,
                "correlation_id": cid,
            },
        )
        return dispatch_res

    @classmethod
    def transition_to(
        cls,
        *,
        run: Any,
        new_status: str,
        actor: Any = None,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        correlation_id: str = "",
    ) -> Any:
        """
        Perform a validated status transition on the given run.

        Used by Phase 2 execution engine to advance run states.
        Automatically sets timestamp fields (started_at, completed_at) where
        appropriate. Raises AgentRunLifecycleError for invalid transitions.

        Args:
            run: AgentRun instance (will be re-fetched under lock).
            new_status: target status string from AgentRun.Status choices.
            actor: optional user performing this transition (None for system).
            result: optional structured result dictionary (for completed status).
            error: optional structured error dictionary (for failed/cancelled status).
            metadata: optional safe metadata to include in the run event.
            correlation_id: optional correlation ID string.

        Returns:
            AgentRun: the updated run after the transition.

        Raises:
            AgentRunLifecycleError: if the transition is not permitted.
        """
        from apps.agent_runs.models import AgentRun, AgentRunEvent

        with transaction.atomic():
            locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
            current = locked_run.status

            allowed = _VALID_TRANSITIONS.get(current, frozenset())
            if new_status not in allowed:
                raise AgentRunLifecycleError(
                    f"Invalid transition: {current!r} → {new_status!r}. "
                    f"Allowed from {current!r}: {sorted(allowed) or 'none (terminal state)'}."
                )

            now = django_timezone.now()
            update_fields = ["status", "updated_at"]

            locked_run.status = new_status

            if new_status == AgentRun.Status.RUNNING and not locked_run.started_at:
                locked_run.started_at = now
                update_fields.append("started_at")

            if new_status in {
                AgentRun.Status.COMPLETED,
                AgentRun.Status.FAILED,
                AgentRun.Status.CANCELLED,
            }:
                locked_run.completed_at = now
                update_fields.append("completed_at")
                # Context cleanup: purge raw file samples upon reaching terminal state
                try:
                    if hasattr(locked_run, "context") and locked_run.context is not None:
                        ctx = locked_run.context
                        if ctx.file_samples:
                            ctx.file_samples = []
                            ctx.save(update_fields=["file_samples", "updated_at"])
                except Exception as exc:
                    logger.warning(
                        "Error cleaning up context file samples for run %s: %s",
                        locked_run.id,
                        exc,
                    )

            if result is not None:
                locked_run.result = result
                update_fields.append("result")

            if error is not None:
                locked_run.error = error
                update_fields.append("error")

            locked_run.save(update_fields=update_fields)

            # Map status to event type
            event_type_map = {
                AgentRun.Status.RUNNING: AgentRunEvent.EventType.STARTED,
                AgentRun.Status.COMPLETED: AgentRunEvent.EventType.COMPLETED,
                AgentRun.Status.FAILED: AgentRunEvent.EventType.FAILED,
                AgentRun.Status.WAITING_APPROVAL: AgentRunEvent.EventType.APPROVAL_REQUIRED,
                AgentRun.Status.CANCELLED: AgentRunEvent.EventType.CANCELLED,
            }
            event_type = event_type_map.get(new_status)
            if event_type:
                cls._record_run_event(
                    run=locked_run,
                    event_type=event_type,
                    actor=actor,
                    metadata={**(metadata or {}), "prior_status": current},
                    correlation_id=correlation_id,
                )

        logger.info(
            "Agent run status transitioned",
            extra={
                "run_id": str(locked_run.id),
                "from_status": current,
                "to_status": new_status,
                "correlation_id": correlation_id,
            },
        )

        return locked_run

    @classmethod
    def resolve_approval(
        cls,
        *,
        run: Any,
        actor: Any,
        approved: bool,
        reason: str = "",
        correlation_id: str = "",
        request: Any = None,
    ) -> Any:
        """
        Resolve a pending human approval decision for a run in WAITING_APPROVAL status.

        If approved=True:
            Transitions run status from WAITING_APPROVAL -> RUNNING.
            Emits 'run.approval.granted' event.
            Notifies FastAPI runtime to resume LangGraph execution from checkpoint.
        If approved=False:
            Transitions run status from WAITING_APPROVAL -> CANCELLED.
            Emits 'run.approval.rejected' event.
            Notifies FastAPI runtime that execution is terminated.
        """
        from apps.agent_runs.models import AgentRun
        from apps.api.runtime_client import runtime_client

        cid = cls._resolve_correlation_id(correlation_id, request)

        with transaction.atomic():
            locked_run = AgentRun.objects.select_for_update().get(pk=run.pk)
            if locked_run.status != AgentRun.Status.WAITING_APPROVAL:
                raise AgentRunLifecycleError(
                    f"Run {locked_run.id} is not awaiting approval (current status: '{locked_run.status}')."
                )

            now = django_timezone.now()
            if approved:
                locked_run.status = AgentRun.Status.RUNNING
                locked_run.save(update_fields=["status", "updated_at"])
                cls._record_run_event(
                    run=locked_run,
                    event_type="run.approval.granted",
                    actor=actor,
                    metadata={"actor_id": str(actor.id), "reason": reason},
                    correlation_id=cid,
                )
            else:
                locked_run.status = AgentRun.Status.CANCELLED
                locked_run.completed_at = now
                locked_run.cancelled_at = now
                locked_run.error = {
                    "code": "approval_rejected",
                    "message": f"Operation rejected: {reason}" if reason else "Operation was rejected by reviewer.",
                    "rejected_by": str(actor.id),
                }
                locked_run.save(update_fields=["status", "cancelled_at", "completed_at", "error", "updated_at"])
                cls._record_run_event(
                    run=locked_run,
                    event_type="run.approval.rejected",
                    actor=actor,
                    metadata={"actor_id": str(actor.id), "reason": reason},
                    correlation_id=cid,
                )

        # Notify runtime outside atomic block
        try:
            runtime_client.resume_execution(
                run_id=str(locked_run.id),
                approved=approved,
                reason=reason,
                actor_id=str(actor.id),
                command=locked_run.command,
                correlation_id=cid,
            )
        except Exception as exc:
            logger.warning(
                "Notice: Runtime resume call failed/skipped for run %s: %s",
                locked_run.id,
                exc,
            )

        return locked_run

    # ── Private helpers ───────────────────────────────────────────────────────

    @classmethod
    def _record_run_event(
        cls,
        *,
        run: Any,
        event_type: str,
        actor: Any = None,
        metadata: dict[str, Any] | None = None,
        correlation_id: str = "",
        stage: str = "",
        message: str = "",
        severity: str = "info",
    ) -> Any:
        """Create an AgentRunEvent record via EventPublishingService."""
        from apps.agent_runs.services.events import EventPublishingService

        return EventPublishingService.record_event(
            run=run,
            event_type=event_type,
            data=metadata or {},
            severity=severity,
            message=message,
            source="backend",
            stage=stage,
            actor=actor,
            correlation_id=correlation_id,
        )

    @staticmethod
    def _resolve_correlation_id(correlation_id: str, request: Any) -> str:
        """Resolve correlation ID from explicit param or request context."""
        if correlation_id:
            return correlation_id
        if request is not None and hasattr(request, "correlation_id"):
            return request.correlation_id
        return "system-event"


from apps.agent_runs.services.events import EventPublishingService  # noqa: E402

__all__ = [
    "AgentRunLifecycleError",
    "AgentRunLifecycleService",
    "EventPublishingService",
]

