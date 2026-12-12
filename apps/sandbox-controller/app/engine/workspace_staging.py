"""NEX Sandbox Controller — Clean-Room Workspace Staging (Step 17).

Safely resolves repository sources strictly within `SANDBOX_WORKSPACE_ROOT`
(`<root>/<repository_uuid>`), blocks symlinks and path traversal, strips
credentials/keys/VCS history (`.git`, `.env*`, `*.pem`, `*.key`, etc.),
enforces strict file count and byte quotas, and materializes an isolated
per-execution directory inside `SANDBOX_STAGING_DIR/<execution_id>` backed by
the shared Docker staging volume (`VolumeOptions.Subpath`).
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.engine.contracts import WorkspaceMode
from app.engine.policy import SANDBOX_GID, SANDBOX_UID, SandboxPolicyError

REPORT_STAGING_DIR_NAME = ".reports"

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".bzr",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "secrets",
        ".ssh",
        ".aws",
        ".gnupg",
        ".nex",
    }
)

EXCLUDED_FILE_EXACT: frozenset[str] = frozenset(
    {
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".git-credentials",
        ".dockercfg",
        ".dockerconfigjson",
        "credentials.json",
    }
)

EXCLUDED_FILE_SUFFIXES: tuple[str, ...] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".kdbx",
    ".crt",
    ".der",
)


def is_excluded_filename(filename: str) -> bool:
    """Return True if filename matches secret, key, or credential exclusion rules."""
    lower = filename.lower()
    if lower in EXCLUDED_FILE_EXACT:
        return True
    if lower == ".env" or lower.startswith(".env."):
        return True
    if lower.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")):
        return True
    if lower.startswith("firebase") and "adminsdk" in lower and lower.endswith(".json"):
        return True
    if lower.startswith("service-account") and lower.endswith(".json"):
        return True
    if any(lower.endswith(suffix) for suffix in EXCLUDED_FILE_SUFFIXES):
        return True
    return False


@dataclass(frozen=True)
class StagedWorkspace:
    execution_id: str
    staging_path: Path
    mount_spec: dict[str, Any]
    staged_files: int
    staged_bytes: int
    skipped_files: int


def _validate_safe_execution_id(execution_id: str) -> str:
    if not re.fullmatch(r"^[a-z0-9][a-z0-9_-]{7,63}$", execution_id):
        raise SandboxPolicyError("SANDBOX_INVALID_EXECUTION_ID", "Invalid sandbox execution ID.")
    return execution_id


def resolve_source_repository_path(
    *,
    workspace_root: Path,
    repository_id: str,
    target_path: str,
) -> Path:
    """Confine workspace resolution strictly inside `<workspace_root>/<repository_uuid>`."""
    repo_uuid = repository_id.strip().lower()
    if not _UUID_RE.fullmatch(repo_uuid):
        raise SandboxPolicyError(
            "SANDBOX_INVALID_REPOSITORY_ID",
            "Repository identifier must be a valid canonical UUID.",
        )

    root_resolved = workspace_root.resolve()
    repo_candidate = root_resolved / repo_uuid
    if not repo_candidate.exists():
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_NOT_FOUND",
            f"Authorized workspace for repository '{repo_uuid}' does not exist.",
        )
    if repo_candidate.is_symlink():
        raise SandboxPolicyError(
            "SANDBOX_SYMLINK_VIOLATION",
            "Repository workspace root must not be a symlink.",
        )

    repo_resolved = repo_candidate.resolve()
    if not repo_resolved.is_relative_to(root_resolved) or repo_resolved == root_resolved:
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_ESCAPE",
            "Repository path escapes workspace confinement root.",
        )

    if not target_path:
        return repo_resolved

    # Verify every intermediate segment is free of symlinks before descent.
    cursor = repo_resolved
    for seg in [p for p in target_path.split("/") if p]:
        if seg in (".", "..") or "\\" in seg or "\x00" in seg:
            raise SandboxPolicyError("SANDBOX_PATH_TRAVERSAL", "Invalid target_path segment.")
        cursor = cursor / seg
        if cursor.is_symlink():
            raise SandboxPolicyError(
                "SANDBOX_SYMLINK_VIOLATION",
                "Symlink encountered along sandbox target_path.",
            )

    if not cursor.exists() or not cursor.is_dir():
        raise SandboxPolicyError(
            "SANDBOX_TARGET_NOT_FOUND",
            "Target directory does not exist inside authorized repository workspace.",
        )

    final_resolved = cursor.resolve()
    if not final_resolved.is_relative_to(repo_resolved):
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_ESCAPE",
            "Resolved target_path escapes authorized repository workspace.",
        )
    return final_resolved


def stage_clean_workspace(
    *,
    execution_id: str,
    repository_id: str,
    target_path: str,
    workspace_mode: WorkspaceMode,
    settings: Settings,
) -> StagedWorkspace:
    """Copy filtered, quota-bounded files into isolated `/sandbox-staging/<execution_id>`."""
    safe_exec_id = _validate_safe_execution_id(execution_id)
    src_root = resolve_source_repository_path(
        workspace_root=Path(settings.sandbox_workspace_root),
        repository_id=repository_id,
        target_path=target_path,
    )

    staging_base = Path(settings.sandbox_staging_dir)
    staging_base.mkdir(parents=True, exist_ok=True)
    dest_root = staging_base / safe_exec_id
    if dest_root.exists():
        raise SandboxPolicyError(
            "SANDBOX_STAGING_CONFLICT",
            f"Staging directory already exists for execution '{safe_exec_id}'.",
        )
    dest_root.mkdir(parents=True, exist_ok=False)

    staged_files = 0
    staged_bytes = 0
    skipped_files = 0

    is_writable = workspace_mode == WorkspaceMode.ISOLATED_RW
    file_mode = 0o644 if is_writable else 0o444
    dir_mode = 0o755 if is_writable else 0o555
    created_dirs: list[Path] = []

    try:
        for current_root, dir_names, file_names in os.walk(src_root, followlinks=False):
            current_path = Path(current_root)
            rel_dir = current_path.relative_to(src_root)

            # Filter subdirectories in-place: strip excluded dirs & symlinks.
            kept_dirs: list[str] = []
            for dname in sorted(dir_names):
                candidate_dir = current_path / dname
                if dname.lower() in EXCLUDED_DIR_NAMES or candidate_dir.is_symlink():
                    skipped_files += 1
                    continue
                kept_dirs.append(dname)
            dir_names[:] = kept_dirs

            dest_dir = dest_root / rel_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            created_dirs.append(dest_dir)

            for fname in sorted(file_names):
                src_file = current_path / fname
                if src_file.is_symlink() or is_excluded_filename(fname):
                    skipped_files += 1
                    continue

                st = src_file.lstat()
                if not stat.S_ISREG(st.st_mode):
                    skipped_files += 1
                    continue

                if st.st_size > settings.sandbox_max_file_bytes:
                    raise SandboxPolicyError(
                        "SANDBOX_FILE_TOO_LARGE",
                        f"File '{rel_dir / fname}' exceeds max per-file size limit ({settings.sandbox_max_file_bytes} bytes).",
                    )
                if staged_files + 1 > settings.sandbox_max_workspace_files:
                    raise SandboxPolicyError(
                        "SANDBOX_TOO_MANY_FILES",
                        f"Workspace exceeds max staged file limit ({settings.sandbox_max_workspace_files}).",
                    )
                if staged_bytes + st.st_size > settings.sandbox_max_workspace_bytes:
                    raise SandboxPolicyError(
                        "SANDBOX_WORKSPACE_TOO_LARGE",
                        f"Workspace exceeds max staged byte quota ({settings.sandbox_max_workspace_bytes} bytes).",
                    )

                dest_file = dest_dir / fname
                # O_NOFOLLOW guarantees no symlink hijack inside staging.
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(dest_file, flags, 0o600)
                try:
                    with os.fdopen(fd, "wb") as dst_f, src_file.open("rb") as src_f:
                        shutil.copyfileobj(src_f, dst_f, length=65536)
                except Exception:
                    raise

                os.chmod(dest_file, file_mode)
                if is_writable and os.geteuid() == 0:
                    os.chown(dest_file, SANDBOX_UID, SANDBOX_GID)

                staged_files += 1
                staged_bytes += st.st_size

        # Lock directory permissions bottom-up so read-only subdirs can be populated first.
        for dpath in reversed(created_dirs):
            os.chmod(dpath, dir_mode)
            if is_writable and os.geteuid() == 0:
                os.chown(dpath, SANDBOX_UID, SANDBOX_GID)
    except Exception:
        cleanup_staged_workspace(safe_exec_id, settings=settings)
        raise

    mount_spec: dict[str, Any] = {
        "Type": "volume",
        "Source": settings.sandbox_staging_volume,
        "Target": "/workspace",
        "ReadOnly": not is_writable,
        "VolumeOptions": {
            "Subpath": safe_exec_id,
        },
    }

    return StagedWorkspace(
        execution_id=safe_exec_id,
        staging_path=dest_root,
        mount_spec=mount_spec,
        staged_files=staged_files,
        staged_bytes=staged_bytes,
        skipped_files=skipped_files,
    )


@dataclass(frozen=True)
class StagedReportDir:
    """Metadata and Docker volume subpath mount for isolated test report output."""

    execution_id: str
    report_path: Path
    mount_spec: dict[str, Any]


def stage_report_directory(execution_id: str, *, settings: Settings) -> StagedReportDir:
    """Create isolated per-execution report output dir under `<staging>/.reports/<exec_id>`."""
    safe_exec_id = _validate_safe_execution_id(execution_id)
    report_root = Path(settings.sandbox_staging_dir) / REPORT_STAGING_DIR_NAME
    report_root.mkdir(parents=True, exist_ok=True)
    if os.geteuid() == 0:
        try:
            os.chmod(report_root, 0o755)
        except OSError:
            pass

    dest_dir = report_root / safe_exec_id
    if dest_dir.is_symlink():
        raise SandboxPolicyError(
            "SANDBOX_SYMLINK_VIOLATION",
            "Symlink detected at sandbox report staging path.",
        )
    if dest_dir.exists():
        cleanup_staged_report_dir(safe_exec_id, settings=settings)

    dest_dir.mkdir(parents=True, exist_ok=False)
    if os.geteuid() == 0:
        os.chown(dest_dir, SANDBOX_UID, SANDBOX_GID)
        os.chmod(dest_dir, 0o700)
    else:
        os.chmod(dest_dir, 0o777)

    mount_spec: dict[str, Any] = {
        "Type": "volume",
        "Source": settings.sandbox_staging_volume,
        "Target": "/nex-report",
        "ReadOnly": False,
        "VolumeOptions": {
            "Subpath": f"{REPORT_STAGING_DIR_NAME}/{safe_exec_id}",
        },
    }
    return StagedReportDir(
        execution_id=safe_exec_id,
        report_path=dest_dir,
        mount_spec=mount_spec,
    )


def cleanup_staged_report_dir(execution_id: str, *, settings: Settings) -> bool:
    """Securely remove isolated temporary test report directory."""
    safe_exec_id = _validate_safe_execution_id(execution_id)
    dest_dir = Path(settings.sandbox_staging_dir) / REPORT_STAGING_DIR_NAME / safe_exec_id
    if not dest_dir.exists() and not dest_dir.is_symlink():
        return True
    if dest_dir.is_symlink():
        dest_dir.unlink(missing_ok=True)
        return not dest_dir.exists()

    def _on_rm_error(func: Any, path: str, exc_info: Any) -> None:
        try:
            os.chmod(path, 0o700)
            func(path)
        except OSError:
            pass

    for current, _, _ in os.walk(dest_dir, followlinks=False):
        try:
            os.chmod(current, 0o700)
        except OSError:
            pass
    shutil.rmtree(dest_dir, onerror=_on_rm_error)
    return not dest_dir.exists()


def cleanup_staged_workspace(execution_id: str, *, settings: Settings) -> bool:
    """Securely remove temporary staging files (even read-only 0555/0444 trees) and reports."""
    safe_exec_id = _validate_safe_execution_id(execution_id)
    dest_root = Path(settings.sandbox_staging_dir) / safe_exec_id
    workspace_ok = True
    if dest_root.exists():
        def _on_rm_error(func: Any, path: str, exc_info: Any) -> None:
            try:
                os.chmod(path, 0o700)
                func(path)
            except OSError:
                pass

        for current, _, _ in os.walk(dest_root, followlinks=False):
            try:
                os.chmod(current, 0o700)
            except OSError:
                pass
        shutil.rmtree(dest_root, onerror=_on_rm_error)
        workspace_ok = not dest_root.exists()

    report_ok = cleanup_staged_report_dir(safe_exec_id, settings=settings)
    return workspace_ok and report_ok
