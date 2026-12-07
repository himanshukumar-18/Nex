"""NEX Sandbox Controller — Execution Lifecycle Manager (Step 17).

Coordinates validation, security capability probing, clean-room staging,
idempotency & concurrency control, container spawn/wait/kill, bounded secret-
scrubbed log capture, deterministic teardown, and orphan reconciliation.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.logging import scrub_secrets
from app.engine.contracts import (
    CleanupStatus,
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
from app.engine.workspace_staging import cleanup_staged_workspace, stage_clean_workspace

logger = logging.getLogger("sandbox_controller.manager")


class SandboxManagerError(Exception):
    """Domain error mapped cleanly to HTTP responses."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


class SandboxExecutionManager:
    """Manages disposable Docker container executions strictly in-process."""

    def __init__(self, settings: Settings, docker_client: DockerEngineClient) -> None:
        self._settings = settings
        self._docker = docker_client
        self._semaphore = asyncio.Semaphore(settings.sandbox_max_concurrent_executions)
        self._executions: dict[str, SandboxExecutionResult] = {}
        self._active_containers: dict[str, str] = {}
        self._cancelled_ids: set[str] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._lock = asyncio.Lock()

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
                warnings=[f"Docker Engine unreachable: {exc}"],
            )

        available_images: dict[str, bool] = {}
        for profile, ref in allowlist.items():
            try:
                available_images[profile] = await self._docker.image_exists(ref)
            except Exception:
                available_images[profile] = False

        return assess_host_capabilities(info, self._settings, available_images)

    async def submit_execution(self, req: SandboxExecutionRequest) -> SandboxExecutionResult:
        """Validate, stage, execute, and clean up a disposable sandbox container."""
        if not self._settings.sandbox_enabled:
            raise SandboxManagerError(
                503,
                "SANDBOX_DISABLED",
                "Code sandbox execution is disabled by server configuration.",
            )

        exec_id = (req.execution_id or str(uuid.uuid4())).strip().lower()

        # Idempotent reuse if execution_id was already registered.
        async with self._lock:
            existing = self._executions.get(exec_id)
            if existing is not None:
                return existing

        try:
            argv = build_command_argv(req)
            image_ref = resolve_allowed_image(req, self._settings)
        except SandboxPolicyError as exc:
            raise SandboxManagerError(400, exc.code, exc.message) from exc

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
            # Enforce offline-built allowlisted images: never auto-pull arbitrary images on user run.
            raise SandboxManagerError(
                503,
                "SANDBOX_IMAGE_MISSING",
                f"Allowlisted sandbox image '{image_ref}' is not built/present on Docker daemon.",
            )

        # If require_image_digest is enabled, verify local image RepoDigests actually match if pinned.
        if "@" in image_ref:
            img_meta = await self._docker.inspect_image(image_ref)
            repo_digests = img_meta.get("RepoDigests") or []
            if repo_digests and image_ref not in repo_digests:
                raise SandboxManagerError(
                    503,
                    "SANDBOX_IMAGE_DIGEST_MISMATCH",
                    "Local image digest does not match pinned allowlist digest.",
                )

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
            seccomp_applied=capabilities.seccomp_supported,
            seccomp_mode="custom-allowlist" if capabilities.seccomp_supported else "disabled",
            apparmor_applied=capabilities.apparmor_supported
            and bool(self._settings.sandbox_apparmor_profile.strip()),
            apparmor_profile=(
                self._settings.sandbox_apparmor_profile.strip()
                if capabilities.apparmor_supported and self._settings.sandbox_apparmor_profile.strip()
                else None
            ),
            rootless_daemon=capabilities.rootless_supported,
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
        async with self._lock:
            self._executions[exec_id] = record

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
        async with self._lock:
            return self._executions.get(execution_id.strip().lower())

    async def cancel_execution(self, execution_id: str) -> SandboxExecutionResult | None:
        exec_id = execution_id.strip().lower()
        async with self._lock:
            rec = self._executions.get(exec_id)
            if rec is None:
                return None
            self._cancelled_ids.add(exec_id)
            container_id = self._active_containers.get(exec_id)
            if rec.status in (SandboxStatus.QUEUED, SandboxStatus.CREATING, SandboxStatus.RUNNING):
                rec = rec.model_copy(update={"status": SandboxStatus.CANCELLING})
                self._executions[exec_id] = rec

        if container_id:
            try:
                await self._docker.kill_container(container_id, signal="SIGKILL")
            except Exception as exc:
                logger.warning("Failed to kill cancelled container [exec=%s]: %s", exec_id, exc)
        return await self.get_execution(exec_id)

    async def _update_record(self, exec_id: str, **updates: Any) -> SandboxExecutionResult:
        async with self._lock:
            current = self._executions[exec_id]
            updated = current.model_copy(update=updates)
            self._executions[exec_id] = updated
            return updated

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

        async with self._semaphore:
            if execution_id in self._cancelled_ids:
                return await self._update_record(
                    execution_id,
                    status=SandboxStatus.CANCELLED,
                    cleanup_status=CleanupStatus.CLEANED,
                    completed_at=datetime.now(UTC),
                    cleaned_at=datetime.now(UTC),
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
                )
                staged_ok = True

                await self._update_record(
                    execution_id,
                    staged_files=staged.staged_files,
                    staged_bytes=staged.staged_bytes,
                    skipped_files=staged.skipped_files,
                )

                spec, sec_summary = build_container_spec(
                    req=req,
                    execution_id=execution_id,
                    image_ref=image_ref,
                    argv=argv,
                    settings=self._settings,
                    capabilities=capabilities,
                    workspace_mount=staged.mount_spec,
                )

                container_name = f"nex-sbx-{execution_id[:24]}"
                container_id = await self._docker.create_container(container_name, spec)
                async with self._lock:
                    self._active_containers[execution_id] = container_id

                started_at = datetime.now(UTC)
                await self._docker.start_container(container_id)
                await self._update_record(
                    execution_id,
                    status=SandboxStatus.RUNNING,
                    container_id_hash=hash_container_id(container_id),
                    security_profile=sec_summary,
                    started_at=started_at,
                )

                if execution_id in self._cancelled_ids:
                    await self._docker.kill_container(container_id, signal="SIGKILL")

                timed_out = False
                exit_code: int | None = None
                try:
                    wait_res = await asyncio.wait_for(
                        self._docker.wait_container(
                            container_id, timeout_seconds=float(eff_timeout)
                        ),
                        timeout=float(eff_timeout),
                    )
                    raw_code = wait_res.get("StatusCode")
                    exit_code = int(raw_code) if raw_code is not None else None
                except TimeoutError:
                    timed_out = True
                    await self._docker.kill_container(container_id, signal="SIGKILL")
                    try:
                        wait_res = await self._docker.wait_container(
                            container_id, timeout_seconds=5.0
                        )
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

                stdout_str = ""
                stderr_str = ""
                stdout_bytes = 0
                stderr_bytes = 0
                trunc_out = False
                trunc_err = False
                try:
                    (
                        stdout_str,
                        stderr_str,
                        stdout_bytes,
                        stderr_bytes,
                        trunc_out,
                        trunc_err,
                    ) = await self._docker.fetch_logs(
                        container_id,
                        max_stream_bytes=self._settings.sandbox_max_output_bytes,
                    )
                    stdout_str = scrub_secrets(stdout_str)
                    stderr_str = scrub_secrets(stderr_str)
                except Exception as exc:
                    logger.warning("Failed fetching logs [exec=%s]: %s", execution_id, exc)

                duration_ms = round((time.monotonic() - started_monotonic) * 1000.0, 2)
                completed_at = datetime.now(UTC)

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

                await self._update_record(
                    execution_id,
                    status=final_status,
                    exit_code=exit_code,
                    timed_out=timed_out,
                    oom_killed=oom_killed,
                    stdout_excerpt=stdout_str,
                    stderr_excerpt=stderr_str,
                    stdout_bytes=stdout_bytes,
                    stderr_bytes=stderr_bytes,
                    truncated_stdout=trunc_out,
                    truncated_stderr=trunc_err,
                    duration_ms=duration_ms,
                    completed_at=completed_at,
                    error_code=err_code,
                    error_message=err_msg,
                )

            except SandboxPolicyError as exc:
                await self._update_record(
                    execution_id,
                    status=SandboxStatus.FAILED,
                    completed_at=datetime.now(UTC),
                    duration_ms=round((time.monotonic() - started_monotonic) * 1000.0, 2),
                    error_code=exc.code,
                    error_message=exc.message,
                )
            except DockerEngineError as exc:
                logger.error("Docker Engine failure [exec=%s]: %s", execution_id, exc.message)
                await self._update_record(
                    execution_id,
                    status=SandboxStatus.FAILED,
                    completed_at=datetime.now(UTC),
                    duration_ms=round((time.monotonic() - started_monotonic) * 1000.0, 2),
                    error_code="SANDBOX_ENGINE_ERROR",
                    error_message=scrub_secrets(exc.message),
                )
            except Exception as exc:
                logger.exception("Unexpected sandbox execution error [exec=%s]", execution_id)
                await self._update_record(
                    execution_id,
                    status=SandboxStatus.FAILED,
                    completed_at=datetime.now(UTC),
                    duration_ms=round((time.monotonic() - started_monotonic) * 1000.0, 2),
                    error_code="SANDBOX_INTERNAL_ERROR",
                    error_message=scrub_secrets(str(exc)),
                )
            finally:
                cleanup_ok = True
                if container_id:
                    try:
                        await self._docker.remove_container(container_id)
                    except Exception as exc:
                        cleanup_ok = False
                        logger.error(
                            "Orphaned sandbox container cleanup failed [exec=%s]: %s",
                            execution_id,
                            exc,
                        )
                if staged_ok:
                    try:
                        removed = cleanup_staged_workspace(
                            execution_id, settings=self._settings
                        )
                        if not removed:
                            cleanup_ok = False
                    except Exception as exc:
                        cleanup_ok = False
                        logger.error(
                            "Sandbox workspace staging cleanup failed [exec=%s]: %s",
                            execution_id,
                            exc,
                        )

                async with self._lock:
                    self._active_containers.pop(execution_id, None)

                final_record = await self._update_record(
                    execution_id,
                    cleanup_status=(
                        CleanupStatus.CLEANED if cleanup_ok else CleanupStatus.CLEANUP_FAILED
                    ),
                    cleaned_at=datetime.now(UTC) if cleanup_ok else None,
                )
            return final_record

    async def reconcile_orphans(self, *, force_all: bool = False) -> ReconcileReport:
        """Remove dead/stale nex.managed=true containers and orphaned staging directories."""
        report = ReconcileReport()
        active_cids = set(self._active_containers.values())
        active_execs = set(self._active_containers.keys())
        now_epoch = time.time()

        try:
            containers = await self._docker.list_managed_containers()
            report.inspected_containers = len(containers)
            for item in containers:
                cid = str(item.get("Id") or "")
                state = str(item.get("State") or "").lower()
                created_epoch = float(item.get("Created") or now_epoch)
                age_seconds = max(0.0, now_epoch - created_epoch)
                is_active = cid in active_cids
                is_stale = age_seconds > float(self._settings.sandbox_orphan_max_age_seconds)
                if (not is_active and (force_all or state != "running" or is_stale)) or (
                    force_all and is_stale
                ):
                    try:
                        await self._docker.remove_container(cid)
                        report.removed_orphan_containers += 1
                    except Exception as exc:
                        report.errors.append(f"container:{cid[:12]}:{exc}")
        except Exception as exc:
            report.errors.append(f"list_containers:{exc}")

        staging_base = Path(self._settings.sandbox_staging_dir)
        if staging_base.exists() and staging_base.is_dir():
            for child in staging_base.iterdir():
                if not child.is_dir():
                    continue
                if child.name in active_execs and not force_all:
                    continue
                try:
                    age = now_epoch - child.stat().st_mtime
                except OSError:
                    age = 0.0
                if force_all or (
                    child.name not in active_execs
                    and (
                        child.name not in self._executions
                        or age > float(self._settings.sandbox_orphan_max_age_seconds)
                    )
                ):
                    try:
                        if cleanup_staged_workspace(child.name, settings=self._settings):
                            report.removed_staging_dirs += 1
                    except Exception as exc:
                        report.errors.append(f"staging:{child.name}:{exc}")

        return report
