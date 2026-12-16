"""NEX Agent Runtime — Sandbox Execution Coordinator (Step 17).

Coordinates pre-execution Django authorization, Redis concurrency & idempotency
guards, non-blocking cancellation watching, Django persistent audit recording,
and real-time SSE lifecycle events.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from app.agents.events import runtime_event_publisher
from app.core.config import settings
from app.core.http_client import get_http_client_instance
from app.core.redis import get_redis_client
from app.sandbox.client import SandboxControllerClient
from app.sandbox.contracts import (
    CommandProfile,
    RuntimeProfile,
    SandboxOutcome,
    SandboxRunSpec,
    SandboxStatus,
    WorkspaceMode,
    WorkspaceSource,
)
from app.sandbox.exceptions import (
    SandboxAuthorizationError,
    SandboxControllerUnavailableError,
    SandboxRuntimeError,
)
from app.sandbox.quota import SandboxQuotaCoordinator

logger = logging.getLogger("agent_runtime.sandbox.manager")

_TERMINAL_STATES = frozenset(
    {
        SandboxStatus.SUCCEEDED.value,
        SandboxStatus.FAILED.value,
        SandboxStatus.TIMED_OUT.value,
        SandboxStatus.CANCELLED.value,
    }
)


class SandboxRuntimeManager:
    """Orchestrates authorized sandbox executions from Agent Runtime workflows."""

    def __init__(self, controller_client: SandboxControllerClient | None = None) -> None:
        self._controller = controller_client or SandboxControllerClient()

    async def _authorize_with_backend(
        self, spec: SandboxRunSpec, *, workflow_name: str = "test"
    ) -> None:
        client = await get_http_client_instance()
        payload: dict[str, Any] = {
            "user_id": spec.user_id,
            "repository_id": spec.repository_id,
            "agent_run_id": spec.run_id,
            "command_profile": spec.command_profile.value,
            "runtime_profile": spec.runtime_profile.value,
            "workspace_mode": spec.workspace_mode.value,
            "correlation_id": spec.correlation_id,
        }
        if spec.workspace_source != WorkspaceSource.CANONICAL:
            payload["workspace_source"] = spec.workspace_source.value
            payload["coding_run_id"] = spec.coding_run_id
        resp = await client.post(
            "/api/v1/internal/sandbox/authorize/",
            json=payload,
        )
        if resp.status_code >= 500:
            raise SandboxRuntimeError(
                "SANDBOX_AUTH_BACKEND_ERROR",
                f"Backend sandbox authorization failed ({resp.status_code}).",
                status_code=503,
            )
        data = resp.json() if resp.content else {}
        if resp.status_code != 200 or not data.get("allowed", False):
            reason = str(data.get("reason") or "Sandbox execution authorization denied.")
            await self._emit_event(
                run_id=spec.run_id,
                event_type="sandbox.denied",
                severity="warning",
                message=reason,
                data={"repository_id": spec.repository_id, "reason": reason},
                correlation_id=spec.correlation_id,
                workflow_name=workflow_name,
            )
            raise SandboxAuthorizationError(reason)

    async def _persist_record(self, payload: dict[str, Any]) -> None:
        try:
            client = await get_http_client_instance()
            await client.post("/api/v1/internal/sandbox/executions/", json=payload)
        except Exception as exc:
            logger.warning("Failed persisting sandbox record to Django: %s", exc)

    async def _emit_event(
        self,
        *,
        run_id: str,
        event_type: str,
        message: str,
        data: dict[str, Any] | None = None,
        severity: str = "info",
        correlation_id: str = "",
        workflow_name: str = "test",
    ) -> None:
        await runtime_event_publisher.emit(
            run_id=run_id,
            event_type=event_type,
            stage="sandbox",
            node="execute_in_sandbox",
            severity=severity,
            message=message,
            workflow=workflow_name,
            data=data or {},
            correlation_id=correlation_id,
        )

    async def _acquire_idempotency_and_slot(
        self,
        execution_id: str,
        user_id: str,
        *,
        run_id: str = "",
        owner_token: str = "",
    ) -> str:
        token = owner_token or f"owner-{uuid.uuid4().hex}"
        try:
            redis = await get_redis_client()
        except Exception as exc:
            logger.error("Redis unavailable acquiring sandbox slot [exec=%s]: %s", execution_id, exc)
            raise SandboxRuntimeError(
                "SANDBOX_COORDINATION_UNAVAILABLE",
                "Sandbox concurrency coordination service is unavailable.",
                status_code=503,
            ) from exc

        quota = SandboxQuotaCoordinator(redis)
        await quota.acquire(
            execution_id=execution_id,
            user_id=user_id,
            run_id=run_id,
            owner_token=token,
        )
        return token

    async def _renew_slot_loop(
        self,
        *,
        execution_id: str,
        user_id: str,
        run_id: str,
        owner_token: str,
        stop_event: asyncio.Event,
    ) -> None:
        interval = max(1.0, float(settings.sandbox_slot_renew_interval_seconds))
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:
                redis = await get_redis_client()
                quota = SandboxQuotaCoordinator(redis)
                renewed = await quota.renew(
                    execution_id=execution_id,
                    user_id=user_id,
                    run_id=run_id,
                    owner_token=owner_token,
                )
                if not renewed:
                    logger.warning(
                        "Sandbox slot lease renewal stopped (lost ownership) [exec=%s]",
                        execution_id,
                    )
                    return
            except Exception as exc:
                logger.warning("Sandbox slot lease renewal error [exec=%s]: %s", execution_id, exc)

    async def _release_slot(
        self,
        execution_id: str,
        user_id: str,
        *,
        owner_token: str = "",
    ) -> None:
        try:
            redis = await get_redis_client()
            quota = SandboxQuotaCoordinator(redis)
            await quota.release(
                execution_id=execution_id,
                user_id=user_id,
                owner_token=owner_token or execution_id,
            )
        except Exception as exc:
            logger.warning("Failed releasing sandbox slot [exec=%s]: %s", execution_id, exc)

    async def run(
        self,
        *,
        run_id: str,
        user_id: str,
        repository_id: str,
        runtime_profile: RuntimeProfile = RuntimeProfile.PYTHON,
        command_profile: CommandProfile = CommandProfile.PYTEST,
        extra_args: list[str] | None = None,
        target_path: str = "",
        workspace_mode: WorkspaceMode = WorkspaceMode.READ_ONLY,
        workspace_source: WorkspaceSource = WorkspaceSource.CANONICAL,
        coding_run_id: str = "",
        workflow_name: str = "test",
        timeout_seconds: int | None = None,
        correlation_id: str = "",
        cancellation_event: asyncio.Event | None = None,
    ) -> SandboxOutcome:
        """Authorize, invoke isolated sandbox container with cancellation support, and persist."""
        if not settings.sandbox_enabled:
            raise SandboxRuntimeError(
                "SANDBOX_DISABLED",
                "Docker code sandbox execution is disabled.",
                status_code=503,
            )

        exec_id = str(uuid.uuid4())
        eff_timeout = min(
            timeout_seconds or settings.sandbox_default_timeout_seconds,
            settings.sandbox_max_timeout_seconds,
        )

        spec = SandboxRunSpec(
            execution_id=exec_id,
            run_id=run_id,
            user_id=user_id,
            repository_id=repository_id,
            correlation_id=correlation_id,
            runtime_profile=runtime_profile,
            command_profile=command_profile,
            extra_args=list(extra_args or []),
            target_path=target_path,
            workspace_mode=workspace_mode,
            workspace_source=workspace_source,
            coding_run_id=coding_run_id,
            timeout_seconds=eff_timeout,
            memory_mb=settings.sandbox_default_memory_mb,
            cpu_cores=settings.sandbox_default_cpu_cores,
            pids_limit=settings.sandbox_default_pids_limit,
            wait_for_completion=False,
        )

        await self._authorize_with_backend(spec, workflow_name=workflow_name)
        owner_token = await self._acquire_idempotency_and_slot(
            exec_id,
            user_id,
            run_id=run_id,
        )
        stop_renew = asyncio.Event()
        renew_task = asyncio.create_task(
            self._renew_slot_loop(
                execution_id=exec_id,
                user_id=user_id,
                run_id=run_id,
                owner_token=owner_token,
                stop_event=stop_renew,
            )
        )

        try:
            await self._emit_event(
                run_id=run_id,
                event_type="sandbox.queued",
                message=f"Queued isolated {runtime_profile.value} sandbox ({command_profile.value}).",
                data={"execution_id": exec_id, "command_profile": command_profile.value},
                correlation_id=correlation_id,
                workflow_name=workflow_name,
            )

            outcome = await self._controller.start_execution(spec)
            await self._persist_record(outcome.model_dump(mode="json"))

            if outcome.status == SandboxStatus.CREATING.value:
                await self._emit_event(
                    run_id=run_id,
                    event_type="sandbox.creating",
                    message=f"Preparing clean-room sandbox container [profile={command_profile.value}].",
                    data={"execution_id": exec_id, "image_ref": outcome.image_ref},
                    correlation_id=correlation_id,
                    workflow_name=workflow_name,
                )

            started_emitted = outcome.status == SandboxStatus.RUNNING.value
            if started_emitted:
                await self._emit_event(
                    run_id=run_id,
                    event_type="sandbox.started",
                    message=f"Disposable sandbox container started [profile={command_profile.value}].",
                    data={"execution_id": exec_id, "image_ref": outcome.image_ref},
                    correlation_id=correlation_id,
                    workflow_name=workflow_name,
                )

            # Poll controller while honoring cooperative cancellation, hard deadline, and brief restart tolerance.
            poll_interval = 0.25
            deadline = asyncio.get_running_loop().time() + float(eff_timeout) + 25.0
            cancel_sent = False
            transient_poll_errors = 0

            while outcome.status not in _TERMINAL_STATES:
                if cancellation_event is not None and cancellation_event.is_set() and not cancel_sent:
                    cancel_sent = True
                    outcome = await self._controller.cancel_execution(
                        exec_id, correlation_id=correlation_id
                    )
                    if outcome.status in _TERMINAL_STATES:
                        break

                if asyncio.get_running_loop().time() > deadline and not cancel_sent:
                    cancel_sent = True
                    outcome = await self._controller.cancel_execution(
                        exec_id, correlation_id=correlation_id
                    )
                    if outcome.status in _TERMINAL_STATES:
                        break

                await asyncio.sleep(poll_interval)
                try:
                    outcome = await self._controller.get_execution(
                        exec_id, correlation_id=correlation_id
                    )
                    transient_poll_errors = 0
                except SandboxControllerUnavailableError as poll_exc:
                    transient_poll_errors += 1
                    if transient_poll_errors > 4 or asyncio.get_running_loop().time() > deadline:
                        raise poll_exc
                    await asyncio.sleep(0.5)
                    continue

                if not started_emitted and outcome.status == SandboxStatus.RUNNING.value:
                    started_emitted = True
                    await self._emit_event(
                        run_id=run_id,
                        event_type="sandbox.started",
                        message=f"Disposable sandbox container started [profile={command_profile.value}].",
                        data={"execution_id": exec_id, "image_ref": outcome.image_ref},
                        correlation_id=correlation_id,
                        workflow_name=workflow_name,
                    )
                    await self._persist_record(outcome.model_dump(mode="json"))

            # Wait briefly for controller to finalize cleanup if terminal arrived before cleanup_status updated.
            for _ in range(8):
                if outcome.cleanup_status != "pending":
                    break
                await asyncio.sleep(0.15)
                try:
                    outcome = await self._controller.get_execution(
                        exec_id, correlation_id=correlation_id
                    )
                except Exception:
                    break

            await self._persist_record(outcome.model_dump(mode="json"))

            terminal_event = {
                SandboxStatus.SUCCEEDED.value: ("sandbox.completed", "info"),
                SandboxStatus.TIMED_OUT.value: ("sandbox.timed_out", "warning"),
                SandboxStatus.CANCELLED.value: ("sandbox.cancelled", "warning"),
                SandboxStatus.FAILED.value: ("sandbox.failed", "error"),
            }.get(outcome.status, ("sandbox.failed", "error"))

            terminal_message = (
                f"Sandbox finished with status={outcome.status} "
                f"(exit_code={outcome.exit_code}, cleanup={outcome.cleanup_status})."
            )
            test_summary: dict[str, Any] | None = None
            report_payload = (
                outcome.test_report.model_dump(mode="json")
                if outcome.test_report is not None
                else None
            )
            if report_payload:
                r_status = str(report_payload.get("report_status") or "")
                r_fw = str(report_payload.get("framework") or outcome.command_profile)
                if r_status == "parsed":
                    p_cnt = report_payload.get("passed_tests")
                    f_cnt = report_payload.get("failed_tests")
                    s_cnt = report_payload.get("skipped_tests")
                    e_cnt = report_payload.get("error_count")
                    terminal_message = (
                        f"Sandbox finished ({r_fw}: {p_cnt} passed, {f_cnt} failed, "
                        f"{s_cnt} skipped, {e_cnt} errors) [status={outcome.status}]."
                    )
                test_summary = {
                    "report_status": r_status,
                    "report_format": report_payload.get("report_format", "none"),
                    "framework": r_fw,
                    "total_tests": report_payload.get("total_tests"),
                    "passed_tests": report_payload.get("passed_tests"),
                    "failed_tests": report_payload.get("failed_tests"),
                    "skipped_tests": report_payload.get("skipped_tests"),
                    "error_count": report_payload.get("error_count"),
                    "duration_seconds": report_payload.get("duration_seconds"),
                    "failure_count": len(report_payload.get("failures") or []),
                    "truncated": bool(report_payload.get("truncated", False)),
                }

            await self._emit_event(
                run_id=run_id,
                event_type=terminal_event[0],
                severity=terminal_event[1],
                message=terminal_message,
                data={
                    "execution_id": outcome.execution_id,
                    "status": outcome.status,
                    "exit_code": outcome.exit_code,
                    "duration_ms": outcome.duration_ms,
                    "cleanup_status": outcome.cleanup_status,
                    "truncated_stdout": outcome.truncated_stdout,
                    "truncated_stderr": outcome.truncated_stderr,
                    "stdout_bytes": outcome.stdout_bytes,
                    "stderr_bytes": outcome.stderr_bytes,
                    "test_summary": test_summary,
                },
                correlation_id=correlation_id,
                workflow_name=workflow_name,
            )

            if outcome.cleanup_status == "cleaned":
                await self._emit_event(
                    run_id=run_id,
                    event_type="sandbox.cleaned",
                    severity="info",
                    message="Disposable sandbox container and staged workspace cleaned up.",
                    data={"execution_id": outcome.execution_id, "cleanup_status": outcome.cleanup_status},
                    correlation_id=correlation_id,
                    workflow_name=workflow_name,
                )
            elif outcome.cleanup_status == "cleanup_failed":
                await self._emit_event(
                    run_id=run_id,
                    event_type="sandbox.cleanup_failed",
                    severity="warning",
                    message="Sandbox container or workspace staging cleanup failed; orphan reconciliation scheduled.",
                    data={"execution_id": outcome.execution_id, "cleanup_status": outcome.cleanup_status},
                    correlation_id=correlation_id,
                    workflow_name=workflow_name,
                )

            return outcome
        except asyncio.CancelledError:
            try:
                cancelled = await asyncio.shield(
                    self._controller.cancel_execution(exec_id, correlation_id=correlation_id)
                )
                await asyncio.shield(self._persist_record(cancelled.model_dump(mode="json")))
            except Exception as cancel_exc:
                logger.warning("Cleanup cancellation error [exec=%s]: %s", exec_id, cancel_exc)
            raise
        finally:
            stop_renew.set()
            if not renew_task.done():
                renew_task.cancel()
                try:
                    await renew_task
                except asyncio.CancelledError:
                    pass
            await self._release_slot(exec_id, user_id, owner_token=owner_token)

    async def cancel_execution(self, execution_id: str, *, correlation_id: str = "") -> SandboxOutcome:
        return await self._controller.cancel_execution(
            execution_id, correlation_id=correlation_id
        )


sandbox_runtime_manager = SandboxRuntimeManager()
