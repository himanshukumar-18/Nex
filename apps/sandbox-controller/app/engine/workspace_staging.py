"""NEX Sandbox Controller — Clean-Room Workspace Staging (Step 17).

Safely resolves repository sources strictly within `SANDBOX_WORKSPACE_ROOT`
(`<root>/<repository_uuid>`), blocks symlinks and path traversal, strips
credentials/keys/VCS history (`.git`, `.env*`, `*.pem`, `*.key`, etc.),
enforces strict file count and byte quotas, and materializes an isolated
per-execution directory inside `SANDBOX_STAGING_DIR/<execution_id>` backed by
the shared Docker staging volume (`VolumeOptions.Subpath`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.engine.contracts import WorkspaceMode, WorkspaceSource
from app.engine.policy import SANDBOX_GID, SANDBOX_UID, SandboxPolicyError

REPORT_STAGING_DIR_NAME = ".reports"

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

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
        ".nex-meta",
        ".meta",
        ".locks",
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


def _descend_safe_target_dir(base_dir: Path, target_path: str) -> Path:
    """Descend optional relative POSIX directory without traversing symlinks."""
    if not target_path:
        return base_dir

    cursor = base_dir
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
    if not final_resolved.is_relative_to(base_dir):
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_ESCAPE",
            "Resolved target_path escapes authorized repository workspace.",
        )
    return final_resolved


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

    if workspace_root.is_symlink():
        raise SandboxPolicyError(
            "SANDBOX_SYMLINK_VIOLATION",
            "Workspace confinement root must not be a symlink.",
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

    return _descend_safe_target_dir(repo_resolved, target_path)


def resolve_coding_run_source_path(
    *,
    coding_workspace_root: Path,
    repository_id: str,
    coding_run_id: str,
    user_id: str,
    target_path: str,
) -> Path:
    """Resolve `<coding_workspace_root>/<repo_uuid>/<run_id>` after strict `.meta` verification."""
    repo_uuid = repository_id.strip().lower()
    if not _UUID_RE.fullmatch(repo_uuid):
        raise SandboxPolicyError(
            "SANDBOX_INVALID_REPOSITORY_ID",
            "Repository identifier must be a valid canonical UUID.",
        )
    safe_run_id = (coding_run_id or "").strip()
    if not safe_run_id or not _SAFE_RUN_ID_RE.fullmatch(safe_run_id):
        raise SandboxPolicyError(
            "SANDBOX_INVALID_RUN_ID",
            "Coding workspace run identifier is invalid.",
        )
    actor_user_id = (user_id or "").strip()
    if not actor_user_id:
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_UNAUTHORIZED",
            "User identity is required to resolve a coding workspace.",
        )

    if coding_workspace_root.is_symlink() or not coding_workspace_root.exists():
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_NOT_FOUND",
            "Coding workspace root is missing or unsafe.",
        )
    root_resolved = coding_workspace_root.resolve()

    meta_root = root_resolved / ".meta"
    meta_repo_dir = meta_root / repo_uuid
    meta_file = meta_repo_dir / f"{safe_run_id}.json"
    if (
        meta_root.is_symlink()
        or meta_repo_dir.is_symlink()
        or meta_file.is_symlink()
        or not meta_file.exists()
    ):
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_UNAUTHORIZED",
            "Coding workspace metadata is missing or invalid.",
        )
    try:
        fd = os.open(meta_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            meta_data = json.loads(fh.read())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_UNAUTHORIZED",
            "Failed reading coding workspace metadata safely.",
        ) from exc

    if not isinstance(meta_data, dict):
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_UNAUTHORIZED",
            "Invalid coding workspace metadata payload.",
        )
    if (
        str(meta_data.get("repository_id", "")).strip().lower() != repo_uuid
        or str(meta_data.get("user_id", "")).strip() != actor_user_id
        or str(meta_data.get("agent_run_id", "")).strip() != safe_run_id
    ):
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_UNAUTHORIZED",
            "Coding workspace metadata does not match the authorized user, repository, and run.",
        )

    repo_dir = root_resolved / repo_uuid
    if repo_dir.is_symlink() or not repo_dir.exists() or not repo_dir.is_dir():
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_NOT_FOUND",
            f"Coding workspace repository directory for '{repo_uuid}' is unavailable.",
        )
    repo_resolved = repo_dir.resolve()
    if not repo_resolved.is_relative_to(root_resolved) or repo_resolved == root_resolved:
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_ESCAPE",
            "Coding workspace repository escapes confinement root.",
        )
    run_dir = repo_resolved / safe_run_id
    if run_dir.is_symlink():
        raise SandboxPolicyError(
            "SANDBOX_SYMLINK_VIOLATION",
            "Coding run workspace directory must not be a symlink.",
        )
    if not run_dir.exists() or not run_dir.is_dir():
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_NOT_FOUND",
            f"Authorized coding workspace for run '{safe_run_id}' does not exist.",
        )

    run_resolved = run_dir.resolve()
    if not run_resolved.is_relative_to(repo_resolved) or run_resolved == repo_resolved:
        raise SandboxPolicyError(
            "SANDBOX_WORKSPACE_ESCAPE",
            "Coding run workspace escapes repository confinement root.",
        )

    return _descend_safe_target_dir(run_resolved, target_path)


def stage_clean_workspace(
    *,
    execution_id: str,
    repository_id: str,
    target_path: str,
    workspace_mode: WorkspaceMode,
    settings: Settings,
    user_id: str = "",
    workspace_source: WorkspaceSource = WorkspaceSource.CANONICAL,
    coding_run_id: str = "",
) -> StagedWorkspace:
    """Copy filtered, quota-bounded files into isolated `/sandbox-staging/<execution_id>`."""
    safe_exec_id = _validate_safe_execution_id(execution_id)
    if workspace_source == WorkspaceSource.CODING_WORKSPACE:
        if workspace_mode != WorkspaceMode.READ_ONLY:
            raise SandboxPolicyError(
                "SANDBOX_POLICY_VIOLATION",
                "Coding workspace staging must use read_only workspace_mode.",
            )
        src_root = resolve_coding_run_source_path(
            coding_workspace_root=Path(settings.sandbox_coding_workspace_root),
            repository_id=repository_id,
            coding_run_id=coding_run_id,
            user_id=user_id,
            target_path=target_path,
        )
    else:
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
