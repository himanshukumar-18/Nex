"""
NEX Built-in MCP Server Adapters Package (Step 16).

Constructs local in-memory FastMCP servers for NEX-managed internal adapters
without duplicating repository intelligence or GitHub App logic, and without
mounting Docker sockets or bundling headless browsers into agent-runtime.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.contracts import MCPServerConfig, MCPTransportType
from app.mcp.exceptions import MCPConnectionError
from app.mcp.servers.browser_adapter import build_browser_mcp_server
from app.mcp.servers.coding_workspace_adapter import (
    build_coding_workspace_mcp_server,
    build_coding_workspace_unscoped_schema_server,
)
from app.mcp.servers.database_adapter import build_database_mcp_server
from app.mcp.servers.docker_adapter import build_docker_mcp_server
from app.mcp.servers.filesystem_adapter import (
    build_filesystem_mcp_server,
    build_filesystem_unscoped_schema_server,
)
from app.mcp.servers.github_adapter import TokenRefresher, build_github_mcp_server
from app.mcp.workspace import (
    resolve_authorized_repository_workspace,
    resolve_explicit_workspace_within_root,
)


@dataclass(frozen=True)
class MCPBuiltinExecutionScope:
    """Authoritative user, run, and repository scope propagated to built-in adapters."""

    user_id: str | None = None
    repository_id: str | None = None
    repository_full_name: str = ""
    run_id: str | None = None
    token_refresher: TokenRefresher | None = None


def resolve_builtin_adapter_factory(
    config: MCPServerConfig,
    *,
    cfg: Settings | None = None,
    scope: MCPBuiltinExecutionScope | None = None,
) -> Callable[[], Any] | None:
    """Return an in-memory FastMCP factory callable for internal_adapter servers."""
    if config.transport != MCPTransportType.INTERNAL_ADAPTER:
        return None

    effective_cfg = cfg or global_settings
    adapter = (config.adapter_name or config.slug or "").strip().lower()
    bound_repo_id = (scope.repository_id if scope and scope.repository_id else None) or config.repository_id
    bound_full_name = (
        (scope.repository_full_name if scope and scope.repository_full_name else "")
        or config.repository_full_name
    )

    if adapter == "github":
        token = (
            config.credential.secret_value.get_secret_value()
            if config.credential.secret_value
            else None
        )
        require_scope = bool(scope is not None or config.is_builtin or bound_repo_id or bound_full_name)
        return lambda: build_github_mcp_server(
            cfg=effective_cfg,
            github_token=token,
            token_expires_at=config.credential.expires_at,
            token_refresher=scope.token_refresher if scope else None,
            bound_repository_id=bound_repo_id,
            bound_repository_full_name=bound_full_name,
            bound_run_id=scope.run_id if scope else None,
            bound_user_id=scope.user_id if scope else None,
            require_bound_scope=require_scope,
        )

    if adapter == "filesystem":
        if bound_repo_id:
            resolved_ws = resolve_authorized_repository_workspace(
                bound_repo_id,
                cfg=effective_cfg,
                require_exists=True,
            )
            return lambda: build_filesystem_mcp_server(workspace_root=resolved_ws)
        raw_wd = config.working_dir.strip()
        if raw_wd:
            resolved_explicit = resolve_explicit_workspace_within_root(
                raw_wd,
                cfg=effective_cfg,
                require_exists=True,
            )
            return lambda: build_filesystem_mcp_server(workspace_root=resolved_explicit)
        if config.is_builtin:
            return lambda: build_filesystem_unscoped_schema_server()
        raise MCPConnectionError(
            "Filesystem adapter requires an authorized repository workspace inside NEX_WORKSPACE_ROOT."
        )

    if adapter == "coding_workspace":
        if scope and scope.user_id and bound_repo_id and scope.run_id:
            return lambda: build_coding_workspace_mcp_server(
                cfg=effective_cfg,
                bound_user_id=scope.user_id,
                bound_repository_id=bound_repo_id,
                bound_run_id=scope.run_id,
                require_bound_scope=True,
            )
        if config.is_builtin:
            return lambda: build_coding_workspace_unscoped_schema_server()
        raise MCPConnectionError(
            "Coding workspace adapter requires authorized user_id, repository_id, and run_id."
        )

    if adapter == "database":
        return lambda: build_database_mcp_server(cfg=effective_cfg)

    if adapter == "docker":
        return lambda: build_docker_mcp_server(cfg=effective_cfg)

    if adapter == "browser":
        domains = list(config.allowed_domains or effective_cfg.mcp_browser_allowed_domains)
        return lambda: build_browser_mcp_server(cfg=effective_cfg, allowed_domains=domains)

    raise MCPConnectionError(f"Unknown built-in MCP adapter '{adapter}'.")


__all__ = [
    "MCPBuiltinExecutionScope",
    "build_browser_mcp_server",
    "build_coding_workspace_mcp_server",
    "build_coding_workspace_unscoped_schema_server",
    "build_database_mcp_server",
    "build_docker_mcp_server",
    "build_filesystem_mcp_server",
    "build_filesystem_unscoped_schema_server",
    "build_github_mcp_server",
    "resolve_builtin_adapter_factory",
]
