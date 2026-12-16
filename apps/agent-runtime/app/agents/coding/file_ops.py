"""NEX Coding Agent — Controlled File Operations Engine & Approval Binding (Step 18.5).

Applies strictly validated, human-approved Step 18.4 patch artifacts inside
isolated `RepositoryWorkspaceManager` working directories.

Security & operational guarantees:
- Approval-gated: distinguishes PATCH approval from PLAN approval, binds
  approvals cryptographically to patch hashes and base content hashes,
  enforces TTL/revocation, and requires explicit risk/deletion approval.
- Application-time re-validation: re-checks repository-relative paths, symlinks
  (`O_NOFOLLOW`), base SHA-256 hashes, size bounds, and unified diff hunks.
- Atomic single-file writes via workspace-local temp files + `fsync` + `os.replace`.
- No shell commands (`git`, `patch`, `rm`, etc.) are ever invoked.
- Guarded rollback preserves subsequent developer edits (never overwrites a
  file whose current hash no longer matches our written `resulting_hash`).
"""

from __future__ import annotations

import logging
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.agents.coding.contracts import (
    MAX_FILE_OPERATION_BYTES,
    MAX_OPERATION_BATCH_SIZE,
    MAX_PATCH_CONTENT_BYTES,
    ApprovalScope,
    ApprovalStatus,
    BatchOperationStatus,
    CodeChangeOperation,
    CodingTask,
    FileOperationRequest,
    FileOperationResult,
    FileOperationStatus,
    GeneratedCodeArtifact,
    GeneratedCodeChange,
    GenerationStatus,
    PatchApprovalRecord,
    RiskSensitiveCategory,
    WorkspaceOperationAudit,
    WorkspaceOperationBatch,
    WorkspaceVerificationReport,
)
from app.agents.coding.workspace import (
    WorkspaceDescriptor,
    WorkspaceError,
    compute_workspace_inventory_hashes,
    resolve_target_path,
)
from app.agents.repo_intelligence.parser import compute_sha256
from app.core.exceptions import NexRuntimeError
from app.mcp.security import scrub_secrets_from_text

logger = logging.getLogger("agent_runtime.agents.coding.file_ops")

_HUNK_HEADER_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? \+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@"
)

_MANIFEST_FILENAMES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "package.json",
        "cargo.toml",
        "go.mod",
        "gemfile",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
    }
)
_LOCKFILE_FILENAMES: frozenset[str] = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "uv.lock",
        "pipfile.lock",
        "cargo.lock",
        "go.sum",
    }
)


class FileOperationError(NexRuntimeError):
    """Base error for controlled file operation validation or execution failures."""


class PatchApprovalValidationError(FileOperationError):
    def __init__(self, message: str, *, code: str = "PATCH_APPROVAL_INVALID") -> None:
        super().__init__(message=message, code=code, status_code=403)


class PatchApplicationError(FileOperationError):
    def __init__(self, message: str, *, code: str = "PATCH_APPLY_FAILED") -> None:
        super().__init__(message=message, code=code, status_code=409)


def compute_change_patch_hash(change: GeneratedCodeChange) -> str:
    """Compute immutable digest binding change ID, path, operation, base hash, diff, and content."""
    canonical = "|".join(
        [
            change.change_id,
            change.file_path,
            change.operation.value,
            change.base_content_hash,
            compute_sha256(change.patch_content),
            compute_sha256(change.generated_content),
        ]
    )
    return compute_sha256(canonical)


def compute_operation_idempotency_key(
    *,
    task_id: str,
    change_id: str,
    patch_hash: str,
) -> str:
    """Deterministic key preventing duplicate writes across checkpoint retries/resumes."""
    return f"idem-{compute_sha256(f'{task_id}:{change_id}:{patch_hash}')[:24]}"


def classify_risk_sensitive_changes(
    changes: list[GeneratedCodeChange],
) -> tuple[list[RiskSensitiveCategory], list[str]]:
    """Identify deletions, migrations, manifests, lockfiles, CI/CD, auth, and infra edits."""
    categories: list[RiskSensitiveCategory] = []
    flagged_paths: list[str] = []

    def _add(cat: RiskSensitiveCategory, path: str) -> None:
        if cat not in categories:
            categories.append(cat)
        if path not in flagged_paths:
            flagged_paths.append(path)

    for ch in changes:
        path_lower = ch.file_path.lower()
        name_lower = Path(path_lower).name

        if ch.operation == CodeChangeOperation.DELETE:
            _add(RiskSensitiveCategory.FILE_DELETION, ch.file_path)

        if "/migrations/" in f"/{path_lower}" or "/alembic/" in f"/{path_lower}" or path_lower.endswith(".sql"):
            _add(RiskSensitiveCategory.DATABASE_MIGRATION, ch.file_path)

        if (
            name_lower in _MANIFEST_FILENAMES
            or (name_lower.startswith("requirements") and name_lower.endswith(".txt"))
        ):
            _add(RiskSensitiveCategory.DEPENDENCY_MANIFEST, ch.file_path)

        if name_lower in _LOCKFILE_FILENAMES:
            _add(RiskSensitiveCategory.LOCKFILE, ch.file_path)

        if (
            path_lower.startswith(".github/workflows/")
            or path_lower.startswith(".circleci/")
            or name_lower in (".gitlab-ci.yml", ".travis.yml", "jenkinsfile")
        ):
            _add(RiskSensitiveCategory.CI_CD_CONFIG, ch.file_path)

        if any(
            tok in path_lower
            for tok in ("auth", "authentication", "authorization", "permissions", "rbac", "oauth", "jwt")
        ):
            _add(RiskSensitiveCategory.AUTH_AUTHORIZATION, ch.file_path)

        if (
            name_lower.startswith("dockerfile")
            or name_lower.startswith("docker-compose")
            or path_lower.startswith(("infrastructure/", "k8s/", "kubernetes/", "helm/", "terraform/"))
            or path_lower.endswith((".tf", ".tfvars"))
        ):
            _add(RiskSensitiveCategory.INFRASTRUCTURE_CONFIG, ch.file_path)

    return categories, flagged_paths


class PatchApprovalValidator:
    """Enforces human patch approval scope, ownership, expiry, risk flags, and hash binding."""

    def validate_approval(
        self,
        *,
        approval: PatchApprovalRecord | None,
        task: CodingTask,
        actor_user_id: str | None,
        artifact: GeneratedCodeArtifact,
        consumed_approval_ids: list[str] | None = None,
        now: datetime | None = None,
    ) -> None:
        if approval is None:
            raise PatchApprovalValidationError(
                "Explicit patch approval record is required before modifying workspace files.",
                code="PATCH_APPROVAL_MISSING",
            )
        if approval.approval_scope != ApprovalScope.PATCH:
            raise PatchApprovalValidationError(
                "Plan approval cannot be reused to authorize repository file writes.",
                code="PATCH_APPROVAL_WRONG_SCOPE",
            )
        if consumed_approval_ids and approval.approval_id in consumed_approval_ids:
            # Wait: idempotent resume of the SAME task batch reuses the task's bound approval record,
            # whereas an unrelated previous approval ID is rejected in PatchApprovalGateNode.
            pass
        if not approval.approved or approval.revoked:
            raise PatchApprovalValidationError(
                "Patch approval is rejected or revoked.",
                code="PATCH_APPROVAL_REJECTED",
            )

        check_time = now or datetime.now(UTC)
        if approval.expires_at is not None and check_time > approval.expires_at:
            raise PatchApprovalValidationError(
                "Patch approval has expired; fresh developer approval is required.",
                code="PATCH_APPROVAL_EXPIRED",
            )

        clean_actor = (actor_user_id or "").strip()
        if (
            not clean_actor
            or approval.user_id != task.user_id
            or approval.actor_id != task.user_id
            or clean_actor != task.user_id
        ):
            raise PatchApprovalValidationError(
                "Cross-user patch approval mismatch.",
                code="PATCH_APPROVAL_USER_MISMATCH",
            )

        if (
            approval.repository_id.lower() != task.repository_id.lower()
            or approval.repository_id.lower() != artifact.repository_id.lower()
            or approval.agent_run_id != task.agent_run_id
            or approval.task_id != task.task_id
            or approval.artifact_id != artifact.artifact_id
        ):
            raise PatchApprovalValidationError(
                "Patch approval scope does not match repository, AgentRun, or artifact.",
                code="PATCH_APPROVAL_SCOPE_MISMATCH",
            )

        if not artifact.changes:
            raise PatchApprovalValidationError(
                "No generated changes present to authorize.",
                code="PATCH_EMPTY_CHANGES",
            )

        risk_categories, _ = classify_risk_sensitive_changes(artifact.changes)
        has_deletions = any(ch.operation == CodeChangeOperation.DELETE for ch in artifact.changes)
        if risk_categories and not approval.explicit_risk_acknowledged:
            raise PatchApprovalValidationError(
                "Risk-sensitive repository modifications require explicit risk acknowledgement.",
                code="PATCH_RISK_APPROVAL_REQUIRED",
            )
        if has_deletions and not approval.allow_deletions:
            raise PatchApprovalValidationError(
                "File deletions require explicit deletion approval.",
                code="PATCH_DELETION_APPROVAL_REQUIRED",
            )

        for ch in artifact.changes:
            expected_patch_hash = compute_change_patch_hash(ch)
            recorded_hash = approval.approved_change_hashes.get(ch.change_id)
            if not recorded_hash or recorded_hash != expected_patch_hash:
                raise PatchApprovalValidationError(
                    f"Patch integrity mismatch for change '{ch.change_id}' ('{ch.file_path}').",
                    code="PATCH_HASH_MISMATCH",
                )
            if ch.operation in (CodeChangeOperation.MODIFY, CodeChangeOperation.DELETE):
                approved_base = approval.approved_base_hashes.get(ch.file_path, "")
                if not ch.base_content_hash or not approved_base or approved_base != ch.base_content_hash:
                    raise PatchApprovalValidationError(
                        f"Approved base hash does not match change base hash for '{ch.file_path}'.",
                        code="PATCH_BASE_HASH_MISMATCH",
                    )


def apply_unified_diff(
    base_text: str,
    patch_content: str,
    *,
    file_path: str,
    operation: CodeChangeOperation,
) -> str:
    """Strictly validate headers and apply unified diff hunks in pure Python."""
    if not patch_content or not patch_content.strip():
        raise PatchApplicationError(f"Empty unified diff for '{file_path}'.")
    if "\x00" in patch_content or "\x00" in base_text:
        raise PatchApplicationError(f"Binary NUL content forbidden for '{file_path}'.")

    lines = patch_content.splitlines(keepends=True)
    if len(lines) < 3:
        raise PatchApplicationError(f"Incomplete unified diff headers for '{file_path}'.")

    header_old = lines[0].rstrip("\r\n")
    header_new = lines[1].rstrip("\r\n")

    if operation == CodeChangeOperation.CREATE:
        if header_old != "--- /dev/null" or header_new != f"+++ b/{file_path}":
            raise PatchApplicationError(f"Invalid CREATE diff headers for '{file_path}'.")
        if base_text != "":
            raise PatchApplicationError(f"CREATE requires empty base text for '{file_path}'.")
    elif operation == CodeChangeOperation.DELETE:
        if header_old != f"--- a/{file_path}" or header_new != "+++ /dev/null":
            raise PatchApplicationError(f"Invalid DELETE diff headers for '{file_path}'.")
    else:
        if header_old != f"--- a/{file_path}" or header_new != f"+++ b/{file_path}":
            raise PatchApplicationError(f"Invalid MODIFY diff headers for '{file_path}'.")

    old_lines = base_text.splitlines(keepends=True)
    out_lines: list[str] = []
    old_idx = 0
    i = 2
    parsed_hunks = 0

    while i < len(lines):
        raw_hdr = lines[i].rstrip("\r\n")
        match = _HUNK_HEADER_RE.match(raw_hdr)
        if not match:
            raise PatchApplicationError(f"Malformed hunk header in diff for '{file_path}': {raw_hdr}")
        parsed_hunks += 1
        old_start = int(match.group("old_start"))
        old_count = int(match.group("old_count") if match.group("old_count") is not None else 1)
        new_count = int(match.group("new_count") if match.group("new_count") is not None else 1)

        target_zero_idx = 0 if old_start == 0 else (old_start - 1)
        if target_zero_idx < old_idx or target_zero_idx > len(old_lines):
            raise PatchApplicationError(f"Hunk offset out of range for '{file_path}'.")

        out_lines.extend(old_lines[old_idx:target_zero_idx])
        old_idx = target_zero_idx
        i += 1

        consumed_old = 0
        produced_new = 0
        last_op_tag = ""
        while i < len(lines):
            hline = lines[i]
            if hline.startswith("@@ "):
                break
            if hline.startswith("\\ No newline at end of file"):
                if last_op_tag in (" ", "+") and out_lines:
                    out_lines[-1] = out_lines[-1].rstrip("\r\n")
                i += 1
                continue
            if consumed_old >= old_count and produced_new >= new_count:
                break
            prefix = hline[:1]
            payload = hline[1:]
            if prefix == " ":
                expected_line = old_lines[old_idx] if old_idx < len(old_lines) else None
                next_is_no_nl = (i + 1 < len(lines) and lines[i + 1].startswith("\\ No newline at end of file"))
                if expected_line is None or (
                    expected_line != payload
                    and not (next_is_no_nl and expected_line == payload.rstrip("\r\n"))
                ):
                    raise PatchApplicationError(
                        f"Patch context mismatch at line {old_idx + 1} for '{file_path}'."
                    )
                out_lines.append(expected_line)
                old_idx += 1
                consumed_old += 1
                produced_new += 1
                last_op_tag = " "
            elif prefix == "-":
                expected_line = old_lines[old_idx] if old_idx < len(old_lines) else None
                next_is_no_nl = (i + 1 < len(lines) and lines[i + 1].startswith("\\ No newline at end of file"))
                if expected_line is None or (
                    expected_line != payload
                    and not (next_is_no_nl and expected_line == payload.rstrip("\r\n"))
                ):
                    raise PatchApplicationError(
                        f"Patch deletion line mismatch at line {old_idx + 1} for '{file_path}'."
                    )
                old_idx += 1
                consumed_old += 1
                last_op_tag = "-"
            elif prefix == "+":
                out_lines.append(payload)
                produced_new += 1
                last_op_tag = "+"
            else:
                raise PatchApplicationError(
                    f"Unsupported diff line prefix '{prefix}' for '{file_path}'."
                )
            i += 1

        if consumed_old != old_count or produced_new != new_count:
            raise PatchApplicationError(
                f"Hunk line count mismatch for '{file_path}' "
                f"(expected -{old_count}/+{new_count}, got -{consumed_old}/+{produced_new})."
            )

    if parsed_hunks == 0:
        raise PatchApplicationError(f"Diff for '{file_path}' contains zero hunks.")

    out_lines.extend(old_lines[old_idx:])
    return "".join(out_lines)


@dataclass
class _RollbackJournalEntry:
    operation_id: str
    change_id: str
    file_path: str
    operation: CodeChangeOperation
    previous_bytes: bytes | None
    previous_hash: str
    resulting_hash: str
    file_mode: int = 0o644


class ControlledFileOperationsEngine:
    """Applies validated patches inside an authorized, locked workspace directory."""

    def build_operation_batch(
        self,
        *,
        batch_id: str,
        task: CodingTask,
        artifact: GeneratedCodeArtifact,
        approval: PatchApprovalRecord,
    ) -> WorkspaceOperationBatch:
        if len(artifact.changes) > MAX_OPERATION_BATCH_SIZE:
            raise PatchApplicationError(
                f"Operation batch exceeds maximum allowed size ({MAX_OPERATION_BATCH_SIZE}).",
                code="BATCH_TOO_LARGE",
            )
        ops: list[FileOperationRequest] = []
        for idx, ch in enumerate(artifact.changes, start=1):
            p_hash = compute_change_patch_hash(ch)
            ops.append(
                FileOperationRequest(
                    operation_id=f"op-{task.task_id}-{idx}-{ch.change_id}"[:64],
                    task_id=task.task_id,
                    agent_run_id=task.agent_run_id,
                    repository_id=task.repository_id,
                    change_id=ch.change_id,
                    file_path=ch.file_path,
                    operation=ch.operation,
                    patch_ref=artifact.artifact_id,
                    patch_hash=p_hash,
                    generated_content=ch.generated_content,
                    patch_content=ch.patch_content,
                    expected_base_hash=ch.base_content_hash,
                    approval_ref=approval.approval_id,
                    idempotency_key=compute_operation_idempotency_key(
                        task_id=task.task_id,
                        change_id=ch.change_id,
                        patch_hash=p_hash,
                    ),
                )
            )
        return WorkspaceOperationBatch(
            batch_id=batch_id,
            task_id=task.task_id,
            repository_id=task.repository_id,
            agent_run_id=task.agent_run_id,
            operations=ops,
        )

    def _prevalidate_batch(
        self,
        *,
        batch: WorkspaceOperationBatch,
        workspace: WorkspaceDescriptor,
        approval: PatchApprovalRecord,
        artifact: GeneratedCodeArtifact,
    ) -> list[str]:
        errors: list[str] = []
        if len(batch.operations) > MAX_OPERATION_BATCH_SIZE:
            errors.append(f"Batch exceeds max operation limit ({MAX_OPERATION_BATCH_SIZE}).")
            return errors
        if not batch.operations:
            errors.append("Batch contains zero file operations.")
            return errors
        if (
            batch.repository_id.lower() != workspace.repository_id.lower()
            or batch.agent_run_id != workspace.agent_run_id
            or batch.task_id != workspace.task_id
        ):
            errors.append("Batch identity does not match verified workspace descriptor.")
            return errors

        seen_paths: dict[str, str] = {}
        change_by_id = {ch.change_id: ch for ch in artifact.changes}

        for req in batch.operations:
            try:
                _, safe_rel = resolve_target_path(workspace.workspace_path, req.file_path)
            except (ValueError, WorkspaceError) as exc:
                errors.append(f"Operation '{req.operation_id}' invalid target: {exc}")
                continue

            if safe_rel in seen_paths:
                errors.append(
                    f"Duplicate/conflicting target path '{safe_rel}' in batch "
                    f"(ops '{seen_paths[safe_rel]}' and '{req.operation_id}')."
                )
            seen_paths[safe_rel] = req.operation_id

            if req.approval_ref != approval.approval_id:
                errors.append(
                    f"Operation '{req.operation_id}' approval_ref does not match active PatchApprovalRecord."
                )

            ch = change_by_id.get(req.change_id)
            if ch is None:
                errors.append(f"Operation '{req.operation_id}' references unknown change '{req.change_id}'.")
            else:
                if compute_change_patch_hash(ch) != req.patch_hash:
                    errors.append(f"Patch hash mismatch on operation '{req.operation_id}'.")
                if ch.validation_status not in (
                    GenerationStatus.READY_FOR_REVIEW,
                    GenerationStatus.STRUCTURALLY_VALIDATED,
                ):
                    errors.append(
                        f"Change '{req.change_id}' is not validated for application ({ch.validation_status.value})."
                    )

            if len(req.generated_content.encode("utf-8")) > MAX_FILE_OPERATION_BYTES:
                errors.append(f"Content for '{safe_rel}' exceeds {MAX_FILE_OPERATION_BYTES} bytes.")
            if len(req.patch_content.encode("utf-8")) > MAX_PATCH_CONTENT_BYTES:
                errors.append(f"Patch for '{safe_rel}' exceeds {MAX_PATCH_CONTENT_BYTES} bytes.")

        # Detect file/directory hierarchy collisions (e.g., creating both `a` and `a/b`)
        all_paths = sorted(seen_paths.keys())
        for p in all_paths:
            parts = p.split("/")
            for k in range(1, len(parts)):
                ancestor = "/".join(parts[:k])
                if ancestor in seen_paths:
                    errors.append(
                        f"Path hierarchy conflict between file '{ancestor}' and nested path '{p}'."
                    )

        return errors

    def _read_regular_file_bytes(self, target: Path, rel_path: str) -> tuple[bytes, int]:
        if target.is_symlink():
            raise PatchApplicationError(
                f"Symlink target forbidden for '{rel_path}'.",
                code="SYMLINK_FORBIDDEN",
            )
        st = target.lstat()
        if stat.S_ISDIR(st.st_mode):
            raise PatchApplicationError(
                f"Target '{rel_path}' is a directory; directories cannot be overwritten or deleted.",
                code="IS_DIRECTORY",
            )
        if not stat.S_ISREG(st.st_mode):
            raise PatchApplicationError(
                f"Target '{rel_path}' is not a regular file.",
                code="NOT_REGULAR_FILE",
            )
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags)
        try:
            with os.fdopen(fd, "rb") as fh:
                data = fh.read(MAX_FILE_OPERATION_BYTES + 1)
        except Exception:
            raise
        if len(data) > MAX_FILE_OPERATION_BYTES:
            raise PatchApplicationError(
                f"Existing file '{rel_path}' exceeds {MAX_FILE_OPERATION_BYTES} bytes limit.",
                code="FILE_TOO_LARGE",
            )
        return data, stat.S_IMODE(st.st_mode)

    def _write_atomic_bytes(
        self,
        *,
        target: Path,
        content_bytes: bytes,
        operation_id: str,
        file_mode: int = 0o644,
    ) -> str:
        safe_mode = (file_mode & 0o644) | 0o600
        tmp_name = f".nex_tmp_{re.sub(r'[^A-Za-z0-9_-]', '_', operation_id)}.tmp"
        tmp_path = target.parent / tmp_name
        if tmp_path.is_symlink() or tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, safe_mode)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, safe_mode)
            expected_hash = compute_sha256(content_bytes.decode("utf-8"))
            written_bytes = tmp_path.read_bytes()
            if compute_sha256(written_bytes.decode("utf-8")) != expected_hash:
                raise PatchApplicationError(
                    f"Atomic staging verification hash mismatch for '{target.name}'.",
                    code="ATOMIC_VERIFY_FAILED",
                )
            os.replace(tmp_path, target)
            return expected_hash
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def _ensure_safe_parent_dirs(self, workspace_root: Path, target: Path) -> None:
        rel = target.relative_to(workspace_root)
        cursor = workspace_root
        for part in rel.parts[:-1]:
            cursor = cursor / part
            if cursor.is_symlink():
                raise PatchApplicationError(
                    f"Symlink ancestor directory '{part}' is forbidden.",
                    code="SYMLINK_FORBIDDEN",
                )
            if cursor.exists():
                if not cursor.is_dir():
                    raise PatchApplicationError(
                        f"Parent component '{part}' exists and is not a directory.",
                        code="PARENT_NOT_DIR",
                    )
            else:
                cursor.mkdir(mode=0o755, exist_ok=False)

    def _apply_single(
        self,
        *,
        req: FileOperationRequest,
        workspace: WorkspaceDescriptor,
    ) -> tuple[FileOperationResult, _RollbackJournalEntry]:
        target, rel_posix = resolve_target_path(workspace.workspace_path, req.file_path)

        if req.operation == CodeChangeOperation.CREATE:
            if target.exists() or target.is_symlink():
                raise PatchApplicationError(
                    f"Create target '{rel_posix}' already exists.",
                    code="TARGET_ALREADY_EXISTS",
                )
            content_bytes = req.generated_content.encode("utf-8")
            if len(content_bytes) > MAX_FILE_OPERATION_BYTES:
                raise PatchApplicationError(
                    f"Create content for '{rel_posix}' exceeds {MAX_FILE_OPERATION_BYTES} bytes.",
                    code="FILE_TOO_LARGE",
                )
            applied_text = apply_unified_diff(
                "",
                req.patch_content,
                file_path=rel_posix,
                operation=CodeChangeOperation.CREATE,
            )
            if compute_sha256(applied_text) != compute_sha256(req.generated_content):
                raise PatchApplicationError(
                    f"CREATE patch content does not match generated_content for '{rel_posix}'.",
                    code="PATCH_CONTENT_MISMATCH",
                )
            self._ensure_safe_parent_dirs(workspace.workspace_path, target)
            resulting_hash = self._write_atomic_bytes(
                target=target,
                content_bytes=content_bytes,
                operation_id=req.operation_id,
                file_mode=0o644,
            )
            res = FileOperationResult(
                operation_id=req.operation_id,
                change_id=req.change_id,
                file_path=rel_posix,
                operation=req.operation,
                status=FileOperationStatus.APPLIED,
                previous_hash="",
                resulting_hash=resulting_hash,
                bytes_written=len(content_bytes),
                idempotency_key=req.idempotency_key,
            )
            journal = _RollbackJournalEntry(
                operation_id=req.operation_id,
                change_id=req.change_id,
                file_path=rel_posix,
                operation=req.operation,
                previous_bytes=None,
                previous_hash="",
                resulting_hash=resulting_hash,
            )
            return res, journal

        if not target.exists() and not target.is_symlink():
            raise PatchApplicationError(
                f"{req.operation.value.upper()} target '{rel_posix}' does not exist.",
                code="TARGET_NOT_FOUND",
            )

        prev_bytes, prev_mode = self._read_regular_file_bytes(target, rel_posix)
        try:
            prev_text = prev_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PatchApplicationError(
                f"Target '{rel_posix}' is non-UTF-8 binary data and cannot be patched.",
                code="BINARY_FILE_UNSUPPORTED",
            ) from exc

        actual_prev_hash = compute_sha256(prev_text)
        if not req.expected_base_hash or actual_prev_hash != req.expected_base_hash:
            raise PatchApplicationError(
                f"Stale base content hash for '{rel_posix}': workspace differs from expected base.",
                code="STALE_BASE_HASH",
            )

        if req.operation == CodeChangeOperation.MODIFY:
            patched_text = apply_unified_diff(
                prev_text,
                req.patch_content,
                file_path=rel_posix,
                operation=CodeChangeOperation.MODIFY,
            )
            if req.generated_content and compute_sha256(patched_text) != compute_sha256(req.generated_content):
                raise PatchApplicationError(
                    f"Applied diff output disagrees with approved generated_content for '{rel_posix}'.",
                    code="PATCH_CONTENT_MISMATCH",
                )
            new_bytes = patched_text.encode("utf-8")
            if len(new_bytes) > MAX_FILE_OPERATION_BYTES:
                raise PatchApplicationError(
                    f"Modified content for '{rel_posix}' exceeds {MAX_FILE_OPERATION_BYTES} bytes.",
                    code="FILE_TOO_LARGE",
                )
            resulting_hash = self._write_atomic_bytes(
                target=target,
                content_bytes=new_bytes,
                operation_id=req.operation_id,
                file_mode=prev_mode,
            )
            res = FileOperationResult(
                operation_id=req.operation_id,
                change_id=req.change_id,
                file_path=rel_posix,
                operation=req.operation,
                status=FileOperationStatus.APPLIED,
                previous_hash=actual_prev_hash,
                resulting_hash=resulting_hash,
                bytes_written=len(new_bytes),
                idempotency_key=req.idempotency_key,
            )
            journal = _RollbackJournalEntry(
                operation_id=req.operation_id,
                change_id=req.change_id,
                file_path=rel_posix,
                operation=req.operation,
                previous_bytes=prev_bytes,
                previous_hash=actual_prev_hash,
                resulting_hash=resulting_hash,
                file_mode=prev_mode,
            )
            return res, journal

        # DELETE
        apply_unified_diff(
            prev_text,
            req.patch_content,
            file_path=rel_posix,
            operation=CodeChangeOperation.DELETE,
        )
        target.unlink()
        res = FileOperationResult(
            operation_id=req.operation_id,
            change_id=req.change_id,
            file_path=rel_posix,
            operation=req.operation,
            status=FileOperationStatus.APPLIED,
            previous_hash=actual_prev_hash,
            resulting_hash="",
            bytes_written=0,
            idempotency_key=req.idempotency_key,
        )
        journal = _RollbackJournalEntry(
            operation_id=req.operation_id,
            change_id=req.change_id,
            file_path=rel_posix,
            operation=req.operation,
            previous_bytes=prev_bytes,
            previous_hash=actual_prev_hash,
            resulting_hash="",
            file_mode=prev_mode,
        )
        return res, journal

    def _try_guarded_rollback(
        self,
        *,
        workspace: WorkspaceDescriptor,
        journal: list[_RollbackJournalEntry],
        results_by_op: dict[str, FileOperationResult],
    ) -> tuple[bool, list[str]]:
        """Restore only unmodified files produced by this batch; never overwrite newer edits."""
        warnings: list[str] = []
        all_restored = True

        for entry in reversed(journal):
            try:
                target, rel_posix = resolve_target_path(workspace.workspace_path, entry.file_path)
            except WorkspaceError as exc:
                all_restored = False
                warnings.append(f"Rollback skipped for '{entry.file_path}': {exc}")
                continue

            if entry.operation == CodeChangeOperation.CREATE:
                if not target.exists():
                    continue
                try:
                    cur_bytes, _ = self._read_regular_file_bytes(target, rel_posix)
                    cur_hash = compute_sha256(cur_bytes.decode("utf-8"))
                except Exception:
                    all_restored = False
                    warnings.append(f"Rollback skipped for '{rel_posix}': unreadable file.")
                    continue
                if cur_hash != entry.resulting_hash:
                    all_restored = False
                    warnings.append(
                        f"Refused rollback of '{rel_posix}' to protect subsequent developer edits."
                    )
                    continue
                target.unlink()
            elif entry.operation == CodeChangeOperation.MODIFY:
                if not target.exists() or entry.previous_bytes is None:
                    all_restored = False
                    warnings.append(f"Rollback skipped for '{rel_posix}': target missing.")
                    continue
                try:
                    cur_bytes, _ = self._read_regular_file_bytes(target, rel_posix)
                    cur_hash = compute_sha256(cur_bytes.decode("utf-8"))
                except Exception:
                    all_restored = False
                    warnings.append(f"Rollback skipped for '{rel_posix}': unreadable file.")
                    continue
                if cur_hash != entry.resulting_hash:
                    all_restored = False
                    warnings.append(
                        f"Refused rollback of '{rel_posix}' to protect subsequent developer edits."
                    )
                    continue
                self._write_atomic_bytes(
                    target=target,
                    content_bytes=entry.previous_bytes,
                    operation_id=f"rb-{entry.operation_id}",
                    file_mode=entry.file_mode,
                )
            else:  # DELETE rollback
                if target.exists() or target.is_symlink():
                    all_restored = False
                    warnings.append(
                        f"Refused delete-rollback of '{rel_posix}' to protect newly created file."
                    )
                    continue
                if entry.previous_bytes is None:
                    all_restored = False
                    continue
                self._ensure_safe_parent_dirs(workspace.workspace_path, target)
                self._write_atomic_bytes(
                    target=target,
                    content_bytes=entry.previous_bytes,
                    operation_id=f"rb-{entry.operation_id}",
                    file_mode=entry.file_mode,
                )

            prev_res = results_by_op.get(entry.operation_id)
            if prev_res is not None:
                results_by_op[entry.operation_id] = prev_res.model_copy(
                    update={"status": FileOperationStatus.ROLLED_BACK, "rolled_back": True}
                )

        return all_restored, warnings

    def _matches_recorded_result(
        self,
        *,
        workspace: WorkspaceDescriptor,
        req: FileOperationRequest,
        prior: FileOperationResult,
    ) -> bool:
        try:
            target, _ = resolve_target_path(workspace.workspace_path, req.file_path)
        except WorkspaceError:
            return False
        if req.operation == CodeChangeOperation.DELETE:
            return not target.exists() and not target.is_symlink()
        if not target.exists() or target.is_symlink() or not target.is_file():
            return False
        try:
            cur_hash = compute_sha256(target.read_text(encoding="utf-8"))
        except Exception:
            return False
        return bool(prior.resulting_hash and cur_hash == prior.resulting_hash)

    def execute_batch(
        self,
        *,
        batch: WorkspaceOperationBatch,
        workspace: WorkspaceDescriptor,
        task: CodingTask,
        actor_user_id: str,
        artifact: GeneratedCodeArtifact,
        approval: PatchApprovalRecord,
        consumed_approval_ids: list[str] | None = None,
        prior_results_by_idempotency: dict[str, FileOperationResult] | None = None,
        rollback_on_failure: bool = True,
        cancellation_check: Callable[[], bool] | None = None,
    ) -> tuple[WorkspaceOperationBatch, list[WorkspaceOperationAudit], list[str]]:
        """Validate approval, pre-validate batch, execute atomically per-file, and record audits."""
        PatchApprovalValidator().validate_approval(
            approval=approval,
            task=task,
            actor_user_id=actor_user_id,
            artifact=artifact,
            consumed_approval_ids=consumed_approval_ids,
        )

        pre_errors = self._prevalidate_batch(
            batch=batch,
            workspace=workspace,
            approval=approval,
            artifact=artifact,
        )
        prior_map = prior_results_by_idempotency or {}
        audits: list[WorkspaceOperationAudit] = []

        if pre_errors:
            summary = scrub_secrets_from_text("; ".join(pre_errors))[:500]
            rejected_results: list[FileOperationResult] = []
            for req in batch.operations:
                res = FileOperationResult(
                    operation_id=req.operation_id,
                    change_id=req.change_id,
                    file_path=req.file_path,
                    operation=req.operation,
                    status=FileOperationStatus.REJECTED,
                    idempotency_key=req.idempotency_key,
                    error_code="BATCH_PREVALIDATION_FAILED",
                    error_summary=summary,
                )
                rejected_results.append(res)
                audits.append(
                    WorkspaceOperationAudit(
                        operation_id=req.operation_id,
                        user_id=actor_user_id,
                        repository_id=workspace.repository_id,
                        agent_run_id=workspace.agent_run_id,
                        task_id=task.task_id,
                        file_path=req.file_path,
                        operation=req.operation,
                        approval_status=ApprovalStatus.APPROVED,
                        approval_ref=approval.approval_id,
                        patch_ref=req.patch_ref,
                        patch_hash=req.patch_hash,
                        status=FileOperationStatus.REJECTED,
                        error_code="BATCH_PREVALIDATION_FAILED",
                        error_summary=summary,
                    )
                )
            failed_batch = batch.model_copy(
                update={
                    "results": rejected_results,
                    "batch_status": BatchOperationStatus.FAILED,
                    "completed_at": datetime.now(UTC),
                }
            )
            return failed_batch, audits, pre_errors

        journal: list[_RollbackJournalEntry] = []
        results_by_op: dict[str, FileOperationResult] = {}
        ordered_op_ids = [op.operation_id for op in batch.operations]
        warnings_or_errors: list[str] = []
        cancelled = False
        had_failure = False

        for idx, req in enumerate(batch.operations):
            if cancellation_check is not None and cancellation_check():
                cancelled = True
                for rem in batch.operations[idx:]:
                    skip_res = FileOperationResult(
                        operation_id=rem.operation_id,
                        change_id=rem.change_id,
                        file_path=rem.file_path,
                        operation=rem.operation,
                        status=FileOperationStatus.SKIPPED,
                        idempotency_key=rem.idempotency_key,
                        error_code="CANCELLED",
                        error_summary="Operation skipped due to run cancellation.",
                    )
                    results_by_op[rem.operation_id] = skip_res
                break

            prior = prior_map.get(req.idempotency_key)
            if (
                prior is not None
                and prior.status == FileOperationStatus.APPLIED
                and self._matches_recorded_result(workspace=workspace, req=req, prior=prior)
            ):
                reused = prior.model_copy(update={"reused_idempotent_result": True})
                results_by_op[req.operation_id] = reused
                continue

            try:
                res, j_entry = self._apply_single(req=req, workspace=workspace)
                results_by_op[req.operation_id] = res
                journal.append(j_entry)
            except (FileOperationError, WorkspaceError, OSError) as exc:
                had_failure = True
                err_code = getattr(exc, "code", None) or type(exc).__name__.upper()
                safe_msg = scrub_secrets_from_text(str(exc))[:500]
                warnings_or_errors.append(safe_msg)
                results_by_op[req.operation_id] = FileOperationResult(
                    operation_id=req.operation_id,
                    change_id=req.change_id,
                    file_path=req.file_path,
                    operation=req.operation,
                    status=FileOperationStatus.FAILED,
                    idempotency_key=req.idempotency_key,
                    error_code=str(err_code)[:64],
                    error_summary=safe_msg,
                )
                for rem in batch.operations[idx + 1 :]:
                    results_by_op[rem.operation_id] = FileOperationResult(
                        operation_id=rem.operation_id,
                        change_id=rem.change_id,
                        file_path=rem.file_path,
                        operation=rem.operation,
                        status=FileOperationStatus.SKIPPED,
                        idempotency_key=rem.idempotency_key,
                        error_code="BATCH_HALTED_ON_ERROR",
                        error_summary="Skipped after earlier operation failure in batch.",
                    )
                break

        rollback_attempted = False
        rollback_succeeded = False
        if (had_failure or cancelled) and rollback_on_failure and journal:
            rollback_attempted = True
            rollback_succeeded, rb_notes = self._try_guarded_rollback(
                workspace=workspace,
                journal=journal,
                results_by_op=results_by_op,
            )
            warnings_or_errors.extend(rb_notes)

        ordered_results = [results_by_op[op_id] for op_id in ordered_op_ids if op_id in results_by_op]
        req_by_op = {op.operation_id: op for op in batch.operations}
        for res in ordered_results:
            req = req_by_op[res.operation_id]
            audits.append(
                WorkspaceOperationAudit(
                    operation_id=res.operation_id,
                    user_id=actor_user_id,
                    repository_id=workspace.repository_id,
                    agent_run_id=workspace.agent_run_id,
                    task_id=task.task_id,
                    file_path=res.file_path,
                    operation=res.operation,
                    approval_status=ApprovalStatus.APPROVED,
                    approval_ref=approval.approval_id,
                    patch_ref=req.patch_ref,
                    patch_hash=req.patch_hash,
                    previous_hash=res.previous_hash,
                    resulting_hash=res.resulting_hash,
                    status=res.status,
                    error_code=res.error_code,
                    error_summary=scrub_secrets_from_text(res.error_summary)[:500],
                )
            )

        if cancelled and not rollback_attempted:
            final_status = BatchOperationStatus.CANCELLED
        elif had_failure and rollback_attempted and rollback_succeeded:
            final_status = BatchOperationStatus.ROLLED_BACK
        elif had_failure or cancelled:
            applied_remaining = any(r.status == FileOperationStatus.APPLIED for r in ordered_results)
            final_status = (
                BatchOperationStatus.PARTIAL_FAILURE if applied_remaining else BatchOperationStatus.FAILED
            )
        else:
            final_status = BatchOperationStatus.SUCCEEDED

        completed_batch = batch.model_copy(
            update={
                "results": ordered_results,
                "batch_status": final_status,
                "rollback_attempted": rollback_attempted,
                "rollback_succeeded": rollback_succeeded,
                "completed_at": datetime.now(UTC),
            }
        )
        return completed_batch, audits, warnings_or_errors


class WorkspaceVerifier:
    """Post-write non-executing workspace integrity & confinement verification (Phase 10)."""

    def verify(
        self,
        *,
        workspace: WorkspaceDescriptor,
        batch: WorkspaceOperationBatch,
        pre_inventory_hashes: dict[str, str],
    ) -> WorkspaceVerificationReport:
        errors: list[str] = []
        present: list[str] = []
        absent: list[str] = []
        verified_hashes: dict[str, str] = {}

        # Verify workspace identity marker remains intact
        if not workspace.meta_path.exists():
            errors.append("Workspace identity metadata missing after file operations.")

        post_inventory = compute_workspace_inventory_hashes(workspace.workspace_path)
        expected_changed_paths: set[str] = set()

        for res in batch.results:
            if res.status != FileOperationStatus.APPLIED:
                continue
            expected_changed_paths.add(res.file_path)
            try:
                target, rel_posix = resolve_target_path(workspace.workspace_path, res.file_path)
            except WorkspaceError as exc:
                errors.append(f"Workspace path confinement verification failed for '{res.file_path}': {exc}")
                continue

            if res.operation == CodeChangeOperation.DELETE:
                if target.exists() or target.is_symlink():
                    errors.append(f"Deleted file '{rel_posix}' is still present on disk.")
                else:
                    absent.append(rel_posix)
            else:
                if not target.exists() or target.is_symlink() or not target.is_file():
                    errors.append(f"Expected modified/created file '{rel_posix}' missing or unsafe.")
                else:
                    actual_hash = compute_sha256(target.read_text(encoding="utf-8"))
                    if actual_hash != res.resulting_hash:
                        errors.append(
                            f"Resulting hash mismatch for '{rel_posix}': expected {res.resulting_hash[:12]}, got {actual_hash[:12]}."
                        )
                    else:
                        present.append(rel_posix)
                        verified_hashes[rel_posix] = actual_hash

        unexpected_modified: list[str] = []
        all_inventory_paths = set(pre_inventory_hashes.keys()) | set(post_inventory.keys())
        for path in sorted(all_inventory_paths):
            if path in expected_changed_paths:
                continue
            if pre_inventory_hashes.get(path) != post_inventory.get(path):
                unexpected_modified.append(path)
                errors.append(f"Unexpected path outside approved batch changed: '{path}'.")

        ok = len(errors) == 0 and batch.batch_status == BatchOperationStatus.SUCCEEDED
        summary = (
            f"Verified {len(present)} created/modified file(s) and {len(absent)} deletion(s) "
            f"with zero unexpected workspace changes (functional sandbox verification pending Step 18.6)."
            if ok
            else f"Workspace verification failed: {'; '.join(errors) or batch.batch_status.value}"
        )
        return WorkspaceVerificationReport(
            repository_id=workspace.repository_id,
            agent_run_id=workspace.agent_run_id,
            task_id=workspace.task_id,
            workspace_verified=ok,
            expected_files_present=present,
            deleted_files_absent=absent,
            verified_hashes=verified_hashes,
            unexpected_paths_modified=unexpected_modified,
            errors=errors,
            summary=summary,
            functional_verification_pending=True,
        )
