"""
NEX Agent Runtime — Internal MCP Control Plane Router (Step 16).

Mounted at `/api/v1/internal/mcp/` behind global `X-Internal-Service-Key`
authentication so Django coordinates server connection lifecycles, tool discovery,
health probes, and smoke tests without exposing external MCP servers to browsers.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from app.mcp.contracts import (
    MCPCredentialReference,
    MCPRiskLevel,
    MCPServerConfig,
    MCPTransportType,
)
from app.mcp.exceptions import MCPError
from app.mcp.manager import mcp_connection_manager
from app.mcp.registry import mcp_tool_registry
from app.mcp.security import scrub_secrets_from_text
from app.mcp.servers import resolve_builtin_adapter_factory
from fastapi import APIRouter, Path, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr

logger = logging.getLogger("agent_runtime.api.internal_mcp")

internal_mcp_router = APIRouter(prefix="/internal/mcp", tags=["Internal MCP"])


class RuntimeCredentialPayload(BaseModel):
    auth_type: str = "none"
    header_name: str = "Authorization"
    secret_value: str | None = None
    expires_at: datetime | None = None
    env_vars: dict[str, str] = Field(default_factory=dict)


class RuntimeServerConnectPayload(BaseModel):
    server_id: str = Field(..., min_length=1, max_length=128)
    slug: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)
    transport: MCPTransportType
    is_enabled: bool = True
    is_builtin: bool = False
    adapter_name: str = ""
    repository_id: str | None = None
    repository_full_name: str = ""
    endpoint_url: str = ""
    command: str = ""
    args: list[str] = Field(default_factory=list)
    working_dir: str = ""
    connect_timeout_seconds: float = 10.0
    tool_timeout_seconds: float = 30.0
    default_risk_level: MCPRiskLevel = MCPRiskLevel.READ
    allowed_domains: list[str] = Field(default_factory=list)
    credential: RuntimeCredentialPayload = Field(default_factory=RuntimeCredentialPayload)


def _to_server_config(payload: RuntimeServerConnectPayload) -> MCPServerConfig:
    return MCPServerConfig(
        server_id=payload.server_id,
        slug=payload.slug,
        name=payload.name,
        transport=payload.transport,
        is_enabled=payload.is_enabled,
        is_builtin=payload.is_builtin,
        adapter_name=payload.adapter_name,
        repository_id=payload.repository_id,
        repository_full_name=payload.repository_full_name,
        endpoint_url=payload.endpoint_url,
        command=payload.command,
        args=list(payload.args),
        working_dir=payload.working_dir,
        connect_timeout_seconds=payload.connect_timeout_seconds,
        tool_timeout_seconds=payload.tool_timeout_seconds,
        default_risk_level=payload.default_risk_level,
        allowed_domains=list(payload.allowed_domains),
        credential=MCPCredentialReference(
            auth_type=payload.credential.auth_type,
            header_name=payload.credential.header_name,
            secret_value=(
                SecretStr(payload.credential.secret_value)
                if payload.credential.secret_value
                else None
            ),
            expires_at=payload.credential.expires_at,
            env_vars={
                k: SecretStr(v)
                for k, v in payload.credential.env_vars.items()
                if k and v
            },
        ),
    )


def _discovery_to_dict(discovery: Any, summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "server_id": discovery.server_id,
        "server_slug": discovery.server_slug,
        "status": discovery.status.value,
        "capabilities": discovery.capabilities.model_dump(),
        "metadata_fingerprint": discovery.metadata_fingerprint,
        "tools": [
            {
                "name": t.name,
                "namespaced_name": t.namespaced_name,
                "description": t.description,
                "input_schema": t.input_schema,
                "schema_fingerprint": t.schema_fingerprint,
                "risk_level": t.risk_level.value,
                "requires_approval": t.requires_approval,
                "annotations": t.annotations,
            }
            for t in discovery.tools
        ],
        "resources": [r.model_dump() for r in discovery.resources],
        "prompts": [p.model_dump() for p in discovery.prompts],
        "registry_summary": summary,
    }


@internal_mcp_router.get("/status/", status_code=status.HTTP_200_OK)
@internal_mcp_router.get("/status", status_code=status.HTTP_200_OK, include_in_schema=False)
async def get_mcp_runtime_status() -> JSONResponse:
    """Return active runtime MCP connection & tool counts (zero secrets)."""
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "servers": mcp_connection_manager.list_server_statuses(),
            "registered_tools_count": len(mcp_tool_registry.list_tools(only_available=False)),
        },
    )


@internal_mcp_router.post("/servers/connect/", status_code=status.HTTP_200_OK)
@internal_mcp_router.post("/servers/connect", status_code=status.HTTP_200_OK, include_in_schema=False)
async def connect_mcp_server(payload: RuntimeServerConnectPayload) -> JSONResponse:
    """Connect to an MCP server, discover capabilities/tools, and register them."""
    cfg = _to_server_config(payload)
    factory = resolve_builtin_adapter_factory(cfg)
    await mcp_connection_manager.connect(
        cfg,
        in_memory_server_factory=factory,
        is_managed_builtin=(factory is not None),
    )
    discovery = await mcp_connection_manager.discover(cfg.server_id)
    summary = mcp_tool_registry.register_discovery(discovery)
    return JSONResponse(status_code=status.HTTP_200_OK, content=_discovery_to_dict(discovery, summary))


@internal_mcp_router.post("/servers/{server_id}/disconnect/", status_code=status.HTTP_200_OK)
@internal_mcp_router.post("/servers/{server_id}/disconnect", status_code=status.HTTP_200_OK, include_in_schema=False)
async def disconnect_mcp_server(server_id: str = Path(..., min_length=1, max_length=128)) -> JSONResponse:
    """Disconnect an MCP server and mark its tools unavailable."""
    await mcp_connection_manager.disconnect(server_id)
    mcp_tool_registry.mark_server_unavailable(server_id)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"server_id": server_id, "status": "disconnected"},
    )


@internal_mcp_router.post("/servers/{server_id}/refresh/", status_code=status.HTTP_200_OK)
@internal_mcp_router.post("/servers/{server_id}/refresh", status_code=status.HTTP_200_OK, include_in_schema=False)
async def refresh_mcp_server(server_id: str = Path(..., min_length=1, max_length=128)) -> JSONResponse:
    """Re-discover tools/capabilities for a registered MCP server."""
    discovery = await mcp_connection_manager.discover(server_id)
    summary = mcp_tool_registry.register_discovery(discovery)
    return JSONResponse(status_code=status.HTTP_200_OK, content=_discovery_to_dict(discovery, summary))


@internal_mcp_router.get("/servers/{server_id}/health/", status_code=status.HTTP_200_OK)
@internal_mcp_router.get("/servers/{server_id}/health", status_code=status.HTTP_200_OK, include_in_schema=False)
async def check_mcp_server_health(server_id: str = Path(..., min_length=1, max_length=128)) -> JSONResponse:
    """Ping an active MCP server connection and return health status."""
    health = await mcp_connection_manager.health_check(server_id)
    return JSONResponse(status_code=status.HTTP_200_OK, content=health)


@internal_mcp_router.post("/servers/test/", status_code=status.HTTP_200_OK)
@internal_mcp_router.post("/servers/test", status_code=status.HTTP_200_OK, include_in_schema=False)
async def test_mcp_server_connection(payload: RuntimeServerConnectPayload) -> JSONResponse:
    """Smoke-test connectivity & tool discovery cleanly without mutating live registry."""
    cfg = _to_server_config(payload)
    temp_mgr = type(mcp_connection_manager)()
    try:
        factory = resolve_builtin_adapter_factory(cfg)
        await temp_mgr.connect(cfg, in_memory_server_factory=factory)
        discovery = await temp_mgr.discover(cfg.server_id)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "ok": True,
                "server_id": cfg.server_id,
                "slug": cfg.slug,
                "capabilities": discovery.capabilities.model_dump(),
                "tool_count": len(discovery.tools),
                "tools": [t.name for t in discovery.tools],
            },
        )
    except MCPError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "ok": False,
                "code": exc.code,
                "error": scrub_secrets_from_text(exc.message),
            },
        )
    finally:
        await temp_mgr.shutdown()
