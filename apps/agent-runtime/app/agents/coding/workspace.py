"""NEX Coding Agent — Controlled Repository Workspace Manager (Step 18.5).

Architecture decision (Step 18.5 Phase 1):
- Canonical repository checkouts remain read-only under `NEX_WORKSPACE_ROOT`
  (`/workspaces/<repository_uuid>`), preserving Step 16 read-only MCP access
  and Step 17 clean-room sandbox staging.
- Repository file modifications NEVER happen inside disposable Docker Sandbox
  containers, NEVER touch arbitrary host paths, and NEVER execute shell tools.
- Controlled edits execute exclusively inside an isolated per-repository and
  per-AgentRun writable working directory under `NEX_CODING_WORKSPACE_ROOT`
  (`/coding-workspaces/<repository_uuid>/<agent_run_id>`), materialized cleanly
  from the read-only canonical checkout after fail-closed ownership, run,
  revision, symlink, and concurrency validation.
- Limitation: Remote multi-host workspace staging (for remote Docker Engine
  hosts) remains unsupported in Step 18.5; only local / shared-volume
  workspaces on the same host/Compose stack are supported.
"""

from __future__ import annotations

import asyncio
import fcntl
import fnmatch
import json
import logging
import os
import re
import shutil
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from app.agents.coding.contracts import CodingTask, validate_safe_relative_path
from app.agents.coding.lifecycle import validate_task_ownership
from app.agents.repo_intelligence.parser import compute_sha256
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.core.exceptions import NexRuntimeError
from app.mcp.workspace import (
    MCPWorkspaceError,
    resolve_authorized_repository_workspace,
    validate_repository_uuid,
    validate_workspace_root_config,
)

logger = logging.getLogger("agent_runtime.agents.coding.workspace")

SUPPORTED_WORKSPACE_TOPOLOGY = "local_shared_volume"
REMOTE_WORKSPACE_STAGING_SUPPORTED = False
REMOTE_WORKSPACE_LIMITATION_NOTE = (
    "Only local/shared-volume repository workspaces under NEX_WORKSPACE_ROOT and "
    "NEX_CODING_WORKSPACE_ROOT are supported; remote multi-host Docker workspace "
    "staging remains deferred."
)

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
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
    }
)

_EXCLUDED_FILE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    ".dockercfg",
    ".dockerconfigjson",
    "credentials.json",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    "*service_account*.json",
    "*service-account*.json",
    "firebase*adminsdk*.json",
)

WorkspaceAuthorizerCallback = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class WorkspaceError(NexRuntimeError):
    """Base error for controlled repository workspace operations."""


class WorkspaceUnavailableError(WorkspaceError):
    def __init__(self, message: str, *, code: str = "CODING_WORKSPACE_UNAVAILABLE") -> None:
        super().__init__(message=message, code=code, status_code=404)


class WorkspaceStaleError(WorkspaceError):
    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="CODING_WORKSPACE_STALE", status_code=409)


class WorkspaceIdentityMismatchError(WorkspaceError):
    def __init__(self, message: str) -> None:
        super().__init__(
            message=message,
            code="CODING_WORKSPACE_IDENTITY_MISMATCH",
            status_code=403,
        )


class WorkspaceSymlinkError(WorkspaceError):
    def __init__(self, message: str) -> None:
        super().__init__(
            message=message,
            code="CODING_WORKSPACE_SYMLINK_FORBIDDEN",
            status_code=403,
        )


class WorkspaceEscapeError(WorkspaceError):
    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="CODING_WORKSPACE_ESCAPE", status_code=403)


class WorkspaceAuthorizationError(WorkspaceError):
    def __init__(self, message: str) -> None:
        super().__init__(
            message=message,
            code="CODING_WORKSPACE_UNAUTHORIZED",
            status_code=403,
        )


class WorkspaceConcurrencyError(WorkspaceError):
    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="CODING_WORKSPACE_BUSY", status_code=409)


@dataclass(frozen=True)
class WorkspaceDescriptor:
    """Verified handle binding a writable run workspace to an authorized repo/user/run."""

    repository_id: str
    user_id: str
    agent_run_id: str
    task_id: str
    source_path: Path
    workspace_path: Path
    base_revision: str
    meta_path: Path
    lock_path: Path
    authorized_at: datetime


def _is_excluded_source_file(filename: str) -> bool:
    lower = filename.lower()
    return any(fnmatch.fnmatch(lower, pat) for pat in _EXCLUDED_FILE_PATTERNS)


def validate_safe_run_identifier(run_id: str) -> str:
    """Ensure AgentRun ID is a single safe directory component without separators."""
    clean = (run_id or "").strip()
    if not clean or not _SAFE_RUN_ID_RE.fullmatch(clean):
        raise WorkspaceEscapeError("Invalid agent_run_id for workspace resolution.")
    return clean


def detect_workspace_revision(repo_dir: Path) -> str:
    """Inspect static revision marker (`.nex-revision` or `.git/HEAD`) without spawning processes."""
    if not repo_dir.exists() or not repo_dir.is_dir():
        return ""

    rev_marker = repo_dir / ".nex-revision"
    if rev_marker.exists() and not rev_marker.is_symlink() and rev_marker.is_file():
        try:
            text = rev_marker.read_text(encoding="utf-8", errors="ignore").strip()
            if text and len(text) <= 128:
                return text
        except OSError:
            pass

    git_dir = repo_dir / ".git"
    head_file = git_dir / "HEAD"
    if (
        git_dir.exists()
        and not git_dir.is_symlink()
        and git_dir.is_dir()
        and head_file.exists()
        and not head_file.is_symlink()
        and head_file.is_file()
    ):
        try:
            head_val = head_file.read_text(encoding="utf-8", errors="ignore").strip()
            if head_val.startswith("ref:"):
                ref_rel = head_val[4:].strip()
                if (
                    ref_rel
                    and not ref_rel.startswith("/")
                    and ".." not in ref_rel
                    and "\x00" not in ref_rel
                ):
                    ref_path = (git_dir / ref_rel).resolve(strict=False)
                    git_resolved = git_dir.resolve(strict=True)
                    if (
                        ref_path.is_relative_to(git_resolved)
                        and ref_path.exists()
                        and not ref_path.is_symlink()
                        and ref_path.is_file()
                    ):
                        return ref_path.read_text(encoding="utf-8", errors="ignore").strip()[:128]
            elif head_val:
                return head_val[:128]
        except OSError:
            return ""
    return ""


def _revision_matches(expected: str, actual: str) -> bool:
    """Compare commit SHAs supporting full SHA and 7+ char prefix agreement."""
    exp = (expected or "").strip().lower()
    act = (actual or "").strip().lower()
    if not exp or not act:
        return True
    if exp == act:
        return True
    if len(exp) >= 7 and len(act) >= 7:
        return act.startswith(exp) or exp.startswith(act)
    return False


def resolve_target_path(workspace_path: Path, relative_path: str) -> tuple[Path, str]:
    """Confine relative_path strictly inside workspace_path, blocking every symlink segment."""
    rel_posix = validate_safe_relative_path(
        relative_path,
        allow_empty=False,
        reject_sensitive=True,
    )
    ws_resolved = workspace_path.resolve(strict=True)

    cursor = ws_resolved
    for seg in rel_posix.split("/"):
        cursor = cursor / seg
        if cursor.is_symlink():
            raise WorkspaceSymlinkError(
                f"Symlink encountered along target path '{rel_posix}'."
            )

    resolved_target = cursor.resolve(strict=False)
    try:
        resolved_target.relative_to(ws_resolved)
    except ValueError:
        raise WorkspaceEscapeError(
            f"Target path '{rel_posix}' escapes authorized workspace boundary."
        ) from None
    if resolved_target == ws_resolved:
        raise WorkspaceEscapeError("Operation target cannot be the workspace root directory.")

    return resolved_target, rel_posix


def compute_workspace_inventory_hashes(workspace_path: Path) -> dict[str, str]:
    """Read-only SHA-256 inventory of all regular files inside workspace_path."""
    ws_resolved = workspace_path.resolve(strict=True)
    hashes: dict[str, str] = {}

    for current_root, dir_names, file_names in os.walk(ws_resolved, followlinks=False):
        current_path = Path(current_root)
        kept_dirs: list[str] = []
        for dname in sorted(dir_names):
            cand = current_path / dname
            if dname.lower() in _EXCLUDED_DIR_NAMES or cand.is_symlink():
                continue
            kept_dirs.append(dname)
        dir_names[:] = kept_dirs

        for fname in sorted(file_names):
            fpath = current_path / fname
            if fpath.is_symlink() or _is_excluded_source_file(fname):
                continue
            try:
                st = fpath.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = fpath.relative_to(ws_resolved).as_posix()
            fd = os.open(fpath, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                with os.fdopen(fd, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            try:
                hashes[rel] = compute_sha256(raw.decode("utf-8"))
            except UnicodeDecodeError:
                hashes[rel] = compute_sha256(raw.hex())

    return hashes


class RepositoryWorkspaceManager:
    """Resolves, authorizes, locks, and isolates per-run writable repository workspaces."""

    _process_locks: dict[str, asyncio.Lock] = {}

    def __init__(
        self,
        *,
        cfg: Settings | None = None,
        authorizer: WorkspaceAuthorizerCallback | None = None,
        backend_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._cfg = cfg or global_settings
        self._authorizer = authorizer
        self._backend_transport = backend_transport

    def _lock_for_key(self, key: str) -> asyncio.Lock:
        lock = self._process_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._process_locks[key] = lock
        return lock

    def _validate_coding_root(self) -> Path:
        try:
            coding_root = validate_workspace_root_config(self._cfg.nex_coding_workspace_root)
        except MCPWorkspaceError as exc:
            raise WorkspaceEscapeError(str(exc)) from exc
        if coding_root.is_symlink():
            raise WorkspaceSymlinkError("NEX_CODING_WORKSPACE_ROOT must not be a symlink.")
        coding_root.mkdir(parents=True, exist_ok=True)
        return coding_root.resolve(strict=True)

    def _resolve_canonical_source(self, repository_id: str) -> Path:
        try:
            return resolve_authorized_repository_workspace(
                repository_id,
                cfg=self._cfg,
                require_exists=False,
            )
        except MCPWorkspaceError as exc:
            msg = str(exc)
            if "symlink" in msg.lower():
                raise WorkspaceSymlinkError(msg) from exc
            if "escape" in msg.lower() or "restricted" in msg.lower() or "invalid" in msg.lower() or "uuid" in msg.lower():
                raise WorkspaceEscapeError(msg) from exc
            raise WorkspaceUnavailableError(msg) from exc

    def _resolve_run_paths(
        self,
        *,
        coding_root: Path,
        repo_uuid: str,
        safe_run_id: str,
    ) -> tuple[Path, Path, Path]:
        repo_dir = coding_root / repo_uuid
        if repo_dir.is_symlink():
            raise WorkspaceSymlinkError("Writable repository directory must not be a symlink.")
        ws_path = repo_dir / safe_run_id
        if ws_path.is_symlink():
            raise WorkspaceSymlinkError("Writable run workspace directory must not be a symlink.")

        meta_path = coding_root / ".meta" / repo_uuid / f"{safe_run_id}.json"
        lock_path = coding_root / ".locks" / f"{repo_uuid}__{safe_run_id}.lock"
        return ws_path, meta_path, lock_path

    async def authorize_workspace_access(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        expected_base_revision: str = "",
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """Fail closed unless both local task ownership and Django backend authorize access."""
        validate_task_ownership(
            task=task,
            actor_user_id=actor_user_id,
            expected_repository_id=task.repository_id,
        )
        payload = {
            "user_id": actor_user_id,
            "repository_id": task.repository_id,
            "agent_run_id": task.agent_run_id,
            "task_id": task.task_id,
            "expected_base_revision": expected_base_revision or "",
            "correlation_id": correlation_id[:64],
        }

        if self._authorizer is not None:
            decision = await self._authorizer(payload)
        else:
            headers = {
                "X-Internal-Service-Key": self._cfg.internal_service_secret,
                "Accept": "application/json",
            }
            if correlation_id:
                headers["X-Correlation-ID"] = correlation_id[:64]
            try:
                async with httpx.AsyncClient(
                    base_url=self._cfg.backend_url,
                    timeout=self._cfg.backend_timeout_seconds,
                    transport=self._backend_transport,
                ) as client:
                    resp = await client.post(
                        "/api/v1/internal/repositories/workspace/authorize/",
                        json=payload,
                        headers=headers,
                    )
            except Exception as exc:
                logger.error("Workspace authorization backend call failed: %s", type(exc).__name__)
                raise WorkspaceAuthorizationError(
                    "Workspace authorization service unavailable; failing closed."
                ) from exc

            if resp.status_code >= 500:
                raise WorkspaceAuthorizationError(
                    "Workspace authorization service returned server error; failing closed."
                )
            if resp.status_code >= 400:
                raise WorkspaceAuthorizationError(
                    f"Workspace authorization denied request (HTTP {resp.status_code})."
                )
            decision = resp.json() if resp.content else {}

        if not isinstance(decision, dict) or not bool(decision.get("allowed", False)):
            reason = str((decision or {}).get("reason") or "Workspace access denied by policy.")
            code = str((decision or {}).get("code") or "")
            if code == "STALE_REVISION" or "stale" in reason.lower():
                raise WorkspaceStaleError(reason)
            raise WorkspaceAuthorizationError(reason)

        return decision

    def _write_meta_atomic(self, meta_path: Path, metadata: dict[str, Any]) -> None:
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = meta_path.with_name(f".{meta_path.name}.{os.getpid()}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(metadata, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, meta_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def _read_and_verify_meta(
        self,
        meta_path: Path,
        *,
        repo_uuid: str,
        user_id: str,
        agent_run_id: str,
        expected_base_revision: str,
    ) -> dict[str, Any]:
        if meta_path.is_symlink() or not meta_path.exists() or not meta_path.is_file():
            raise WorkspaceIdentityMismatchError(
                "Existing workspace lacks verified NEX ownership metadata."
            )
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkspaceIdentityMismatchError("Corrupted workspace identity metadata.") from exc

        if not isinstance(data, dict):
            raise WorkspaceIdentityMismatchError("Invalid workspace identity metadata format.")
        if (
            str(data.get("repository_id", "")).lower() != repo_uuid.lower()
            or str(data.get("user_id", "")) != user_id
            or str(data.get("agent_run_id", "")) != agent_run_id
        ):
            raise WorkspaceIdentityMismatchError(
                "Workspace identity metadata belongs to another user, repository, or AgentRun."
            )
        recorded_rev = str(data.get("base_revision") or "")
        if expected_base_revision and recorded_rev and not _revision_matches(expected_base_revision, recorded_rev):
            raise WorkspaceStaleError(
                f"Workspace base revision '{recorded_rev}' does not match expected '{expected_base_revision}'."
            )
        return data

    def _stage_from_source(self, source_path: Path, ws_path: Path) -> tuple[int, int]:
        if source_path.is_symlink():
            raise WorkspaceSymlinkError("Canonical source workspace must not be a symlink.")
        if not source_path.exists() or not source_path.is_dir():
            raise WorkspaceUnavailableError(
                f"Canonical repository workspace '{source_path.name}' is not provisioned."
            )

        ws_path.parent.mkdir(parents=True, exist_ok=True)
        stage_tmp = ws_path.parent / f".staging-{ws_path.name}-{os.getpid()}"
        if stage_tmp.exists():
            shutil.rmtree(stage_tmp, ignore_errors=True)
        stage_tmp.mkdir(parents=True, exist_ok=False)

        copied_files = 0
        copied_bytes = 0
        try:
            for current_root, dir_names, file_names in os.walk(source_path, followlinks=False):
                current_path = Path(current_root)
                rel_dir = current_path.relative_to(source_path)

                kept_dirs: list[str] = []
                for dname in sorted(dir_names):
                    cand_dir = current_path / dname
                    if dname.lower() in _EXCLUDED_DIR_NAMES or cand_dir.is_symlink():
                        continue
                    kept_dirs.append(dname)
                dir_names[:] = kept_dirs

                dest_dir = stage_tmp / rel_dir
                dest_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(dest_dir, 0o755)

                for fname in sorted(file_names):
                    src_file = current_path / fname
                    if src_file.is_symlink() or _is_excluded_source_file(fname):
                        continue
                    st = src_file.lstat()
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    if copied_files + 1 > self._cfg.nex_coding_workspace_max_files:
                        raise WorkspaceUnavailableError(
                            "Workspace exceeds configured maximum file count limit."
                        )
                    if copied_bytes + st.st_size > self._cfg.nex_coding_workspace_max_bytes:
                        raise WorkspaceUnavailableError(
                            "Workspace exceeds configured maximum byte quota."
                        )

                    dest_file = dest_dir / fname
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(dest_file, flags, 0o644)
                    with os.fdopen(fd, "wb") as dst_f, src_file.open("rb") as src_f:
                        shutil.copyfileobj(src_f, dst_f, length=65536)
                    copied_files += 1
                    copied_bytes += st.st_size

            os.replace(stage_tmp, ws_path)
            return copied_files, copied_bytes
        except Exception:
            shutil.rmtree(stage_tmp, ignore_errors=True)
            raise

    async def prepare_workspace(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        expected_base_revision: str = "",
        correlation_id: str = "",
    ) -> WorkspaceDescriptor:
        """Authorize, validate revision, and provision or verify writable run workspace."""
        repo_uuid = validate_repository_uuid(task.repository_id)
        safe_run_id = validate_safe_run_identifier(task.agent_run_id)
        expected_rev = (expected_base_revision or "").strip()

        await self.authorize_workspace_access(
            task=task,
            actor_user_id=actor_user_id,
            expected_base_revision=expected_rev,
            correlation_id=correlation_id,
        )

        source_path = self._resolve_canonical_source(repo_uuid)
        coding_root = self._validate_coding_root()
        ws_path, meta_path, lock_path = self._resolve_run_paths(
            coding_root=coding_root,
            repo_uuid=repo_uuid,
            safe_run_id=safe_run_id,
        )

        if source_path.exists():
            source_rev = detect_workspace_revision(source_path)
            if expected_rev and source_rev and not _revision_matches(expected_rev, source_rev):
                raise WorkspaceStaleError(
                    f"Canonical repository workspace revision '{source_rev}' is stale (expected '{expected_rev}')."
                )
        else:
            source_rev = expected_rev

        if ws_path.exists():
            if not ws_path.is_dir():
                raise WorkspaceUnavailableError("Run workspace path is not a directory.")
            meta = self._read_and_verify_meta(
                meta_path,
                repo_uuid=repo_uuid,
                user_id=actor_user_id,
                agent_run_id=safe_run_id,
                expected_base_revision=expected_rev,
            )
            effective_rev = str(meta.get("base_revision") or source_rev or expected_rev)
        else:
            if not source_path.exists() or not source_path.is_dir():
                raise WorkspaceUnavailableError(
                    f"Authorized repository workspace '{repo_uuid}' is missing under NEX_WORKSPACE_ROOT."
                )
            self._stage_from_source(source_path, ws_path)
            effective_rev = source_rev or expected_rev
            self._write_meta_atomic(
                meta_path,
                {
                    "repository_id": repo_uuid,
                    "user_id": actor_user_id,
                    "agent_run_id": safe_run_id,
                    "task_id": task.task_id,
                    "base_revision": effective_rev,
                    "created_at": datetime.now(UTC).isoformat(),
                    "topology": SUPPORTED_WORKSPACE_TOPOLOGY,
                },
            )

        return WorkspaceDescriptor(
            repository_id=repo_uuid,
            user_id=actor_user_id,
            agent_run_id=safe_run_id,
            task_id=task.task_id,
            source_path=source_path,
            workspace_path=ws_path.resolve(strict=True),
            base_revision=effective_rev,
            meta_path=meta_path,
            lock_path=lock_path,
            authorized_at=datetime.now(UTC),
        )

    async def verify_existing_run_workspace(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        expected_base_revision: str = "",
        correlation_id: str = "",
    ) -> WorkspaceDescriptor:
        """Fail closed unless the authorized per-run coding workspace already exists and verifies."""
        repo_uuid = validate_repository_uuid(task.repository_id)
        safe_run_id = validate_safe_run_identifier(task.agent_run_id)
        expected_rev = (expected_base_revision or "").strip()

        await self.authorize_workspace_access(
            task=task,
            actor_user_id=actor_user_id,
            expected_base_revision=expected_rev,
            correlation_id=correlation_id,
        )

        source_path = self._resolve_canonical_source(repo_uuid)
        coding_root = self._validate_coding_root()
        ws_path, meta_path, lock_path = self._resolve_run_paths(
            coding_root=coding_root,
            repo_uuid=repo_uuid,
            safe_run_id=safe_run_id,
        )
        if not ws_path.exists():
            raise WorkspaceUnavailableError(
                f"Coding workspace for run '{safe_run_id}' does not exist; apply approved changes first."
            )
        if ws_path.is_symlink() or not ws_path.is_dir():
            raise WorkspaceSymlinkError("Run workspace path must be a non-symlink directory.")

        meta = self._read_and_verify_meta(
            meta_path,
            repo_uuid=repo_uuid,
            user_id=actor_user_id,
            agent_run_id=safe_run_id,
            expected_base_revision=expected_rev,
        )
        effective_rev = str(meta.get("base_revision") or expected_rev)

        return WorkspaceDescriptor(
            repository_id=repo_uuid,
            user_id=actor_user_id,
            agent_run_id=safe_run_id,
            task_id=task.task_id,
            source_path=source_path,
            workspace_path=ws_path.resolve(strict=True),
            base_revision=effective_rev,
            meta_path=meta_path,
            lock_path=lock_path,
            authorized_at=datetime.now(UTC),
        )

    def read_safe_text_snapshots(
        self,
        descriptor: WorkspaceDescriptor,
        relative_paths: list[str],
        *,
        max_file_bytes: int = 64 * 1024,
        max_total_bytes: int = 180 * 1024,
    ) -> dict[str, str]:
        """Safely read bounded UTF-8 file snapshots from an existing coding run workspace."""
        snapshots: dict[str, str] = {}
        used_bytes = 0
        seen: set[str] = set()

        for raw_rel in relative_paths:
            try:
                target, rel_posix = resolve_target_path(descriptor.workspace_path, raw_rel)
            except Exception:
                continue
            if rel_posix in seen or not target.exists() or target.is_symlink():
                continue
            seen.add(rel_posix)
            try:
                st = target.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_file_bytes:
                continue
            if used_bytes + st.st_size > max_total_bytes:
                break
            try:
                fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                with os.fdopen(fd, "rb") as fh:
                    raw_bytes = fh.read(max_file_bytes + 1)
            except OSError:
                continue
            if len(raw_bytes) > max_file_bytes:
                continue
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if "\x00" in text:
                continue
            snapshots[rel_posix] = text
            used_bytes += len(raw_bytes)
        return snapshots

    @asynccontextmanager
    async def acquire_session(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        expected_base_revision: str = "",
        correlation_id: str = "",
    ) -> AsyncIterator[WorkspaceDescriptor]:
        """Acquire exclusive concurrency lock (in-process + flock) for controlled workspace ops."""
        repo_uuid = validate_repository_uuid(task.repository_id)
        safe_run_id = validate_safe_run_identifier(task.agent_run_id)
        coding_root = self._validate_coding_root()
        _, _, lock_path = self._resolve_run_paths(
            coding_root=coding_root,
            repo_uuid=repo_uuid,
            safe_run_id=safe_run_id,
        )
        lock_key = f"{repo_uuid}:{safe_run_id}"
        async_lock = self._lock_for_key(lock_key)

        if async_lock.locked():
            raise WorkspaceConcurrencyError(
                f"Workspace for repository '{repo_uuid}' and run '{safe_run_id}' is busy."
            )

        async with async_lock:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise WorkspaceConcurrencyError(
                        f"Concurrent file operation in progress for workspace '{repo_uuid}/{safe_run_id}'."
                    ) from exc

                descriptor = await self.prepare_workspace(
                    task=task,
                    actor_user_id=actor_user_id,
                    expected_base_revision=expected_base_revision,
                    correlation_id=correlation_id,
                )
                yield descriptor
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(lock_fd)

    def resolve_target_path(self, descriptor: WorkspaceDescriptor, relative_path: str) -> tuple[Path, str]:
        return resolve_target_path(descriptor.workspace_path, relative_path)

    def cleanup_workspace(
        self,
        *,
        repository_id: str,
        agent_run_id: str,
        user_id: str,
    ) -> bool:
        """Safely remove isolated writable run workspace and its metadata after verification."""
        repo_uuid = validate_repository_uuid(repository_id)
        safe_run_id = validate_safe_run_identifier(agent_run_id)
        coding_root = self._validate_coding_root()
        ws_path, meta_path, lock_path = self._resolve_run_paths(
            coding_root=coding_root,
            repo_uuid=repo_uuid,
            safe_run_id=safe_run_id,
        )
        if not ws_path.exists():
            meta_path.unlink(missing_ok=True)
            return True
        self._read_and_verify_meta(
            meta_path,
            repo_uuid=repo_uuid,
            user_id=user_id,
            agent_run_id=safe_run_id,
            expected_base_revision="",
        )
        shutil.rmtree(ws_path)
        meta_path.unlink(missing_ok=True)
        lock_path.unlink(missing_ok=True)
        return not ws_path.exists()
