"""
NEX Agent Runtime — MCP Connection Manager (Step 16).

Manages server connection lifecycle, bounded concurrent connection limits,
health checks, failure isolation, reconnection, and graceful runtime shutdown.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import httpx
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.client import NexMCPClient
from app.mcp.contracts import (
    MCPDiscoveryResult,
    MCPServerCapabilitiesSummary,
    MCPServerConfig,
    MCPServerStatus,
    MCPToolCallResult,
)
from app.mcp.exceptions import MCPConnectionError

logger = logging.getLogger("agent_runtime.mcp.manager")


class MCPConnectionManager:
    """Centralized lifecycle manager for active MCP client sessions."""

    def __init__(self, *, cfg: Settings | None = None) -> None:
        self._cfg = cfg or global_settings
        self._configs: dict[str, MCPServerConfig] = {}
        self._clients: dict[str, NexMCPClient] = {}
        self._http_transports: dict[str, httpx.AsyncBaseTransport] = {}
        self._internal_factories: dict[str, Callable[[], Any]] = {}
        self._managed_builtin_servers: set[str] = set()
        self._lock = asyncio.Lock()

    def register_server(
        self,
        config: MCPServerConfig,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
        in_memory_server_factory: Callable[[], Any] | None = None,
        is_managed_builtin: bool = False,
    ) -> None:
        """Register or update an MCP server configuration."""
        self._configs[config.server_id] = config
        if http_transport is not None:
            self._http_transports[config.server_id] = http_transport
        if in_memory_server_factory is not None:
            self._internal_factories[config.server_id] = in_memory_server_factory
        if is_managed_builtin:
            self._managed_builtin_servers.add(config.server_id)
        client = self._clients.get(config.server_id)
        if client is not None:
            client.update_live_credentials(config)

    def is_managed_builtin(self, server_id: str) -> bool:
        """Return True if server_id was connected via NEX built-in adapter factory."""
        return server_id in self._managed_builtin_servers

    def get_config(self, server_id: str) -> MCPServerConfig | None:
        return self._configs.get(server_id)

    def list_server_statuses(self) -> list[dict[str, Any]]:
        """Return non-sensitive connection status snapshots for registered servers."""
        statuses: list[dict[str, Any]] = []
        for sid, cfg in self._configs.items():
            client = self._clients.get(sid)
            statuses.append(
                {
                    "server_id": sid,
                    "slug": cfg.slug,
                    "name": cfg.name,
                    "transport": cfg.transport.value,
                    "is_enabled": cfg.is_enabled,
                    "status": client.status.value if client else (
                        MCPServerStatus.DISABLED.value if not cfg.is_enabled else MCPServerStatus.DISCONNECTED.value
                    ),
                    "connected": client.is_connected if client else False,
                    "last_error": client.last_error if client else None,
                }
            )
        return statuses

    async def connect(
        self,
        config: MCPServerConfig | None = None,
        *,
        server_id: str | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        in_memory_server_factory: Callable[[], Any] | None = None,
        is_managed_builtin: bool = False,
    ) -> MCPServerCapabilitiesSummary:
        """Connect to a registered or supplied MCP server respecting max_connections."""
        if config is not None:
            self.register_server(
                config,
                http_transport=http_transport,
                in_memory_server_factory=in_memory_server_factory,
                is_managed_builtin=is_managed_builtin,
            )
            target_id = config.server_id
            target_cfg = config
        elif server_id is not None:
            found = self._configs.get(server_id)
            if not found:
                raise MCPConnectionError(f"MCP server '{server_id}' is not registered.")
            target_id = server_id
            target_cfg = found
        else:
            raise MCPConnectionError("Either config or server_id must be provided.")

        if not self._cfg.mcp_enabled:
            raise MCPConnectionError("MCP subsystem is disabled by runtime configuration.")

        async with self._lock:
            existing = self._clients.get(target_id)
            if existing and existing.is_connected:
                return await existing.connect()

            active_count = sum(1 for c in self._clients.values() if c.is_connected)
            if active_count >= self._cfg.mcp_max_connections:
                raise MCPConnectionError(
                    f"Maximum concurrent MCP connections ({self._cfg.mcp_max_connections}) reached."
                )

            client = NexMCPClient(
                target_cfg,
                cfg=self._cfg,
                http_transport=http_transport or self._http_transports.get(target_id),
                in_memory_server_factory=in_memory_server_factory or self._internal_factories.get(target_id),
            )
            self._clients[target_id] = client

        return await client.connect()

    async def disconnect(self, server_id: str) -> None:
        """Disconnect and clean up a specific MCP server session."""
        async with self._lock:
            client = self._clients.get(server_id)
        if client is not None:
            await client.close()

    async def unregister_server(self, server_id: str) -> None:
        """Disconnect and remove an MCP server configuration."""
        await self.disconnect(server_id)
        async with self._lock:
            self._clients.pop(server_id, None)
            self._configs.pop(server_id, None)
            self._http_transports.pop(server_id, None)
            self._internal_factories.pop(server_id, None)
            self._managed_builtin_servers.discard(server_id)

    async def ensure_connected(self, server_id: str) -> NexMCPClient:
        """Return an active connected client or attempt bounded reconnection."""
        client = self._clients.get(server_id)
        if client and client.is_connected:
            return client
        await self.connect(server_id=server_id)
        client = self._clients.get(server_id)
        if not client or not client.is_connected:
            raise MCPConnectionError(f"Unable to establish active session for MCP server '{server_id}'.")
        return client

    async def health_check(self, server_id: str) -> dict[str, Any]:
        """Run an MCP ping health check on the specified server."""
        client = self._clients.get(server_id)
        if not client or not client.is_connected:
            return {"server_id": server_id, "healthy": False, "status": MCPServerStatus.DISCONNECTED.value}
        try:
            ok = await client.ping()
            return {"server_id": server_id, "healthy": ok, "status": client.status.value}
        except Exception as exc:
            return {
                "server_id": server_id,
                "healthy": False,
                "status": client.status.value,
                "error": str(exc),
            }

    async def discover(self, server_id: str) -> MCPDiscoveryResult:
        """Ensure server connection and discover tools, resources, and prompts."""
        client = await self.ensure_connected(server_id)
        return await client.discover()

    async def call_tool(
        self,
        *,
        server_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        correlation_id: str = "",
    ) -> MCPToolCallResult:
        """Execute a tool on a connected MCP server (isolated per server)."""
        client = await self.ensure_connected(server_id)
        return await client.call_tool(
            tool_name=tool_name,
            arguments=arguments,
            timeout_seconds=timeout_seconds,
            correlation_id=correlation_id,
        )

    async def read_resource(self, *, server_id: str, uri: str) -> dict[str, Any]:
        """Read a resource from a connected MCP server."""
        client = await self.ensure_connected(server_id)
        return dict(await client.read_resource(uri))

    async def shutdown(self) -> None:
        """Gracefully close all active MCP sessions during runtime shutdown."""
        async with self._lock:
            clients = list(self._clients.values())
        if not clients:
            return
        logger.info("Shutting down %d active MCP client session(s)", len(clients))
        await asyncio.gather(*(c.close() for c in clients), return_exceptions=True)


# Singleton runtime connection manager
mcp_connection_manager = MCPConnectionManager()
