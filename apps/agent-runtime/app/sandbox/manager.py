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
)
from app.sandbox.exceptions import SandboxAuthorizationError, SandboxRuntimeError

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

    async def _authorize_with_backend(self, spec: SandboxRunSpec) -> None:
        client = await get_http_client_instance()
        resp = await client.post(
            "/api/v1/internal/sandbox/authorize/",
            json={
                "user_id": spec.user_id,
                "repository_id": spec.repository_id,
                "agent_run_id": spec.run_id,
                "command_profile": spec.command_profile.value,
                "runtime_profile": spec.runtime_profile.value,
                "workspace_mode": spec.workspace_mode.value,
                "correlation_id": spec.correlation_id,
            },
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
    ) -> None:
        await runtime_event_publisher.emit(
            run_id=run_id,
            event_type=event_type,
            stage="sandbox",
            node="execute_in_sandbox",
            severity=severity,
            message=message,
            workflow="test",
            data=data or {},
            correlation_id=correlation_id,
        )

    async def _acquire_idempotency_and_slot(self, execution_id: str, user_id: str) -> None:
        try:
            redis = await get_redis_client()
            lock_key = f"nex:sandbox:idemp:{execution_id}"
            acquired = await redis.set(lock_key, "1", ex=600, nx=True)
            if not acquired:
                raise SandboxRuntimeError(
                    "SANDBOX_DUPLICATE_EXECUTION",
                    f"Duplicate sandbox execution ID '{execution_id}'.",
                    status_code=409,
                )
            active_key = f"nex:sandbox:active:{user_id}"
            await redis.sadd(active_key, execution_id)
            await redis.expire(active_key, 900)
        except SandboxRuntimeError:
            raise
        except Exception as exc:
            logger.debug("Redis sandbox coordination skipped/degraded: %s", exc)

    async def _release_slot(self, execution_id: str, user_id: str) -> None:
        try:
            redis = await get_redis_client()
            await redis.srem(f"nex:sandbox:active:{user_id}", execution_id)
        except Exception:
            pass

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
            timeout_seconds=eff_timeout,
            memory_mb=settings.sandbox_default_memory_mb,
            cpu_cores=settings.sandbox_default_cpu_cores,
            pids_limit=settings.sandbox_default_pids_limit,
            wait_for_completion=False,
        )

        await self._authorize_with_backend(spec)
        await self._acquire_idempotency_and_slot(exec_id, user_id)

        try:
            await self._emit_event(
                run_id=run_id,
                event_type="sandbox.queued",
                message=f"Queued isolated {runtime_profile.value} sandbox ({command_profile.value}).",
                data={"execution_id": exec_id, "command_profile": command_profile.value},
                correlation_id=correlation_id,
            )

            outcome = await self._controller.start_execution(spec)
            await self._persist_record(outcome.model_dump(mode="json"))

            await self._emit_event(
                run_id=run_id,
                event_type="sandbox.started",
                message=f"Disposable sandbox container started [profile={command_profile.value}].",
                data={"execution_id": exec_id, "image_ref": outcome.image_ref},
                correlation_id=correlation_id,
            )

            # Poll controller while honoring cooperative cancellation & hard deadline.
            poll_interval = 0.25
            deadline = asyncio.get_running_loop().time() + float(eff_timeout) + 25.0
            cancel_sent = False

            while outcome.status not in _TERMINAL_STATES:
                if cancellation_event is not None and cancellation_event.is_set() and not cancel_sent:
                    cancel_sent = True
                    outcome = await self._controller.cancel_execution(
                        exec_id, correlation_id=correlation_id
                    )
                    break

                if asyncio.get_running_loop().time() > deadline:
                    cancel_sent = True
                    outcome = await self._controller.cancel_execution(
                        exec_id, correlation_id=correlation_id
                    )
                    break

                await asyncio.sleep(poll_interval)
                outcome = await self._controller.get_execution(
                    exec_id, correlation_id=correlation_id
                )

            # Give controller a short moment to finalize cleanup if terminal arrived before cleanup_status updated.
            if outcome.cleanup_status == "pending":
                await asyncio.sleep(0.15)
                try:
                    outcome = await self._controller.get_execution(
                        exec_id, correlation_id=correlation_id
                    )
                except Exception:
                    pass

            await self._persist_record(outcome.model_dump(mode="json"))

            terminal_event = {
                SandboxStatus.SUCCEEDED.value: ("sandbox.completed", "info"),
                SandboxStatus.TIMED_OUT.value: ("sandbox.timed_out", "warning"),
                SandboxStatus.CANCELLED.value: ("sandbox.cancelled", "warning"),
                SandboxStatus.FAILED.value: ("sandbox.failed", "error"),
            }.get(outcome.status, ("sandbox.failed", "error"))

            await self._emit_event(
                run_id=run_id,
                event_type=terminal_event[0],
                severity=terminal_event[1],
                message=(
                    f"Sandbox finished with status={outcome.status} "
                    f"(exit_code={outcome.exit_code}, cleanup={outcome.cleanup_status})."
                ),
                data={
                    "execution_id": outcome.execution_id,
                    "status": outcome.status,
                    "exit_code": outcome.exit_code,
                    "duration_ms": outcome.duration_ms,
                    "cleanup_status": outcome.cleanup_status,
                },
                correlation_id=correlation_id,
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
            await self._release_slot(exec_id, user_id)

    async def cancel_execution(self, execution_id: str, *, correlation_id: str = "") -> SandboxOutcome:
        return await self._controller.cancel_execution(
            execution_id, correlation_id=correlation_id
        )


sandbox_runtime_manager = SandboxRuntimeManager()
