"""
NEX Agent Runtime — Execution Coordinator Service.

Manages execution lifecycle, atomic distributed claims, background tasks,
bounded timeouts, cooperative cancellation, and reporting back to Django.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from typing import Any

import httpx
from app.agents.events import runtime_event_publisher
from app.core.claims import (
    ExecutionClaimManager,
)
from app.core.config import settings
from app.core.http_client import get_http_client_instance
from app.core.logging import correlation_id_ctx, get_correlation_id
from app.core.redis import get_redis_client
from app.workflows.base import WorkflowResult
from app.workflows.context import WorkflowContext
from app.workflows.registry import workflow_registry

logger = logging.getLogger("agent_runtime.coordinator")


class ExecutionCoordinator:
    """
    Coordinates agent run execution on FastAPI:
      - Validates commands and registers execution tasks.
      - Acquires atomic distributed claims in Redis DB 1.
      - Renews leases periodically during active execution.
      - Enforces bounded timeouts and cooperative cancellation.
      - Reports lifecycle status and results back to Django.
      - Guarantees claim cleanup and terminal caching.
    """

    def __init__(self) -> None:
        self._worker_id = f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        # In-memory registry of active local tasks: run_id -> (asyncio.Task, WorkflowContext, owner_token)
        self._active_tasks: dict[str, tuple[asyncio.Task[None], WorkflowContext, str]] = {}

    async def _get_claim_manager(self) -> ExecutionClaimManager:
        redis_client = await get_redis_client()
        return ExecutionClaimManager(redis_client)

    async def request_execution(
        self,
        *,
        run_id: str,
        command: str,
        task_description: str = "",
        target_path: str = "",
        repository_id: str | None = None,
        commit_sha: str | None = None,
        config: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        dispatch_id: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Validate execution request, acquire distributed claim, and start background execution task.

        Returns:
            dict containing acceptance metadata and attempt ID.

        Raises:
            WorkflowNotImplementedError: if command is valid but handler is not registered.
            InvalidWorkflowCommandError: if command is not recognized.
            ClaimAlreadyActiveError: if run is already executing.
            ClaimTerminalError: if run has already reached terminal status.
            DependencyUnavailableError: if Redis is unreachable (fail-closed).
        """
        cid = correlation_id or get_correlation_id()
        cmd = command.strip().lower()

        # 1. Resolve workflow handler before claiming resources
        workflow = workflow_registry.get(cmd)

        # 2. Acquire atomic claim in Redis DB 1
        claim_mgr = await self._get_claim_manager()
        attempt_id = dispatch_id or uuid.uuid4().hex
        owner_token = f"{self._worker_id}:{attempt_id}:{time.time()}"

        await claim_mgr.acquire_claim(
            run_id=run_id,
            command=cmd,
            attempt_id=attempt_id,
            owner_token=owner_token,
            correlation_id=cid,
        )

        # 3. Create workflow execution context
        raw_cfg = dict(config) if isinstance(config, dict) else {}
        extracted_uid = raw_cfg.pop("_nex_user_id", None)
        ctx = WorkflowContext(
            run_id=run_id,
            command=cmd,
            task_description=task_description,
            target_path=target_path,
            repository_id=repository_id,
            commit_sha=commit_sha,
            user_id=str(extracted_uid) if extracted_uid else None,
            config=raw_cfg,
            correlation_id=cid,
            attempt_id=attempt_id,
        )

        # 4. Schedule background execution task
        effective_timeout = min(
            max(
                timeout_seconds or settings.default_execution_timeout_seconds,
                settings.min_execution_timeout_seconds,
            ),
            settings.max_execution_timeout_seconds,
        )

        task = asyncio.create_task(
            self._execute_lifecycle(
                ctx=ctx,
                owner_token=owner_token,
                claim_mgr=claim_mgr,
                workflow=workflow,
                effective_timeout=effective_timeout,
            ),
            name=f"agent-run-{run_id}-{attempt_id}",
        )

        self._active_tasks[run_id] = (task, ctx, owner_token)

        logger.info(
            "Scheduled execution for run '%s' [command=%s, attempt=%s, timeout=%.1fs, cid=%s]",
            run_id,
            cmd,
            attempt_id,
            effective_timeout,
            cid,
        )

        return {
            "run_id": run_id,
            "status": "accepted",
            "attempt_id": attempt_id,
            "command": cmd,
            "message": "Execution started.",
        }

    async def _execute_lifecycle(
        self,
        *,
        ctx: WorkflowContext,
        owner_token: str,
        claim_mgr: ExecutionClaimManager,
        workflow: Any,
        effective_timeout: float,
    ) -> None:
        """
        Background task orchestrating execution, renewal, timeout, and terminal reporting.
        """
        token = correlation_id_ctx.set(ctx.correlation_id)
        run_id = ctx.run_id
        terminal_status = "failed"
        renewal_task: asyncio.Task[None] | None = None

        try:
            # a. Start background lease renewal loop
            renewal_task = asyncio.create_task(
                self._lease_renewal_loop(
                    run_id=run_id,
                    owner_token=owner_token,
                    claim_mgr=claim_mgr,
                    cancel_event=ctx.cancellation_event,
                )
            )

            # b. Report RUNNING state to Django backend
            await self._report_to_django(
                run_id=run_id,
                payload={
                    "status": "running",
                    "attempt_id": ctx.attempt_id,
                    "metadata": {"worker_id": self._worker_id},
                },
                correlation_id=ctx.correlation_id,
            )

            # c. Execute workflow with bounded timeout
            logger.info("Executing workflow '%s' for run '%s'", ctx.command, run_id)
            wf_result: WorkflowResult = await asyncio.wait_for(
                workflow.execute(ctx),
                timeout=effective_timeout,
            )

            # d. Map workflow result to terminal state
            if wf_result.status == "completed" and wf_result.success:
                terminal_status = "completed"
                await self._report_to_django(
                    run_id=run_id,
                    payload={
                        "status": "completed",
                        "attempt_id": ctx.attempt_id,
                        "result": wf_result.result or {},
                    },
                    correlation_id=ctx.correlation_id,
                )
            elif wf_result.status == "waiting_approval":
                terminal_status = "waiting_approval"
                await self._report_to_django(
                    run_id=run_id,
                    payload={
                        "status": "waiting_approval",
                        "attempt_id": ctx.attempt_id,
                        "result": wf_result.result or {},
                    },
                    correlation_id=ctx.correlation_id,
                )
            elif wf_result.status == "cancelled" or ctx.is_cancelled():
                terminal_status = "cancelled"
                await self._report_to_django(
                    run_id=run_id,
                    payload={
                        "status": "cancelled",
                        "attempt_id": ctx.attempt_id,
                        "error": wf_result.error or {"code": "cancelled", "message": "Execution was cancelled."},
                    },
                    correlation_id=ctx.correlation_id,
                )
            else:
                terminal_status = "failed"
                await self._report_to_django(
                    run_id=run_id,
                    payload={
                        "status": "failed",
                        "attempt_id": ctx.attempt_id,
                        "error": wf_result.error or {"code": "execution_failed", "message": "Workflow reported failure."},
                    },
                    correlation_id=ctx.correlation_id,
                )

        except TimeoutError:
            logger.error("Execution for run '%s' timed out after %.1fs", run_id, effective_timeout)
            terminal_status = "failed"
            await self._report_to_django(
                run_id=run_id,
                payload={
                    "status": "failed",
                    "attempt_id": ctx.attempt_id,
                    "error": {
                        "code": "EXECUTION_TIMEOUT",
                        "message": f"Execution timed out after {effective_timeout:.0f} seconds.",
                    },
                },
                correlation_id=ctx.correlation_id,
            )

        except asyncio.CancelledError:
            logger.info("Execution task for run '%s' cancelled", run_id)
            terminal_status = "cancelled"
            await self._report_to_django(
                run_id=run_id,
                payload={
                    "status": "cancelled",
                    "attempt_id": ctx.attempt_id,
                    "error": {"code": "cancelled", "message": "Execution was cancelled."},
                },
                correlation_id=ctx.correlation_id,
            )

        except Exception as exc:
            logger.exception("Unhandled error executing workflow for run '%s': %s", run_id, exc)
            terminal_status = "failed"
            await self._report_to_django(
                run_id=run_id,
                payload={
                    "status": "failed",
                    "attempt_id": ctx.attempt_id,
                    "error": {
                        "code": "INTERNAL_EXECUTION_ERROR",
                        "message": f"Execution failed: {str(exc)[:256]}",
                    },
                },
                correlation_id=ctx.correlation_id,
            )

        finally:
            # 1. Stop lease renewal
            if renewal_task and not renewal_task.done():
                renewal_task.cancel()
                try:
                    await renewal_task
                except asyncio.CancelledError:
                    pass

            # 2. Release Redis claim with terminal caching
            await claim_mgr.release_claim(
                run_id=run_id,
                owner_token=owner_token,
                terminal_status=terminal_status,
            )

            # 3. Clear cancellation signal
            await claim_mgr.clear_cancellation_signal(run_id)

            # 4. Remove active task record
            self._active_tasks.pop(run_id, None)

            correlation_id_ctx.reset(token)
            logger.info("Finished lifecycle coordination for run '%s' [status=%s]", run_id, terminal_status)

    async def _lease_renewal_loop(
        self,
        *,
        run_id: str,
        owner_token: str,
        claim_mgr: ExecutionClaimManager,
        cancel_event: asyncio.Event,
    ) -> None:
        """Periodic background loop renewing the active execution lease."""
        interval = settings.execution_lease_renewal_interval_seconds
        while not cancel_event.is_set():
            await asyncio.sleep(interval)
            renewed = await claim_mgr.renew_claim(run_id=run_id, owner_token=owner_token)
            if not renewed:
                logger.error("Lost execution claim lease for run '%s'. Signalling cancellation.", run_id)
                cancel_event.set()
                break

    async def cancel_execution(self, run_id: str) -> dict[str, Any]:
        """
        Request cancellation of an active execution. Idempotent.
        """
        claim_mgr = await self._get_claim_manager()

        # 1. Set ephemeral cancellation signal in Redis for all workers
        await claim_mgr.set_cancellation_signal(run_id)

        # 2. Emit cancellation requested event
        await runtime_event_publisher.emit(
            run_id=run_id,
            event_type="run.cancellation.requested",
            severity="warning",
            message=f"Cancellation requested for active run '{run_id}'",
        )

        # 3. Check local task registry
        active = self._active_tasks.get(run_id)
        if active:
            task, ctx, _ = active
            logger.info("Signalling cooperative cancellation on local task for run '%s'", run_id)
            ctx.cancellation_event.set()

        return {
            "run_id": run_id,
            "status": "cancellation_requested",
            "message": "Cancellation signal delivered.",
        }

    async def resume_execution(
        self,
        *,
        run_id: str,
        approved: bool,
        reason: str = "",
        actor_id: str = "",
        command: str = "inspect",
        correlation_id: str | None = None,
        explicit_risk_acknowledged: bool = False,
        allow_deletions: bool = False,
        extra_decision: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Resume an execution that was paused in 'waiting_approval' status.

        If approved=False:
            Emits rejection event, notifies Django that run is cancelled, releases claim.
        If approved=True:
            Acquires execution claim, updates LangGraph checkpoint state with approval decision,
            spawns execution worker task to continue graph processing.
        """
        cid = correlation_id or get_correlation_id()
        claim_mgr = await self._get_claim_manager()

        if not approved:
            logger.info("Human approval rejected for run '%s' by actor '%s'", run_id, actor_id)
            await runtime_event_publisher.emit(
                run_id=run_id,
                event_type="run.approval.rejected",
                workflow=command,
                severity="warning",
                message=f"Human approval rejected for run '{run_id}' by reviewer",
                correlation_id=cid,
                data={"actor_id": actor_id, "reason": reason},
            )
            await self._report_to_django(
                run_id=run_id,
                payload={
                    "status": "cancelled",
                    "error": {
                        "code": "approval_rejected",
                        "message": f"Operation rejected by reviewer: {reason}" if reason else "Operation was rejected by human reviewer.",
                        "rejected_by": actor_id,
                    },
                },
                correlation_id=cid,
            )
            await claim_mgr.release_claim(
                run_id=run_id,
                owner_token="",
                terminal_status="cancelled",
            )
            return {
                "run_id": run_id,
                "status": "cancelled",
                "message": "Approval rejected. Run cancelled.",
            }

        # Approval granted: re-acquire execution claim in Redis DB 1
        cmd = command.strip().lower()
        attempt_id = f"resume-{uuid.uuid4().hex[:8]}"
        owner_token = f"{self._worker_id}:{attempt_id}:{time.time()}"

        await claim_mgr.acquire_claim(
            run_id=run_id,
            command=cmd,
            attempt_id=attempt_id,
            owner_token=owner_token,
            correlation_id=cid,
        )

        # Resolve workflow handler
        workflow = workflow_registry.get(cmd)

        # Update LangGraph checkpoint with approval decision
        try:
            from datetime import UTC, datetime
            if hasattr(workflow, "graph") and hasattr(workflow.graph, "aupdate_state"):
                config = {"configurable": {"thread_id": run_id}}
                mcp_approval_id = None
                as_node = None
                pending_action = None
                if hasattr(workflow.graph, "aget_state"):
                    try:
                        snap = await workflow.graph.aget_state(config)
                        snap_values = getattr(snap, "values", None)
                        if isinstance(snap_values, dict):
                            pending = snap_values.get("pending_approval")
                            if isinstance(pending, dict):
                                mcp_approval_id = pending.get("approval_id")
                                pending_action = pending.get("action")
                                if not getattr(snap, "next", ()):
                                    as_node = pending.get("resume_as_node")
                    except Exception:
                        pass

                decision_payload: dict[str, Any] = {
                    "approved": True,
                    "actor_id": actor_id,
                    "reason": reason,
                    "decided_at": datetime.now(UTC).isoformat(),
                    "explicit_risk_acknowledged": bool(explicit_risk_acknowledged),
                    "allow_deletions": bool(allow_deletions),
                }
                if isinstance(extra_decision, dict):
                    for key in (
                        "decision_type",
                        "request_changes",
                        "comments",
                        "delivery_mode",
                        "branch_name",
                        "commit_message",
                        "pr_title",
                        "pr_body",
                    ):
                        if key in extra_decision:
                            decision_payload[key] = extra_decision[key]
                if mcp_approval_id:
                    decision_payload["mcp_approval_id"] = str(mcp_approval_id)
                    decision_payload["approval_id"] = str(mcp_approval_id)
                if pending_action:
                    decision_payload["pending_action"] = str(pending_action)

                update_kwargs: dict[str, Any] = {
                    "config": config,
                    "values": {
                        "approval_decision": decision_payload,
                        "pending_approval": None,
                    },
                }
                if as_node and isinstance(as_node, str):
                    update_kwargs["as_node"] = as_node
                await workflow.graph.aupdate_state(**update_kwargs)
                logger.info("Updated LangGraph checkpoint for run '%s' with approval decision", run_id)
        except Exception as exc:
            logger.warning("Notice: Checkpoint update during resume skipped or handled internally: %s", exc)

        ctx = WorkflowContext(
            run_id=run_id,
            command=cmd,
            user_id=actor_id or None,
            attempt_id=attempt_id,
            correlation_id=cid,
            resume=True,
        )

        effective_timeout = settings.default_execution_timeout_seconds

        await self._report_to_django(
            run_id=run_id,
            payload={
                "status": "running",
                "attempt_id": attempt_id,
            },
            correlation_id=cid,
        )

        task = asyncio.create_task(
            self._execute_lifecycle(
                ctx=ctx,
                owner_token=owner_token,
                claim_mgr=claim_mgr,
                workflow=workflow,
                effective_timeout=effective_timeout,
            ),
            name=f"agent-run-{run_id}-{attempt_id}",
        )
        self._active_tasks[run_id] = (task, ctx, owner_token)

        return {
            "run_id": run_id,
            "status": "resumed",
            "attempt_id": attempt_id,
            "message": "Execution resumed after human authorization.",
        }

    async def get_execution_status(self, run_id: str) -> dict[str, Any] | None:
        """Fetch active execution state from Redis claim."""
        claim_mgr = await self._get_claim_manager()
        claim = await claim_mgr.get_claim(run_id)
        if not claim:
            return None

        is_cancelling = await claim_mgr.is_cancellation_signaled(run_id)
        return {
            "run_id": run_id,
            "attempt_id": claim.get("attempt_id", ""),
            "status": "cancelling" if is_cancelling else claim.get("status", "running"),
            "command": claim.get("command", ""),
            "started_at": claim.get("started_at"),
            "cancellation_requested": is_cancelling,
        }

    async def _report_to_django(
        self,
        *,
        run_id: str,
        payload: dict[str, Any],
        correlation_id: str = "",
    ) -> bool:
        """
        Report lifecycle update to Django internal endpoint with bounded retries.
        """
        client = await get_http_client_instance()
        url = f"/api/v1/internal/agent-runs/{run_id}/lifecycle/"
        headers = {
            "X-Correlation-Id": correlation_id or get_correlation_id(),
        }

        # Bounded retries for network resilience
        max_attempts = 3
        backoffs = [0.2, 0.5, 1.0]

        for attempt in range(max_attempts):
            try:
                res = await client.post(url, json=payload, headers=headers, timeout=5.0)
                if res.status_code in (200, 201):
                    return True
                logger.warning(
                    "Django rejected lifecycle report for run '%s' (HTTP %d, attempt %d/%d): %s",
                    run_id,
                    res.status_code,
                    attempt + 1,
                    max_attempts,
                    res.text[:256],
                )
            except (httpx.RequestError, OSError) as exc:
                logger.warning(
                    "Network error reporting lifecycle for run '%s' to Django (attempt %d/%d): %s",
                    run_id,
                    attempt + 1,
                    max_attempts,
                    exc,
                )

            if attempt < max_attempts - 1:
                await asyncio.sleep(backoffs[attempt])

        logger.error(
            "Failed to report lifecycle update to Django for run '%s' after %d attempts. Payload=%s",
            run_id,
            max_attempts,
            payload.get("status"),
        )
        return False


# Singleton coordinator instance
coordinator = ExecutionCoordinator()

