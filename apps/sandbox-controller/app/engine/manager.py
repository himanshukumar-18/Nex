"""NEX Sandbox Controller — Execution Lifecycle Manager (Step 17 / 17.3).

Coordinates validation, security capability probing, clean-room staging,
idempotency & atomic per-user/global concurrency limits, container spawn/wait/kill,
non-blocking bounded secret-scrubbed log streaming, deterministic idempotent
teardown, durable local state persistence, and restart orphan reconciliation.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app.core.config import Settings
from app.core.logging import scrub_secrets
from app.engine.contracts import (
    CleanupStatus,
    CommandProfile,
    HostSecurityCapabilities,
    ReconcileReport,
    SandboxExecutionRequest,
    SandboxExecutionResult,
    SandboxStatus,
    SecurityProfileSummary,
)
from app.engine.docker_client import (
    DockerEngineClient,
    DockerEngineError,
    DockerLogStreamResult,
    hash_container_id,
)
from app.engine.policy import (
    SANDBOX_GID,
    SANDBOX_UID,
    SandboxPolicyError,
    assess_host_capabilities,
    build_command_argv,
    build_container_spec,
    resolve_allowed_image,
)
from app.engine.state_store import STATE_DIR_NAME, ExecutionStateStore
from app.engine.test_report import (
    REPORT_CONTAINER_PATH,
    collect_structured_test_report,
    supports_junit_report,
)
from app.engine.workspace_staging import (
    REPORT_STAGING_DIR_NAME,
    cleanup_staged_report_dir,
    cleanup_staged_workspace,
    stage_clean_workspace,
    stage_report_directory,
)

logger = logging.getLogger("sandbox_controller.manager")

LeaseCheckerFn = Callable[[str], Awaitable[bool | None]]
RecordCheckerFn = Callable[[str], Awaitable[str | None]]
RecordReporterFn = Callable[[SandboxExecutionResult], Awaitable[None]]

_TERMINAL_STATUSES: frozenset[SandboxStatus] = frozenset(
    {
        SandboxStatus.SUCCEEDED,
        SandboxStatus.FAILED,
        SandboxStatus.TIMED_OUT,
        SandboxStatus.CANCELLED,
    }
)

_ACTIVE_STATUS_VALUES: frozenset[str] = frozenset(
    {
        SandboxStatus.QUEUED.value,
        SandboxStatus.CREATING.value,
        SandboxStatus.RUNNING.value,
        SandboxStatus.CANCELLING.value,
    }
)

_TERMINAL_STATUS_VALUES: frozenset[str] = frozenset(s.value for s in _TERMINAL_STATUSES)

_VALID_TRANSITIONS: dict[SandboxStatus, frozenset[SandboxStatus]] = {
    SandboxStatus.QUEUED: frozenset(
        {
            SandboxStatus.QUEUED,
            SandboxStatus.CREATING,
            SandboxStatus.RUNNING,
            SandboxStatus.CANCELLING,
            SandboxStatus.SUCCEEDED,
            SandboxStatus.FAILED,
            SandboxStatus.TIMED_OUT,
            SandboxStatus.CANCELLED,
        }
    ),
    SandboxStatus.CREATING: frozenset(
        {
            SandboxStatus.CREATING,
            SandboxStatus.RUNNING,
            SandboxStatus.CANCELLING,
            SandboxStatus.SUCCEEDED,
            SandboxStatus.FAILED,
            SandboxStatus.TIMED_OUT,
            SandboxStatus.CANCELLED,
        }
    ),
    SandboxStatus.RUNNING: frozenset(
        {
            SandboxStatus.RUNNING,
            SandboxStatus.CANCELLING,
            SandboxStatus.SUCCEEDED,
            SandboxStatus.FAILED,
            SandboxStatus.TIMED_OUT,
            SandboxStatus.CANCELLED,
        }
    ),
    SandboxStatus.CANCELLING: frozenset(
        {
            SandboxStatus.CANCELLING,
            SandboxStatus.SUCCEEDED,
            SandboxStatus.FAILED,
            SandboxStatus.TIMED_OUT,
            SandboxStatus.CANCELLED,
        }
    ),
}


class SandboxManagerError(Exception):
    """Domain error mapped cleanly to HTTP responses."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


class SandboxExecutionManager:
    """Manages disposable Docker container executions with atomic quotas and crash recovery."""

    def __init__(
        self,
        settings: Settings,
        docker_client: DockerEngineClient,
        *,
        lease_checker: LeaseCheckerFn | None = None,
        record_checker: RecordCheckerFn | None = None,
        record_reporter: RecordReporterFn | None = None,
    ) -> None:
        self._settings = settings
        self._docker = docker_client
        self._state_store = ExecutionStateStore(settings.sandbox_staging_dir)
        self._executions: dict[str, SandboxExecutionResult] = {}
        self._active_containers: dict[str, str] = {}
        self._active_global_ids: set[str] = set()
        self._active_user_ids: dict[str, set[str]] = {}
        self._cancelled_ids: set[str] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._lock = asyncio.Lock()
        self._internal_http: httpx.AsyncClient | None = None
        self._lease_checker = lease_checker
        self._record_checker = record_checker
        self._record_reporter = record_reporter

        # Hydrate persisted records immediately so restart polls do not lose history.
        for saved in self._state_store.list_all():
            self._executions[saved.result.execution_id] = saved.result

    async def close(self) -> None:
        """Cancel supervised background tasks cleanly and close optional internal HTTP client."""
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        if self._internal_http is not None:
            await self._internal_http.aclose()
            self._internal_http = None

    def _get_internal_http(self) -> httpx.AsyncClient:
        if self._internal_http is None:
            secret = self._settings.internal_service_key.get_secret_value()
            self._internal_http = httpx.AsyncClient(
                timeout=5.0,
                headers={"X-Internal-Service-Key": secret, "Accept": "application/json"},
            )
        return self._internal_http

    async def _check_lease(self, execution_id: str) -> bool | None:
        if self._lease_checker is not None:
            return await self._lease_checker(execution_id)
        base = self._settings.sandbox_agent_runtime_url
        if not base:
            return None
        try:
            resp = await self._get_internal_http().get(
                f"{base.rstrip('/')}/api/v1/internal/sandbox/leases/{execution_id}"
            )
            if resp.status_code == 200:
                return bool(resp.json().get("active", False))
            if resp.status_code == 404:
                return False
        except Exception as exc:
            logger.debug("Lease check unavailable [exec=%s]: %s", execution_id, exc)
        return None

    async def _check_persisted_record(self, execution_id: str) -> str | None:
        if self._record_checker is not None:
            return await self._record_checker(execution_id)
        base = self._settings.sandbox_backend_url
        if not base:
            return None
        try:
            resp = await self._get_internal_http().get(
                f"{base.rstrip('/')}/api/v1/internal/sandbox/executions/{execution_id}/"
            )
            if resp.status_code == 200:
                return str(resp.json().get("status") or "")
            if resp.status_code == 404:
                return "missing"
        except Exception as exc:
            logger.debug("Backend record check unavailable [exec=%s]: %s", execution_id, exc)
        return None

    async def _report_persisted_outcome(self, result: SandboxExecutionResult) -> None:
        if self._record_reporter is not None:
            try:
                await self._record_reporter(result)
            except Exception as exc:
                logger.warning("Failed reporting sandbox outcome [exec=%s]: %s", result.execution_id, exc)
            return
        base = self._settings.sandbox_backend_url
        if not base:
            return
        try:
            await self._get_internal_http().post(
                f"{base.rstrip('/')}/api/v1/internal/sandbox/executions/",
                json=result.model_dump(mode="json"),
            )
        except Exception as exc:
            logger.warning("Failed syncing reconciled sandbox outcome [exec=%s]: %s", result.execution_id, exc)

    async def probe_capabilities(self) -> HostSecurityCapabilities:
        """Inspect Docker daemon capabilities and local sandbox image availability."""
        try:
            allowlist = self._settings.resolved_image_allowlist()
        except ValueError as exc:
            return HostSecurityCapabilities(
                docker_reachable=False,
                policy_ready=False,
                missing_required_controls=["image_allowlist"],
                warnings=[str(exc)],
            )

        try:
            info = await self._docker.get_info()
        except Exception as exc:
            return HostSecurityCapabilities(
                docker_reachable=False,
                policy_ready=False,
                missing_required_controls=["docker_daemon"],
                warnings=[f"Docker Engine unreachable: {scrub_secrets(str(exc))}"],
            )

        available_images: dict[str, bool] = {}
        for profile, ref in allowlist.items():
            try:
                available_images[profile] = await self._docker.image_exists(ref)
            except Exception:
                available_images[profile] = False

        return assess_host_capabilities(info, self._settings, available_images)

    def _release_local_slots_locked(self, exec_id: str, user_id: str) -> None:
        self._active_global_ids.discard(exec_id)
        if user_id:
            user_set = self._active_user_ids.get(user_id)
            if user_set is not None:
                user_set.discard(exec_id)
                if not user_set:
                    self._active_user_ids.pop(user_id, None)

    async def _release_local_slots(self, exec_id: str, user_id: str) -> None:
        async with self._lock:
            self._release_local_slots_locked(exec_id, user_id)

    async def submit_execution(self, req: SandboxExecutionRequest) -> SandboxExecutionResult:
        """Validate, atomically reserve quota slots, stage, execute, and clean up."""
        if not self._settings.sandbox_enabled:
            raise SandboxManagerError(
                503,
                "SANDBOX_DISABLED",
                "Code sandbox execution is disabled by server configuration.",
            )

        exec_id = (req.execution_id or str(uuid.uuid4())).strip().lower()

        try:
            report_path_arg = (
                REPORT_CONTAINER_PATH if supports_junit_report(req.command_profile) else None
            )
            argv = build_command_argv(req, report_path=report_path_arg)
            image_ref = resolve_allowed_image(req, self._settings)
        except SandboxPolicyError as exc:
            raise SandboxManagerError(400, exc.code, exc.message) from exc

        default_profile = SecurityProfileSummary(
            non_root_uid=SANDBOX_UID,
            non_root_gid=SANDBOX_GID,
            cap_drop_all=True,
            no_new_privileges=True,
            read_only_rootfs=True,
            network_disabled=not (
                self._settings.sandbox_allow_network_egress
                and bool(self._settings.sandbox_egress_network_name.strip())
            ),
            network_mode=(
                self._settings.sandbox_egress_network_name.strip()
                if self._settings.sandbox_allow_network_egress
                and self._settings.sandbox_egress_network_name.strip()
                else "none"
            ),
            seccomp_applied=self._settings.sandbox_require_seccomp,
            seccomp_mode="custom-allowlist" if self._settings.sandbox_require_seccomp else "disabled",
            apparmor_applied=False,
            apparmor_profile=None,
            rootless_daemon=False,
            pids_limit=min(req.pids_limit, self._settings.sandbox_max_pids_limit),
            memory_mb=min(req.memory_mb, self._settings.sandbox_max_memory_mb),
            cpu_cores=min(req.cpu_cores, self._settings.sandbox_max_cpu_cores),
        )

        record = SandboxExecutionResult(
            execution_id=exec_id,
            run_id=req.run_id,
            user_id=req.user_id,
            repository_id=req.repository_id,
            correlation_id=req.correlation_id,
            runtime_profile=req.runtime_profile,
            command_profile=req.command_profile,
            argv=argv,
            image_ref=image_ref,
            workspace_mode=req.workspace_mode,
            status=SandboxStatus.QUEUED,
            cleanup_status=CleanupStatus.PENDING,
            security_profile=default_profile,
        )

        # Atomically check idempotency and reserve BOTH per-user and global quota slots.
        async with self._lock:
            existing = self._executions.get(exec_id) or (
                saved.result if (saved := self._state_store.load(exec_id)) is not None else None
            )
            if existing is not None:
                self._executions[exec_id] = existing
                return existing

            user_slots = self._active_user_ids.get(req.user_id, set())
            if len(user_slots) >= self._settings.sandbox_max_concurrent_per_user:
                raise SandboxManagerError(
                    429,
                    "SANDBOX_USER_QUOTA_EXCEEDED",
                    f"User concurrent sandbox execution limit ({self._settings.sandbox_max_concurrent_per_user}) reached.",
                )
            if len(self._active_global_ids) >= self._settings.sandbox_max_concurrent_executions:
                raise SandboxManagerError(
                    429,
                    "SANDBOX_GLOBAL_QUOTA_EXCEEDED",
                    f"Controller concurrent sandbox execution limit ({self._settings.sandbox_max_concurrent_executions}) reached.",
                )

            self._active_global_ids.add(exec_id)
            self._active_user_ids.setdefault(req.user_id, set()).add(exec_id)
            self._executions[exec_id] = record
            self._state_store.save(record)

        try:
            capabilities = await self.probe_capabilities()
            if not capabilities.docker_reachable:
                raise SandboxManagerError(
                    503,
                    "SANDBOX_DAEMON_UNAVAILABLE",
                    "Sandbox Docker Engine is unreachable.",
                )
            if not capabilities.policy_ready:
                raise SandboxManagerError(
                    503,
                    "SANDBOX_SECURITY_CAPABILITY_MISSING",
                    "Required host kernel isolation controls missing: "
                    + ", ".join(capabilities.missing_required_controls),
                )

            if not capabilities.available_images.get(req.runtime_profile.value, False):
                raise SandboxManagerError(
                    503,
                    "SANDBOX_IMAGE_MISSING",
                    f"Allowlisted sandbox image '{image_ref}' is not built/present on Docker daemon.",
                )

            if "@" in image_ref:
                img_meta = await self._docker.inspect_image(image_ref)
                repo_digests = img_meta.get("RepoDigests") or []
                if repo_digests and image_ref not in repo_digests:
                    raise SandboxManagerError(
                        503,
                        "SANDBOX_IMAGE_DIGEST_MISMATCH",
                        "Local image digest does not match pinned allowlist digest.",
                    )
        except Exception:
            async with self._lock:
                self._release_local_slots_locked(exec_id, req.user_id)
                self._executions.pop(exec_id, None)
            self._state_store.delete(exec_id)
            raise

        if req.wait_for_completion:
            return await self._run_lifecycle(
                execution_id=exec_id,
                req=req,
                argv=argv,
                image_ref=image_ref,
                capabilities=capabilities,
            )

        task = asyncio.create_task(
            self._run_lifecycle(
                execution_id=exec_id,
                req=req,
                argv=argv,
                image_ref=image_ref,
                capabilities=capabilities,
            ),
            name=f"sandbox-exec-{exec_id}",
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return record

    async def get_execution(self, execution_id: str) -> SandboxExecutionResult | None:
        key = execution_id.strip().lower()
        async with self._lock:
            rec = self._executions.get(key)
            if rec is not None:
                return rec
        saved = self._state_store.load(key)
        if saved is not None:
            async with self._lock:
                self._executions[key] = saved.result
            return saved.result
        return None

    async def cancel_execution(self, execution_id: str) -> SandboxExecutionResult | None:
        exec_id = execution_id.strip().lower()
        async with self._lock:
            rec = self._executions.get(exec_id)
            if rec is None:
                saved = self._state_store.load(exec_id)
                if saved is not None:
                    rec = saved.result
                    self._executions[exec_id] = rec
            if rec is None:
                return None
            if rec.status in _TERMINAL_STATUSES:
                return rec
            self._cancelled_ids.add(exec_id)
            container_id = self._active_containers.get(exec_id)
            if rec.status in (SandboxStatus.QUEUED, SandboxStatus.CREATING, SandboxStatus.RUNNING):
                rec = rec.model_copy(update={"status": SandboxStatus.CANCELLING})
                self._executions[exec_id] = rec
                self._state_store.save(rec, container_id=container_id or "")

        if container_id:
            try:
                await self._docker.kill_container(container_id, signal="SIGKILL")
            except Exception as exc:
                logger.warning("Failed to kill cancelled container [exec=%s]: %s", exec_id, exc)
        return await self.get_execution(exec_id)

    async def _update_record(
        self,
        exec_id: str,
        *,
        container_id: str | None = None,
        deadline_epoch: float | None = None,
        **updates: Any,
    ) -> SandboxExecutionResult:
        async with self._lock:
            current = self._executions[exec_id]
            next_updates = dict(updates)
            incoming_status = next_updates.get("status")

            if current.status in _TERMINAL_STATUSES and incoming_status is not None:
                # Never overwrite terminal state; only cleanup fields may settle afterwards.
                allowed_post_terminal = {
                    k: v
                    for k, v in next_updates.items()
                    if k in ("cleanup_status", "cleaned_at")
                }
                next_updates = allowed_post_terminal
            elif incoming_status is not None:
                target_status = SandboxStatus(incoming_status)
                valid_targets = _VALID_TRANSITIONS.get(current.status, frozenset())
                if target_status not in valid_targets:
                    logger.warning(
                        "Rejected invalid sandbox state transition [exec=%s, %s -> %s]",
                        exec_id,
                        current.status,
                        target_status,
                    )
                    next_updates.pop("status", None)

            # Never regress cleanup_status back from CLEANED to PENDING.
            if (
                current.cleanup_status == CleanupStatus.CLEANED
                and next_updates.get("cleanup_status") == CleanupStatus.PENDING
            ):
                next_updates.pop("cleanup_status", None)

            updated = current.model_copy(update=next_updates)
            self._executions[exec_id] = updated
            cid_to_save = container_id if container_id is not None else self._active_containers.get(exec_id, "")
            self._state_store.save(updated, container_id=cid_to_save, deadline_epoch=deadline_epoch)
            return updated

    async def _collect_logs_with_fallback(
        self,
        *,
        container_id: str,
        log_task: asyncio.Task[DockerLogStreamResult] | None,
    ) -> DockerLogStreamResult:
        """Collect bounded, secret-scrubbed logs without blocking lifecycle teardown."""
        flush_timeout = float(self._settings.sandbox_log_flush_timeout_seconds)
        if log_task is not None:
            done, _ = await asyncio.wait({log_task}, timeout=flush_timeout)
            if log_task not in done:
                log_task.cancel()
            try:
                res = await log_task
            except asyncio.CancelledError:
                res = DockerLogStreamResult(
                    stdout="",
                    stderr="",
                    stdout_bytes=0,
                    stderr_bytes=0,
                    truncated_stdout=False,
                    truncated_stderr=False,
                    stream_error="Log stream cancelled before completion.",
                )
            except Exception as exc:
                res = DockerLogStreamResult(
                    stdout="",
                    stderr="",
                    stdout_bytes=0,
                    stderr_bytes=0,
                    truncated_stdout=False,
                    truncated_stderr=False,
                    stream_error=f"Docker log stream failed: {scrub_secrets(str(exc))}",
                )
            return res

        # Mocked/legacy client fallback implementing fetch_logs()
        try:
            stdout_str, stderr_str, stdout_bytes, stderr_bytes, trunc_out, trunc_err = (
                await asyncio.wait_for(
                    self._docker.fetch_logs(
                        container_id,
                        max_stream_bytes=self._settings.sandbox_max_output_bytes,
                    ),
                    timeout=flush_timeout,
                )
            )
            return DockerLogStreamResult(
                stdout=scrub_secrets(stdout_str),
                stderr=scrub_secrets(stderr_str),
                stdout_bytes=stdout_bytes,
                stderr_bytes=stderr_bytes,
                truncated_stdout=trunc_out,
                truncated_stderr=trunc_err,
                stream_error="",
            )
        except Exception as exc:
            logger.warning("Failed fetching logs [container=%s]: %s", hash_container_id(container_id), exc)
            return DockerLogStreamResult(
                stdout="",
                stderr="",
                stdout_bytes=0,
                stderr_bytes=0,
                truncated_stdout=False,
                truncated_stderr=False,
                stream_error=f"Docker log fetch failed: {scrub_secrets(str(exc))}",
            )

    async def _perform_idempotent_cleanup(
        self,
        *,
        exec_id: str,
        container_id: str,
        remove_staging: bool,
    ) -> tuple[bool, datetime | None]:
        """Idempotently remove container + staged workspace without duplicating side effects."""
        async with self._lock:
            current = self._executions.get(exec_id)
            if current is not None and current.cleanup_status == CleanupStatus.CLEANED and exec_id not in self._active_containers:
                return (True, current.cleaned_at or datetime.now(UTC))

        cleanup_ok = True
        if container_id:
            try:
                await self._docker.remove_container(container_id)
            except Exception as exc:
                cleanup_ok = False
                logger.error(
                    "Orphaned sandbox container cleanup failed [exec=%s]: %s",
                    exec_id,
                    scrub_secrets(str(exc)),
                )

        if remove_staging:
            try:
                removed = cleanup_staged_workspace(exec_id, settings=self._settings)
                if not removed:
                    cleanup_ok = False
            except Exception as exc:
                cleanup_ok = False
                logger.error(
                    "Sandbox workspace staging cleanup failed [exec=%s]: %s",
                    exec_id,
                    scrub_secrets(str(exc)),
                )

        async with self._lock:
            self._active_containers.pop(exec_id, None)

        return (cleanup_ok, datetime.now(UTC) if cleanup_ok else None)

    async def _supervise_running_container(
        self,
        *,
        execution_id: str,
        container_id: str,
        eff_timeout: int,
        deadline_epoch: float,
        started_monotonic: float,
        command_profile: CommandProfile | None = None,
        report_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Wait for container termination while streaming bounded logs concurrently."""
        stream_fn = getattr(self._docker, "stream_logs", None)
        log_task: asyncio.Task[DockerLogStreamResult] | None = None
        if callable(stream_fn):
            log_task = asyncio.create_task(
                stream_fn(
                    container_id,
                    max_stream_bytes=self._settings.sandbox_max_output_bytes,
                    max_total_bytes=self._settings.sandbox_max_total_output_bytes,
                    max_raw_read_bytes=self._settings.sandbox_log_stream_read_cap_bytes,
                    follow=True,
                    read_timeout_seconds=float(max(2.0, eff_timeout)) + 5.0,
                )
            )

        if execution_id in self._cancelled_ids:
            try:
                await self._docker.kill_container(container_id, signal="SIGKILL")
            except Exception:
                pass

        remaining_wait = max(0.5, deadline_epoch - time.time())
        timed_out = False
        exit_code: int | None = None
        try:
            wait_res = await asyncio.wait_for(
                self._docker.wait_container(
                    container_id, timeout_seconds=float(max(1.0, remaining_wait))
                ),
                timeout=float(remaining_wait),
            )
            raw_code = wait_res.get("StatusCode")
            exit_code = int(raw_code) if raw_code is not None else None
        except TimeoutError:
            timed_out = True
            try:
                await self._docker.kill_container(container_id, signal="SIGKILL")
            except Exception:
                pass
            try:
                wait_res = await self._docker.wait_container(container_id, timeout_seconds=5.0)
                raw_code = wait_res.get("StatusCode")
                exit_code = int(raw_code) if raw_code is not None else 137
            except Exception:
                exit_code = 137

        oom_killed = False
        try:
            inspect_data = await self._docker.inspect_container(container_id)
            oom_killed = bool((inspect_data.get("State") or {}).get("OOMKilled", False))
        except Exception:
            pass

        log_res = await self._collect_logs_with_fallback(
            container_id=container_id,
            log_task=log_task,
        )
        duration_ms = round((time.monotonic() - started_monotonic) * 1000.0, 2)

        if execution_id in self._cancelled_ids:
            final_status = SandboxStatus.CANCELLED
            err_code = "SANDBOX_CANCELLED"
            err_msg = "Sandbox execution cancelled by operator/runtime."
        elif timed_out:
            final_status = SandboxStatus.TIMED_OUT
            err_code = "SANDBOX_TIMEOUT"
            err_msg = f"Sandbox container exceeded hard timeout of {eff_timeout}s and was terminated."
        elif oom_killed:
            final_status = SandboxStatus.FAILED
            err_code = "SANDBOX_OOM_KILLED"
            err_msg = "Sandbox container exceeded memory ceiling (OOMKilled)."
        elif exit_code == 0:
            final_status = SandboxStatus.SUCCEEDED
            err_code = ""
            err_msg = ""
        else:
            final_status = SandboxStatus.FAILED
            err_code = "SANDBOX_NONZERO_EXIT"
            err_msg = f"Sandbox process exited cleanly with status code {exit_code}."

        if command_profile is None:
            async with self._lock:
                rec = self._executions.get(execution_id)
                if rec is not None:
                    command_profile = rec.command_profile
        test_report = (
            collect_structured_test_report(
                command_profile=command_profile,
                status=final_status,
                report_dir=report_dir,
                stdout=log_res.stdout,
                stderr=log_res.stderr,
                settings=self._settings,
            )
            if command_profile is not None
            else None
        )

        return {
            "status": final_status,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "oom_killed": oom_killed,
            "stdout_excerpt": log_res.stdout,
            "stderr_excerpt": log_res.stderr,
            "stdout_bytes": log_res.stdout_bytes,
            "stderr_bytes": log_res.stderr_bytes,
            "truncated_stdout": log_res.truncated_stdout,
            "truncated_stderr": log_res.truncated_stderr,
            "log_stream_error": log_res.stream_error,
            "duration_ms": duration_ms,
            "test_report": test_report,
            "completed_at": datetime.now(UTC),
            "error_code": err_code,
            "error_message": err_msg,
        }

    async def _run_lifecycle(
        self,
        *,
        execution_id: str,
        req: SandboxExecutionRequest,
        argv: list[str],
        image_ref: str,
        capabilities: HostSecurityCapabilities,
    ) -> SandboxExecutionResult:
        eff_timeout = min(req.timeout_seconds, self._settings.sandbox_max_timeout_seconds)
        container_id = ""
        staged_ok = False
        started_monotonic = time.monotonic()

        try:
            if execution_id in self._cancelled_ids:
                cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                    exec_id=execution_id,
                    container_id="",
                    remove_staging=False,
                )
                return await self._update_record(
                    execution_id,
                    status=SandboxStatus.CANCELLED,
                    cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                    completed_at=datetime.now(UTC),
                    cleaned_at=cleaned_at,
                    error_code="SANDBOX_CANCELLED",
                    error_message="Sandbox execution cancelled before creation.",
                )

            try:
                await self._update_record(execution_id, status=SandboxStatus.CREATING)

                staged = stage_clean_workspace(
                    execution_id=execution_id,
                    repository_id=req.repository_id,
                    target_path=req.target_path,
                    workspace_mode=req.workspace_mode,
                    settings=self._settings,
                    user_id=req.user_id,
                    workspace_source=req.workspace_source,
                    coding_run_id=req.coding_run_id,
                )
                staged_ok = True
                staged_report = (
                    stage_report_directory(execution_id, settings=self._settings)
                    if supports_junit_report(req.command_profile)
                    else None
                )

                await self._update_record(
                    execution_id,
                    staged_files=staged.staged_files,
                    staged_bytes=staged.staged_bytes,
                    skipped_files=staged.skipped_files,
                )

                if execution_id in self._cancelled_ids:
                    cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                        exec_id=execution_id,
                        container_id="",
                        remove_staging=True,
                    )
                    return await self._update_record(
                        execution_id,
                        status=SandboxStatus.CANCELLED,
                        cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                        completed_at=datetime.now(UTC),
                        cleaned_at=cleaned_at,
                        error_code="SANDBOX_CANCELLED",
                        error_message="Sandbox execution cancelled during workspace staging.",
                    )

                spec, sec_summary = build_container_spec(
                    req=req,
                    execution_id=execution_id,
                    image_ref=image_ref,
                    argv=argv,
                    settings=self._settings,
                    capabilities=capabilities,
                    workspace_mount=staged.mount_spec,
                    report_mount=staged_report.mount_spec if staged_report is not None else None,
                )

                container_name = f"nex-sbx-{execution_id[:24]}"
                container_id = await self._docker.create_container(container_name, spec)
                deadline_epoch = time.time() + float(eff_timeout)
                async with self._lock:
                    self._active_containers[execution_id] = container_id

                if execution_id in self._cancelled_ids:
                    cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                        exec_id=execution_id,
                        container_id=container_id,
                        remove_staging=True,
                    )
                    return await self._update_record(
                        execution_id,
                        status=SandboxStatus.CANCELLED,
                        container_id_hash=hash_container_id(container_id),
                        security_profile=sec_summary,
                        cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                        completed_at=datetime.now(UTC),
                        cleaned_at=cleaned_at,
                        error_code="SANDBOX_CANCELLED",
                        error_message="Sandbox execution cancelled before container start.",
                    )

                started_at = datetime.now(UTC)
                await self._docker.start_container(container_id)
                await self._update_record(
                    execution_id,
                    container_id=container_id,
                    deadline_epoch=deadline_epoch,
                    status=SandboxStatus.RUNNING,
                    container_id_hash=hash_container_id(container_id),
                    security_profile=sec_summary,
                    started_at=started_at,
                )

                outcome_fields = await self._supervise_running_container(
                    execution_id=execution_id,
                    container_id=container_id,
                    eff_timeout=eff_timeout,
                    deadline_epoch=deadline_epoch,
                    started_monotonic=started_monotonic,
                    command_profile=req.command_profile,
                    report_dir=staged_report.report_path if staged_report is not None else None,
                )

                cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                    exec_id=execution_id,
                    container_id=container_id,
                    remove_staging=staged_ok,
                )
                return await self._update_record(
                    execution_id,
                    container_id="",
                    deadline_epoch=None,
                    cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                    cleaned_at=cleaned_at,
                    **outcome_fields,
                )

            except SandboxPolicyError as exc:
                cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                    exec_id=execution_id,
                    container_id=container_id,
                    remove_staging=staged_ok,
                )
                return await self._update_record(
                    execution_id,
                    container_id="",
                    status=SandboxStatus.FAILED,
                    cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                    cleaned_at=cleaned_at,
                    completed_at=datetime.now(UTC),
                    duration_ms=round((time.monotonic() - started_monotonic) * 1000.0, 2),
                    error_code=exc.code,
                    error_message=exc.message,
                )
            except DockerEngineError as exc:
                logger.error("Docker Engine failure [exec=%s]: %s", execution_id, exc.message)
                cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                    exec_id=execution_id,
                    container_id=container_id,
                    remove_staging=staged_ok,
                )
                return await self._update_record(
                    execution_id,
                    container_id="",
                    status=SandboxStatus.FAILED,
                    cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                    cleaned_at=cleaned_at,
                    completed_at=datetime.now(UTC),
                    duration_ms=round((time.monotonic() - started_monotonic) * 1000.0, 2),
                    error_code="SANDBOX_ENGINE_ERROR",
                    error_message=scrub_secrets(exc.message),
                )
            except Exception as exc:
                logger.exception("Unexpected sandbox execution error [exec=%s]", execution_id)
                cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                    exec_id=execution_id,
                    container_id=container_id,
                    remove_staging=staged_ok,
                )
                return await self._update_record(
                    execution_id,
                    container_id="",
                    status=SandboxStatus.FAILED,
                    cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                    cleaned_at=cleaned_at,
                    completed_at=datetime.now(UTC),
                    duration_ms=round((time.monotonic() - started_monotonic) * 1000.0, 2),
                    error_code="SANDBOX_INTERNAL_ERROR",
                    error_message=scrub_secrets(str(exc)),
                )
        finally:
            await self._perform_idempotent_cleanup(
                exec_id=execution_id,
                container_id=container_id,
                remove_staging=staged_ok,
            )
            await self._release_local_slots(execution_id, req.user_id)

    async def _supervise_recovered_container(
        self,
        *,
        execution_id: str,
        user_id: str,
        container_id: str,
        eff_timeout: int,
        deadline_epoch: float,
    ) -> None:
        """Continue monitoring an active container that survived a controller restart."""
        started_monotonic = time.monotonic()
        try:
            async with self._lock:
                local_rec = self._executions.get(execution_id)
            cmd_profile = local_rec.command_profile if local_rec is not None else None
            report_dir = (
                Path(self._settings.sandbox_staging_dir) / REPORT_STAGING_DIR_NAME / execution_id
                if cmd_profile is not None and supports_junit_report(cmd_profile)
                else None
            )
            outcome_fields = await self._supervise_running_container(
                execution_id=execution_id,
                container_id=container_id,
                eff_timeout=eff_timeout,
                deadline_epoch=deadline_epoch,
                started_monotonic=started_monotonic,
                command_profile=cmd_profile,
                report_dir=report_dir,
            )
            cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                exec_id=execution_id,
                container_id=container_id,
                remove_staging=True,
            )
            final_rec = await self._update_record(
                execution_id,
                container_id="",
                deadline_epoch=None,
                cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                cleaned_at=cleaned_at,
                **outcome_fields,
            )
            await self._report_persisted_outcome(final_rec)
        except Exception as exc:
            logger.warning("Recovered sandbox supervision failed [exec=%s]: %s", execution_id, exc)
            cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
                exec_id=execution_id,
                container_id=container_id,
                remove_staging=True,
            )
            final_rec = await self._update_record(
                execution_id,
                container_id="",
                deadline_epoch=None,
                status=SandboxStatus.FAILED,
                cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
                cleaned_at=cleaned_at,
                completed_at=datetime.now(UTC),
                error_code="SANDBOX_RECOVERY_ERROR",
                error_message=scrub_secrets(str(exc)),
            )
            await self._report_persisted_outcome(final_rec)
        finally:
            await self._release_local_slots(execution_id, user_id)

    async def _finalize_exited_orphan_with_record(
        self,
        *,
        exec_id: str,
        container_id: str,
    ) -> None:
        """Capture bounded logs/exit code for a container that exited during controller downtime."""
        oom_killed = False
        exit_code: int | None = None
        try:
            inspect_data = await self._docker.inspect_container(container_id)
            state_obj = inspect_data.get("State") or {}
            oom_killed = bool(state_obj.get("OOMKilled", False))
            if state_obj.get("ExitCode") is not None:
                exit_code = int(state_obj["ExitCode"])
        except Exception:
            pass

        log_res = await self._collect_logs_with_fallback(
            container_id=container_id,
            log_task=None,
        )
        async with self._lock:
            local_rec = self._executions.get(exec_id)
        if oom_killed:
            final_status = SandboxStatus.FAILED
            err_code = "SANDBOX_OOM_KILLED"
            err_msg = "Sandbox container exceeded memory ceiling during controller downtime."
        elif exit_code == 0:
            final_status = SandboxStatus.SUCCEEDED
            err_code = ""
            err_msg = ""
        else:
            final_status = SandboxStatus.FAILED
            err_code = "SANDBOX_ORPHAN_EXITED"
            err_msg = f"Sandbox container exited (code={exit_code}) during controller downtime."

        test_report = None
        if local_rec is not None:
            report_dir = (
                Path(self._settings.sandbox_staging_dir) / REPORT_STAGING_DIR_NAME / exec_id
                if supports_junit_report(local_rec.command_profile)
                else None
            )
            test_report = collect_structured_test_report(
                command_profile=local_rec.command_profile,
                status=final_status,
                report_dir=report_dir,
                stdout=log_res.stdout,
                stderr=log_res.stderr,
                settings=self._settings,
            )

        cleanup_ok, cleaned_at = await self._perform_idempotent_cleanup(
            exec_id=exec_id,
            container_id=container_id,
            remove_staging=True,
        )

        updated = await self._update_record(
            exec_id,
            container_id="",
            deadline_epoch=None,
            status=final_status,
            exit_code=exit_code,
            oom_killed=oom_killed,
            stdout_excerpt=log_res.stdout,
            stderr_excerpt=log_res.stderr,
            stdout_bytes=log_res.stdout_bytes,
            stderr_bytes=log_res.stderr_bytes,
            truncated_stdout=log_res.truncated_stdout,
            truncated_stderr=log_res.truncated_stderr,
            log_stream_error=log_res.stream_error,
            test_report=test_report,
            cleanup_status=CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED,
            cleaned_at=cleaned_at,
            completed_at=datetime.now(UTC),
            error_code=err_code,
            error_message=err_msg,
        )
        await self._report_persisted_outcome(updated)

    async def reconcile_orphans(self, *, force_all: bool = False) -> ReconcileReport:
        """Reconcile NEX-managed containers and staging directories against persisted state & leases."""
        report = ReconcileReport()
        now_epoch = time.time()

        async with self._lock:
            active_cids = set(self._active_containers.values())

        try:
            containers = await self._docker.list_managed_containers()
            report.inspected_containers = len(containers)
        except Exception as exc:
            report.errors.append(f"list_containers:{scrub_secrets(str(exc))}")
            containers = []

        for item in containers:
            labels = item.get("Labels") or {}
            # Strict ownership verification: NEVER touch non-NEX containers even if mock returns them.
            if labels.get("nex.managed") != "true":
                continue

            cid = str(item.get("Id") or "")
            if not cid:
                continue
            exec_id = str(labels.get("nex.execution_id") or "").strip().lower()
            state = str(item.get("State") or "").lower()
            created_epoch = float(item.get("Created") or now_epoch)
            age_seconds = max(0.0, now_epoch - created_epoch)
            is_stale = age_seconds > float(self._settings.sandbox_orphan_max_age_seconds)

            if cid in active_cids:
                if not force_all or not is_stale:
                    report.preserved_active_containers += 1
                    continue

            saved = self._state_store.load(exec_id) if exec_id else None
            local_rec = self._executions.get(exec_id) if exec_id else None
            if local_rec is None and saved is not None:
                local_rec = saved.result
                self._executions[exec_id] = local_rec

            remote_status = await self._check_persisted_record(exec_id) if exec_id else "missing"
            lease_active = await self._check_lease(exec_id) if exec_id else False

            has_known_record = (local_rec is not None) or (
                remote_status is not None and remote_status != "missing"
            )
            effective_status = (
                local_rec.status.value
                if local_rec is not None
                else (remote_status if remote_status not in (None, "missing") else "")
            )
            is_record_active = has_known_record and effective_status in _ACTIVE_STATUS_VALUES

            eff_timeout = int(labels.get("nex.timeout_seconds") or self._settings.sandbox_default_timeout_seconds)
            deadline_epoch = (
                saved.deadline_epoch
                if saved is not None and saved.deadline_epoch is not None
                else (created_epoch + float(eff_timeout))
            )
            past_deadline = now_epoch > (deadline_epoch + 15.0)

            should_preserve = (
                not force_all
                and bool(exec_id)
                and state == "running"
                and is_record_active
                and not is_stale
                and not past_deadline
                and (lease_active is True or (lease_active is None and local_rec is not None))
            )

            if should_preserve and local_rec is not None:
                async with self._lock:
                    if exec_id not in self._active_containers:
                        self._active_containers[exec_id] = cid
                        self._active_global_ids.add(exec_id)
                        self._active_user_ids.setdefault(local_rec.user_id, set()).add(exec_id)
                        task = asyncio.create_task(
                            self._supervise_recovered_container(
                                execution_id=exec_id,
                                user_id=local_rec.user_id,
                                container_id=cid,
                                eff_timeout=eff_timeout,
                                deadline_epoch=deadline_epoch,
                            ),
                            name=f"sandbox-recover-{exec_id}",
                        )
                        self._bg_tasks.add(task)
                        task.add_done_callback(self._bg_tasks.discard)
                report.preserved_active_containers += 1
                continue

            if should_preserve and local_rec is None:
                # Active remote record & active lease confirmed, even without local JSON file.
                report.preserved_active_containers += 1
                continue

            # Exited container whose persisted active state hasn't been finalized yet: salvage exit/logs once.
            if not force_all and state != "running" and is_record_active and local_rec is not None:
                staging_existed = bool(exec_id and (Path(self._settings.sandbox_staging_dir) / exec_id).exists())
                try:
                    await self._finalize_exited_orphan_with_record(
                        exec_id=exec_id,
                        container_id=cid,
                    )
                    report.removed_orphan_containers += 1
                    if staging_existed:
                        report.removed_staging_dirs += 1
                except Exception as exc:
                    report.errors.append(f"container:{hash_container_id(cid)[:12]}:{scrub_secrets(str(exc))}")
                continue

            # Otherwise container is a confirmed orphan -> idempotently remove container + staging.
            staging_existed = bool(exec_id and (Path(self._settings.sandbox_staging_dir) / exec_id).exists())
            try:
                await self._docker.remove_container(cid)
                report.removed_orphan_containers += 1
            except Exception as exc:
                report.errors.append(f"container:{hash_container_id(cid)[:12]}:{scrub_secrets(str(exc))}")

            if exec_id:
                try:
                    if staging_existed and cleanup_staged_workspace(exec_id, settings=self._settings):
                        report.removed_staging_dirs += 1
                except Exception as exc:
                    report.errors.append(f"staging:{exec_id}:{scrub_secrets(str(exc))}")

                if local_rec is not None:
                    now_dt = datetime.now(UTC)
                    if local_rec.status in _TERMINAL_STATUSES:
                        updated = await self._update_record(
                            exec_id,
                            container_id="",
                            cleanup_status=CleanupStatus.CLEANED,
                            cleaned_at=local_rec.cleaned_at or now_dt,
                        )
                    else:
                        reason = (
                            "Lease expired before container completion."
                            if lease_active is False
                            else "Orphaned sandbox container cleaned up during reconciliation."
                        )
                        updated = await self._update_record(
                            exec_id,
                            container_id="",
                            deadline_epoch=None,
                            status=SandboxStatus.TIMED_OUT if past_deadline else SandboxStatus.FAILED,
                            cleanup_status=CleanupStatus.CLEANED,
                            completed_at=now_dt,
                            cleaned_at=now_dt,
                            error_code="SANDBOX_ORPHAN_CLEANED",
                            error_message=reason,
                        )
                    await self._report_persisted_outcome(updated)
                await self._release_local_slots(exec_id, str(labels.get("nex.user_id") or ""))

        async with self._lock:
            active_execs = set(self._active_containers.keys())

        staging_base = Path(self._settings.sandbox_staging_dir)
        if staging_base.exists() and staging_base.is_dir():
            for child in staging_base.iterdir():
                if not child.is_dir() or child.name == STATE_DIR_NAME or child.name.startswith("."):
                    continue
                if child.name in active_execs and not force_all:
                    continue
                try:
                    age = now_epoch - child.stat().st_mtime
                except OSError:
                    age = 0.0
                child_rec = self._executions.get(child.name) or (
                    saved_c.result if (saved_c := self._state_store.load(child.name)) is not None else None
                )
                child_terminal = child_rec is not None and child_rec.status.value in _TERMINAL_STATUS_VALUES
                if force_all or (
                    child.name not in active_execs
                    and (
                        child_rec is None
                        or child_terminal
                        or age > float(self._settings.sandbox_orphan_max_age_seconds)
                    )
                ):
                    try:
                        if cleanup_staged_workspace(child.name, settings=self._settings):
                            report.removed_staging_dirs += 1
                    except Exception as exc:
                        report.errors.append(f"staging:{child.name}:{scrub_secrets(str(exc))}")

        report_base = staging_base / REPORT_STAGING_DIR_NAME
        if report_base.exists() and report_base.is_dir():
            for child in report_base.iterdir():
                if not child.is_dir() or child.name.startswith("."):
                    continue
                if child.name in active_execs and not force_all:
                    continue
                try:
                    age = now_epoch - child.stat().st_mtime
                except OSError:
                    age = 0.0
                child_rec = self._executions.get(child.name) or (
                    saved_c.result if (saved_c := self._state_store.load(child.name)) is not None else None
                )
                child_terminal = child_rec is not None and child_rec.status.value in _TERMINAL_STATUS_VALUES
                if force_all or (
                    child.name not in active_execs
                    and (
                        child_rec is None
                        or child_terminal
                        or age > float(self._settings.sandbox_orphan_max_age_seconds)
                    )
                ):
                    try:
                        cleanup_staged_report_dir(child.name, settings=self._settings)
                    except Exception as exc:
                        report.errors.append(f"report_dir:{child.name}:{scrub_secrets(str(exc))}")

        # Prune aged-out terminal state files cleanly so disk usage stays bounded.
        for saved_state in self._state_store.list_all():
            if (
                saved_state.result.status in _TERMINAL_STATUSES
                and saved_state.result.cleanup_status == CleanupStatus.CLEANED
                and (now_epoch - saved_state.updated_at_epoch) > float(self._settings.sandbox_orphan_max_age_seconds)
            ):
                self._state_store.delete(saved_state.result.execution_id)

        return report
