"""
NEX Agent Runtime — Trusted Read-Only Repository Workspace Resolver (Step 16).

Resolves authorized repository workspaces strictly by validated repository UUID
inside `settings.nex_workspace_root` (default `/workspaces`).

Security guarantees:
  - Never accepts arbitrary host filesystem paths or relative `..` segments.
  - Strictly validates canonical repository UUIDs before path construction.
  - Rejects symlinks pointing out of or mounted into repository workspace roots.
  - Rejects forbidden system and secret directories (`/`, `/etc`, `/run/secrets`, etc.).
  - Workspace directories remain strictly read-only for MCP tools.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.exceptions import MCPTransportSecurityError

_FORBIDDEN_WORKSPACE_BASES: tuple[str, ...] = (
    "/",
    "/etc",
    "/proc",
    "/sys",
    "/root",
    "/run/secrets",
    "/var/run",
    "/boot",
    "/dev",
)


class MCPWorkspaceError(MCPTransportSecurityError):
    """Raised when an MCP repository workspace path fails isolation or availability checks."""


def validate_workspace_root_config(raw_root: str) -> Path:
    """Validate and resolve the configured NEX workspace base directory."""
    clean = (raw_root or "").strip()
    if not clean or "\x00" in clean:
        raise MCPWorkspaceError("NEX_WORKSPACE_ROOT must be a non-empty valid directory path.")
    candidate = Path(clean)
    if ".." in candidate.parts or not candidate.is_absolute():
        raise MCPWorkspaceError(
            "NEX_WORKSPACE_ROOT must be an absolute path without '..' segments."
        )

    resolved = candidate.resolve(strict=False)
    resolved_posix = resolved.as_posix()
    for forbidden in _FORBIDDEN_WORKSPACE_BASES:
        if resolved_posix == forbidden or (
            forbidden != "/" and resolved_posix.startswith(f"{forbidden}/")
        ):
            raise MCPWorkspaceError(
                f"NEX_WORKSPACE_ROOT '{resolved_posix}' references a restricted system path."
            )
    return resolved


def validate_repository_uuid(repository_id: str | None) -> str:
    """Parse and return canonical lowercase UUID string for a repository identifier."""
    clean = (repository_id or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or "\x00" in clean:
        raise MCPWorkspaceError("Invalid repository identifier for workspace resolution.")
    try:
        parsed = uuid.UUID(clean)
    except (ValueError, TypeError, AttributeError) as exc:
        raise MCPWorkspaceError("Repository identifier must be a valid UUID.") from exc
    return str(parsed)


def resolve_authorized_repository_workspace(
    repository_id: str | None,
    *,
    cfg: Settings | None = None,
    require_exists: bool = True,
) -> Path:
    """Resolve `<NEX_WORKSPACE_ROOT>/<repository_uuid>` strictly inside workspace boundary."""
    effective_cfg = cfg or global_settings
    canonical_id = validate_repository_uuid(repository_id)
    base_dir = validate_workspace_root_config(effective_cfg.nex_workspace_root)

    if require_exists and (not base_dir.exists() or not base_dir.is_dir()):
        raise MCPWorkspaceError(
            f"Workspace root directory '{base_dir}' is not provisioned or mounted."
        )

    repo_candidate = base_dir / canonical_id
    if repo_candidate.is_symlink():
        raise MCPWorkspaceError(
            f"Repository workspace symlink is forbidden for '{canonical_id}'."
        )

    resolved_repo = repo_candidate.resolve(strict=False)
    try:
        resolved_repo.relative_to(base_dir)
    except ValueError:
        raise MCPWorkspaceError(
            f"Resolved repository workspace escapes '{base_dir}'."
        ) from None

    if resolved_repo.parent != base_dir or resolved_repo.name != canonical_id:
        raise MCPWorkspaceError(
            f"Repository workspace must reside directly inside '{base_dir}/{canonical_id}'."
        )

    if require_exists and (not resolved_repo.exists() or not resolved_repo.is_dir()):
        raise MCPWorkspaceError(
            f"Authorized repository workspace '{canonical_id}' is not available under '{base_dir}'."
        )

    return resolved_repo


def resolve_explicit_workspace_within_root(
    working_dir: str,
    *,
    cfg: Settings | None = None,
    require_exists: bool = True,
) -> Path:
    """Validate an explicit working_dir sits strictly inside configured NEX_WORKSPACE_ROOT."""
    effective_cfg = cfg or global_settings
    clean = (working_dir or "").strip()
    if not clean or "\x00" in clean:
        raise MCPWorkspaceError("Workspace directory path cannot be empty.")

    base_dir = validate_workspace_root_config(effective_cfg.nex_workspace_root)
    raw_path = Path(clean)
    if ".." in raw_path.parts:
        raise MCPWorkspaceError("Workspace directory path cannot contain '..' segments.")

    candidate = raw_path if raw_path.is_absolute() else (base_dir / raw_path)
    if candidate.is_symlink():
        raise MCPWorkspaceError("Symlinked workspace directories are forbidden.")

    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(base_dir)
    except ValueError:
        raise MCPWorkspaceError(
            f"Requested workspace directory must reside inside '{base_dir}'."
        ) from None

    if resolved == base_dir:
        raise MCPWorkspaceError("Workspace directory must target a repository directory, not the base root.")

    if require_exists and (not resolved.exists() or not resolved.is_dir()):
        raise MCPWorkspaceError("Configured repository workspace directory does not exist.")

    return resolved
