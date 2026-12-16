"""NEX Coding Agent — Functional Verification Engine (Step 18.6).

Bridges verified per-run coding workspaces (`/coding-workspaces/<repo_uuid>/<run_id>`)
to the isolated Docker Code Sandbox via clean-room read-only snapshots, runs
allowlisted test command profiles, parses Step 17.4 structured reports, and
binds results cleanly to AgentRun, workspace revision, and applied patch hashes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any, TypedDict

from app.agents.coding.contracts import (
    CodingTask,
    FunctionalVerificationResult,
    VerificationCommandRecord,
    VerificationStatus,
)
from app.agents.coding.workspace import (
    _EXCLUDED_DIR_NAMES,
    RepositoryWorkspaceManager,
    WorkspaceDescriptor,
    WorkspaceError,
    compute_workspace_inventory_hashes,
)
from app.mcp.security import scrub_secrets_from_text
from app.sandbox.contracts import (
    CommandProfile,
    RuntimeProfile,
    SandboxOutcome,
    SandboxStatus,
    WorkspaceMode,
    WorkspaceSource,
)
from app.sandbox.exceptions import (
    SandboxAuthorizationError,
    SandboxControllerUnavailableError,
    SandboxRuntimeError,
)
from app.sandbox.manager import SandboxRuntimeManager, sandbox_runtime_manager

logger = logging.getLogger("agent_runtime.agents.coding.verification")

ALLOWED_VERIFICATION_PROFILES: dict[CommandProfile, RuntimeProfile] = {
    CommandProfile.PYTEST: RuntimeProfile.PYTHON,
    CommandProfile.PYTHON_UNITTEST: RuntimeProfile.PYTHON,
    CommandProfile.RUFF_CHECK: RuntimeProfile.PYTHON,
    CommandProfile.VITEST: RuntimeProfile.NODE,
    CommandProfile.NODE_TEST: RuntimeProfile.NODE,
}

_MAX_EXCERPT_CHARS = 4096


def compute_failure_signature(executions: list[VerificationCommandRecord]) -> str:
    """Compute a deterministic SHA-256 signature for failed verification outcomes."""
    parts: list[str] = []
    for rec in executions:
        if rec.status == SandboxStatus.SUCCEEDED.value and rec.exit_code == 0:
            continue
        failed_names = sorted(
            f"{item.get('test_file', '')}:{item.get('test_name', '')}:{item.get('error_type', '')}"
            for item in rec.failures
        )
        stderr_head = (rec.stderr_excerpt or "").strip().splitlines()[:3]
        stdout_head = (rec.stdout_excerpt or "").strip().splitlines()[-3:]
        parts.append(
            json.dumps(
                {
                    "profile": rec.command_profile,
                    "status": rec.status,
                    "exit_code": rec.exit_code,
                    "error_code": rec.error_code,
                    "timed_out": rec.timed_out,
                    "failures": failed_names,
                    "stderr_head": stderr_head,
                    "stdout_tail": stdout_head if not failed_names else [],
                },
                sort_keys=True,
            )
        )
    if not parts:
        return ""
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:24]


def _safe_read_bounded_text(path: Path, max_bytes: int = 65_536) -> str:
    if path.is_symlink() or not path.exists() or not path.is_file():
        return ""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(max_bytes)
        return raw.decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _parse_explicit_profiles(
    explicit_profiles: list[dict[str, str]] | list[tuple[RuntimeProfile, CommandProfile]] | None,
) -> tuple[list[tuple[RuntimeProfile, CommandProfile]], str]:
    if not explicit_profiles:
        return [], ""
    parsed: list[tuple[RuntimeProfile, CommandProfile]] = []
    seen: set[tuple[RuntimeProfile, CommandProfile]] = set()
    for item in explicit_profiles:
        try:
            if isinstance(item, dict):
                cmd = CommandProfile(str(item.get("command_profile", "")).strip().lower())
                rt = RuntimeProfile(
                    str(item.get("runtime_profile") or ALLOWED_VERIFICATION_PROFILES[cmd].value)
                    .strip()
                    .lower()
                )
            else:
                rt, cmd = item
            expected_rt = ALLOWED_VERIFICATION_PROFILES.get(cmd)
            if expected_rt is None or expected_rt != rt:
                return [], f"Unsupported or mismatched command/runtime profile pair: {rt}/{cmd}."
        except ValueError as exc:
            return [], f"Unsupported verification profile configuration: {exc}"
        pair = (rt, cmd)
        if pair not in seen:
            seen.add(pair)
            parsed.append(pair)
    return parsed, ""


def detect_verification_profiles(
    workspace_path: Path,
    *,
    explicit_profiles: list[dict[str, str]] | list[tuple[RuntimeProfile, CommandProfile]] | None = None,
    changed_files: list[str] | None = None,
) -> tuple[list[tuple[RuntimeProfile, CommandProfile]], str]:
    """Detect approved test profiles supported by an existing modified coding workspace."""
    if explicit_profiles:
        return _parse_explicit_profiles(explicit_profiles)

    if workspace_path.is_symlink() or not workspace_path.exists() or not workspace_path.is_dir():
        return [], "Modified coding workspace does not exist or is unsafe."

    ws_resolved = workspace_path.resolve()
    py_test_files: list[Path] = []
    js_test_files: list[Path] = []
    has_pytest_marker = False
    has_unittest_hint = False
    has_pkg_json = False
    pkg_text = ""

    scanned = 0
    for current_root, dir_names, file_names in os.walk(ws_resolved, followlinks=False):
        current_path = Path(current_root)
        dir_names[:] = sorted(
            d
            for d in dir_names
            if d.lower() not in _EXCLUDED_DIR_NAMES and not (current_path / d).is_symlink()
        )
        for fname in sorted(file_names):
            scanned += 1
            if scanned > 5000:
                break
            fpath = current_path / fname
            if fpath.is_symlink():
                continue
            lower = fname.lower()
            rel_posix = fpath.relative_to(ws_resolved).as_posix().lower()

            if lower in {"pytest.ini", "conftest.py"}:
                has_pytest_marker = True
            elif lower in {"pyproject.toml", "setup.cfg", "requirements.txt", "requirements-dev.txt"}:
                content = _safe_read_bounded_text(fpath)
                if "pytest" in content.lower():
                    has_pytest_marker = True
            elif lower == "package.json" and fpath.parent == ws_resolved:
                has_pkg_json = True
                pkg_text = _safe_read_bounded_text(fpath)

            if (lower.startswith("test_") or lower.endswith("_test.py")) and lower.endswith(".py"):
                py_test_files.append(fpath)
                if not has_pytest_marker:
                    content = _safe_read_bounded_text(fpath, max_bytes=16_384)
                    if "import pytest" in content or "from pytest" in content:
                        has_pytest_marker = True
                    elif "unittest" in content and "TestCase" in content:
                        has_unittest_hint = True
            elif (
                lower.endswith((".test.js", ".spec.js", ".test.jsx", ".spec.jsx", ".test.mjs", ".spec.mjs", ".test.ts", ".spec.ts"))
                or (rel_posix.startswith("tests/") and lower.endswith((".js", ".jsx", ".mjs")))
            ):
                js_test_files.append(fpath)
        if scanned > 5000:
            break

    profiles: list[tuple[RuntimeProfile, CommandProfile]] = []
    unsupported_notes: list[str] = []

    if py_test_files or (has_pytest_marker and any(f.endswith(".py") for f in (changed_files or []))):
        if has_unittest_hint and not has_pytest_marker:
            profiles.append((RuntimeProfile.PYTHON, CommandProfile.PYTHON_UNITTEST))
        else:
            profiles.append((RuntimeProfile.PYTHON, CommandProfile.PYTEST))

    if has_pkg_json:
        pkg_lower = pkg_text.lower()
        try:
            pkg_data = json.loads(pkg_text) if pkg_text else {}
        except json.JSONDecodeError:
            pkg_data = {}
        raw_scripts = pkg_data.get("scripts")
        scripts = raw_scripts if isinstance(raw_scripts, dict) else {}
        deps = {}
        for dep_key in ("dependencies", "devDependencies"):
            section = pkg_data.get(dep_key)
            if isinstance(section, dict):
                deps.update(section)
        test_script = str(scripts.get("test") or "").lower()

        if "vitest" in deps or "vitest" in test_script or "vitest" in pkg_lower:
            if js_test_files or "vitest" in test_script:
                profiles.append((RuntimeProfile.NODE, CommandProfile.VITEST))
        elif "node --test" in test_script or (js_test_files and "jest" not in deps and "mocha" not in deps):
            profiles.append((RuntimeProfile.NODE, CommandProfile.NODE_TEST))
        elif "jest" in deps or "mocha" in deps or "jest" in test_script or "mocha" in test_script:
            unsupported_notes.append(
                "Repository package.json uses an unsupported JS test runner (sandbox supports vitest and node_test)."
            )

    if profiles:
        return profiles, ""

    reason = (
        "; ".join(unsupported_notes)
        if unsupported_notes
        else "No supported Python or Node.js test suite was detected in the modified coding workspace."
    )
    return [], reason


def _sanitize_failures(failures: list[Any]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in failures[:25]:
        raw = item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item or {})
        cleaned.append(
            {
                "test_name": scrub_secrets_from_text(str(raw.get("test_name") or ""))[:256],
                "test_file": scrub_secrets_from_text(str(raw.get("test_file") or ""))[:512],
                "error_type": scrub_secrets_from_text(str(raw.get("error_type") or ""))[:128],
                "message": scrub_secrets_from_text(str(raw.get("message") or ""))[:1024],
                "traceback": scrub_secrets_from_text(str(raw.get("traceback") or ""))[:2048],
            }
        )
    return cleaned


def _outcome_to_command_record(outcome: SandboxOutcome) -> VerificationCommandRecord:
    report = outcome.test_report
    failures = _sanitize_failures(report.failures) if report is not None else []
    return VerificationCommandRecord(
        execution_id=outcome.execution_id,
        runtime_profile=outcome.runtime_profile,
        command_profile=outcome.command_profile,
        argv=list(outcome.argv),
        status=outcome.status,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        timed_out=outcome.timed_out,
        oom_killed=outcome.oom_killed,
        report_status=report.report_status if report is not None else "unavailable",
        framework=report.framework if report is not None else "",
        total_tests=report.total_tests if report is not None else None,
        passed_tests=report.passed_tests if report is not None else None,
        failed_tests=report.failed_tests if report is not None else None,
        skipped_tests=report.skipped_tests if report is not None else None,
        error_count=report.error_count if report is not None else None,
        failures=failures,
        stdout_excerpt=scrub_secrets_from_text(outcome.stdout_excerpt)[:_MAX_EXCERPT_CHARS],
        stderr_excerpt=scrub_secrets_from_text(outcome.stderr_excerpt)[:_MAX_EXCERPT_CHARS],
        truncated_output=bool(outcome.truncated_stdout or outcome.truncated_stderr),
        error_code=str(outcome.error_code or ""),
        error_message=scrub_secrets_from_text(outcome.error_message)[:1024],
        cleanup_status=outcome.cleanup_status,
    )


class _AggregatedCounts(TypedDict):
    total_tests: int | None
    passed_tests: int | None
    failed_tests: int | None
    skipped_tests: int | None
    error_count: int | None
    duration_ms: float | None


def _aggregate_counts(records: list[VerificationCommandRecord]) -> _AggregatedCounts:
    duration_total = sum(r.duration_ms for r in records if r.duration_ms is not None)
    parsed_records = [
        r for r in records if r.report_status == "parsed" and r.total_tests is not None
    ]
    if not parsed_records or len(parsed_records) != len(records):
        return {
            "total_tests": None,
            "passed_tests": None,
            "failed_tests": None,
            "skipped_tests": None,
            "error_count": None,
            "duration_ms": duration_total if records else None,
        }
    return {
        "total_tests": sum(int(r.total_tests or 0) for r in parsed_records),
        "passed_tests": sum(int(r.passed_tests or 0) for r in parsed_records),
        "failed_tests": sum(int(r.failed_tests or 0) for r in parsed_records),
        "skipped_tests": sum(int(r.skipped_tests or 0) for r in parsed_records),
        "error_count": sum(int(r.error_count or 0) for r in parsed_records),
        "duration_ms": duration_total,
    }


class FunctionalVerificationEngine:
    """Runs bounded, isolated functional verification on modified Coding Agent workspaces."""

    def __init__(
        self,
        *,
        workspace_manager: RepositoryWorkspaceManager | None = None,
        sandbox_manager: SandboxRuntimeManager | None = None,
    ) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()
        self._sandbox_manager = sandbox_manager or sandbox_runtime_manager

    async def prepare_verification(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        expected_base_revision: str = "",
        explicit_profiles: list[dict[str, str]] | None = None,
        changed_files: list[str] | None = None,
        correlation_id: str = "",
    ) -> tuple[WorkspaceDescriptor, list[tuple[RuntimeProfile, CommandProfile]], str]:
        """Verify workspace identity/ownership and detect supported test command profiles."""
        descriptor = await self._workspace_manager.verify_existing_run_workspace(
            task=task,
            actor_user_id=actor_user_id,
            expected_base_revision=expected_base_revision,
            correlation_id=correlation_id,
        )
        profiles, unavailable_reason = detect_verification_profiles(
            descriptor.workspace_path,
            explicit_profiles=explicit_profiles,
            changed_files=changed_files,
        )
        return descriptor, profiles, unavailable_reason

    async def verify_workspace(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        attempt_number: int,
        expected_base_revision: str = "",
        applied_patch_hashes: dict[str, str] | None = None,
        profiles: list[tuple[RuntimeProfile, CommandProfile]] | None = None,
        explicit_profiles: list[dict[str, str]] | None = None,
        changed_files: list[str] | None = None,
        sandbox_executions_used: int = 0,
        max_sandbox_executions: int = 6,
        timeout_seconds: int | None = None,
        correlation_id: str = "",
        cancellation_event: asyncio.Event | None = None,
    ) -> FunctionalVerificationResult:
        """Execute isolated read-only sandbox verification against the exact modified run workspace."""
        verification_id = f"ver-{uuid.uuid4().hex[:12]}"
        patch_hashes = dict(applied_patch_hashes or {})

        try:
            descriptor = await self._workspace_manager.verify_existing_run_workspace(
                task=task,
                actor_user_id=actor_user_id,
                expected_base_revision=expected_base_revision,
                correlation_id=correlation_id,
            )
        except WorkspaceError as exc:
            return FunctionalVerificationResult(
                verification_id=verification_id,
                task_id=task.task_id,
                agent_run_id=task.agent_run_id,
                repository_id=task.repository_id,
                attempt_number=attempt_number,
                verification_status=VerificationStatus.ERROR,
                workspace_revision=expected_base_revision,
                applied_patch_hashes=patch_hashes,
                unavailable_reason=scrub_secrets_from_text(exc.message),
                summary=f"Modified workspace verification failed closed: {exc.message}",
            )

        selected_profiles = list(profiles or [])
        unavailable_reason = ""
        if not selected_profiles:
            selected_profiles, unavailable_reason = detect_verification_profiles(
                descriptor.workspace_path,
                explicit_profiles=explicit_profiles,
                changed_files=changed_files,
            )

        if not selected_profiles:
            return FunctionalVerificationResult(
                verification_id=verification_id,
                task_id=task.task_id,
                agent_run_id=task.agent_run_id,
                repository_id=task.repository_id,
                attempt_number=attempt_number,
                verification_status=VerificationStatus.VERIFICATION_UNAVAILABLE,
                workspace_revision=descriptor.base_revision,
                applied_patch_hashes=patch_hashes,
                unavailable_reason=unavailable_reason,
                summary=unavailable_reason or "Functional verification is unavailable.",
            )

        if sandbox_executions_used + len(selected_profiles) > max_sandbox_executions:
            return FunctionalVerificationResult(
                verification_id=verification_id,
                task_id=task.task_id,
                agent_run_id=task.agent_run_id,
                repository_id=task.repository_id,
                attempt_number=attempt_number,
                verification_status=VerificationStatus.ERROR,
                workspace_revision=descriptor.base_revision,
                applied_patch_hashes=patch_hashes,
                unavailable_reason=(
                    f"Sandbox verification quota exceeded ({sandbox_executions_used}/"
                    f"{max_sandbox_executions} executions used)."
                ),
                summary="Verification stopped because the per-run sandbox execution quota was exhausted.",
            )

        pre_hashes = compute_workspace_inventory_hashes(descriptor.workspace_path)
        records: list[VerificationCommandRecord] = []

        for rt, cmd in selected_profiles:
            if cancellation_event is not None and cancellation_event.is_set():
                return FunctionalVerificationResult(
                    verification_id=verification_id,
                    task_id=task.task_id,
                    agent_run_id=task.agent_run_id,
                    repository_id=task.repository_id,
                    attempt_number=attempt_number,
                    verification_status=VerificationStatus.CANCELLED,
                    workspace_revision=descriptor.base_revision,
                    applied_patch_hashes=patch_hashes,
                    command_profiles_executed=[r.command_profile for r in records],
                    executions=records,
                    sandbox_execution_ids=[r.execution_id for r in records if r.execution_id],
                    summary="Functional verification cancelled prior to sandbox completion.",
                )
            try:
                outcome = await self._sandbox_manager.run(
                    run_id=task.agent_run_id,
                    user_id=actor_user_id,
                    repository_id=task.repository_id,
                    runtime_profile=rt,
                    command_profile=cmd,
                    workspace_mode=WorkspaceMode.READ_ONLY,
                    workspace_source=WorkspaceSource.CODING_WORKSPACE,
                    coding_run_id=task.agent_run_id,
                    workflow_name="coding",
                    timeout_seconds=timeout_seconds,
                    correlation_id=correlation_id,
                    cancellation_event=cancellation_event,
                )
                records.append(_outcome_to_command_record(outcome))
            except asyncio.CancelledError:
                raise
            except (SandboxControllerUnavailableError, SandboxAuthorizationError, SandboxRuntimeError) as exc:
                safe_msg = scrub_secrets_from_text(getattr(exc, "message", str(exc)))[:512]
                code = str(getattr(exc, "code", "SANDBOX_ERROR"))
                records.append(
                    VerificationCommandRecord(
                        execution_id="",
                        runtime_profile=rt.value,
                        command_profile=cmd.value,
                        status="failed",
                        error_code=code,
                        error_message=safe_msg,
                        cleanup_status="pending",
                    )
                )
                return FunctionalVerificationResult(
                    verification_id=verification_id,
                    task_id=task.task_id,
                    agent_run_id=task.agent_run_id,
                    repository_id=task.repository_id,
                    attempt_number=attempt_number,
                    verification_status=(
                        VerificationStatus.VERIFICATION_UNAVAILABLE
                        if code in {"SANDBOX_DISABLED", "SANDBOX_CONTROLLER_UNAVAILABLE"}
                        else VerificationStatus.ERROR
                    ),
                    workspace_revision=descriptor.base_revision,
                    applied_patch_hashes=patch_hashes,
                    command_profiles_executed=[r.command_profile for r in records],
                    executions=records,
                    sandbox_execution_ids=[r.execution_id for r in records if r.execution_id],
                    failure_signature=compute_failure_signature(records),
                    unavailable_reason=safe_msg,
                    summary=f"Sandbox verification infrastructure error ({code}): {safe_msg}",
                )

        post_hashes = compute_workspace_inventory_hashes(descriptor.workspace_path)
        if post_hashes != pre_hashes:
            return FunctionalVerificationResult(
                verification_id=verification_id,
                task_id=task.task_id,
                agent_run_id=task.agent_run_id,
                repository_id=task.repository_id,
                attempt_number=attempt_number,
                verification_status=VerificationStatus.ERROR,
                workspace_revision=descriptor.base_revision,
                applied_patch_hashes=patch_hashes,
                command_profiles_executed=[r.command_profile for r in records],
                executions=records,
                sandbox_execution_ids=[r.execution_id for r in records if r.execution_id],
                failure_signature="workspace-mutated-during-verification",
                summary="Coding workspace contents changed unexpectedly during read-only sandbox verification.",
            )

        counts = _aggregate_counts(records)
        exec_ids = [r.execution_id for r in records if r.execution_id]
        profiles_run = [r.command_profile for r in records]

        if any(r.status == SandboxStatus.CANCELLED.value for r in records):
            return FunctionalVerificationResult(
                verification_id=verification_id,
                task_id=task.task_id,
                agent_run_id=task.agent_run_id,
                repository_id=task.repository_id,
                attempt_number=attempt_number,
                verification_status=VerificationStatus.CANCELLED,
                workspace_revision=descriptor.base_revision,
                applied_patch_hashes=patch_hashes,
                command_profiles_executed=profiles_run,
                executions=records,
                sandbox_execution_ids=exec_ids,
                **counts,
                failure_signature=compute_failure_signature(records),
                summary="Sandbox verification run was cancelled.",
            )

        if any(r.status == SandboxStatus.TIMED_OUT.value or r.timed_out for r in records):
            return FunctionalVerificationResult(
                verification_id=verification_id,
                task_id=task.task_id,
                agent_run_id=task.agent_run_id,
                repository_id=task.repository_id,
                attempt_number=attempt_number,
                verification_status=VerificationStatus.TIMED_OUT,
                workspace_revision=descriptor.base_revision,
                applied_patch_hashes=patch_hashes,
                command_profiles_executed=profiles_run,
                executions=records,
                sandbox_execution_ids=exec_ids,
                **counts,
                failure_signature=compute_failure_signature(records),
                summary="Sandbox verification timed out before test completion.",
            )

        all_succeeded = all(
            r.status == SandboxStatus.SUCCEEDED.value and r.exit_code == 0 for r in records
        )
        if all_succeeded:
            if counts["total_tests"] == 0 and any(
                r.command_profile in {"pytest", "python_unittest", "vitest", "node_test"}
                for r in records
            ):
                return FunctionalVerificationResult(
                    verification_id=verification_id,
                    task_id=task.task_id,
                    agent_run_id=task.agent_run_id,
                    repository_id=task.repository_id,
                    attempt_number=attempt_number,
                    verification_status=VerificationStatus.VERIFICATION_UNAVAILABLE,
                    workspace_revision=descriptor.base_revision,
                    applied_patch_hashes=patch_hashes,
                    command_profiles_executed=profiles_run,
                    executions=records,
                    sandbox_execution_ids=exec_ids,
                    **counts,
                    unavailable_reason="Test runner collected zero tests in modified workspace.",
                    summary="Sandbox test command executed cleanly but collected zero tests; functional verification unavailable.",
                )
            passed_note = (
                f"{counts['passed_tests']}/{counts['total_tests']} passed"
                if counts["total_tests"] is not None
                else f"{len(records)} profile(s) exited 0"
            )
            return FunctionalVerificationResult(
                verification_id=verification_id,
                task_id=task.task_id,
                agent_run_id=task.agent_run_id,
                repository_id=task.repository_id,
                attempt_number=attempt_number,
                verification_status=VerificationStatus.PASSED,
                workspace_revision=descriptor.base_revision,
                applied_patch_hashes=patch_hashes,
                command_profiles_executed=profiles_run,
                executions=records,
                sandbox_execution_ids=exec_ids,
                **counts,
                summary=f"Functional verification passed ({passed_note}).",
            )

        # pytest exit code 5 means zero tests collected
        if any(r.command_profile == "pytest" and r.exit_code == 5 for r in records) and all(
            (r.exit_code in (0, 5)) for r in records
        ):
            return FunctionalVerificationResult(
                verification_id=verification_id,
                task_id=task.task_id,
                agent_run_id=task.agent_run_id,
                repository_id=task.repository_id,
                attempt_number=attempt_number,
                verification_status=VerificationStatus.VERIFICATION_UNAVAILABLE,
                workspace_revision=descriptor.base_revision,
                applied_patch_hashes=patch_hashes,
                command_profiles_executed=profiles_run,
                executions=records,
                sandbox_execution_ids=exec_ids,
                **counts,
                unavailable_reason="Pytest collected zero tests (exit code 5).",
                summary="Functional verification unavailable because pytest collected no tests.",
            )

        sig = compute_failure_signature(records)
        return FunctionalVerificationResult(
            verification_id=verification_id,
            task_id=task.task_id,
            agent_run_id=task.agent_run_id,
            repository_id=task.repository_id,
            attempt_number=attempt_number,
            verification_status=VerificationStatus.FAILED,
            workspace_revision=descriptor.base_revision,
            applied_patch_hashes=patch_hashes,
            command_profiles_executed=profiles_run,
            executions=records,
            sandbox_execution_ids=exec_ids,
            **counts,
            failure_signature=sig,
            summary=(
                f"Functional verification failed ({counts['failed_tests']} failed, "
                f"{counts['error_count']} errors)."
                if counts["total_tests"] is not None
                else f"Functional verification failed in {', '.join(profiles_run)}."
            ),
        )
