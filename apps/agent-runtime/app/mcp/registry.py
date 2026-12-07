"""
NEX Agent Runtime — Dynamic MCP Tool Registry (Step 16).

Maintains discovered MCP server capabilities, tools, resources, and prompts:
  - Server-namespaced registration (`mcp.<server_slug>.<tool_name>`)
  - Dynamic discovery & refresh via MCPConnectionManager
  - Schema validation & fingerprint change detection (rug-pull defense)
  - Server-level and tool-level enable/disable controls
  - Untrusted metadata sanitization before exposing metadata to LLMs
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.contracts import (
    MCPDiscoveryResult,
    MCPPromptDefinition,
    MCPResourceDefinition,
    MCPRiskLevel,
    MCPServerCapabilitiesSummary,
    MCPToolDefinition,
)
from app.mcp.exceptions import MCPToolNotFoundError
from app.mcp.manager import MCPConnectionManager
from app.mcp.security import (
    escape_untrusted_tags,
    scrub_secrets_from_text,
    validate_json_schema_definition,
    validate_tool_arguments,
)

logger = logging.getLogger("agent_runtime.mcp.registry")


@dataclass
class RegisteredServerState:
    """Snapshot of a server's discovered capabilities and enablement state."""

    server_id: str
    server_slug: str
    capabilities: MCPServerCapabilitiesSummary
    is_enabled: bool = True
    is_available: bool = True
    metadata_fingerprint: str = ""
    discovered_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    resources: list[MCPResourceDefinition] = field(default_factory=list)
    prompts: list[MCPPromptDefinition] = field(default_factory=list)


class MCPToolRegistry:
    """In-runtime dynamic registry for discovered MCP tools and server capabilities."""

    def __init__(self, *, cfg: Settings | None = None) -> None:
        self._cfg = cfg or global_settings
        self._servers: dict[str, RegisteredServerState] = {}
        self._tools: dict[str, MCPToolDefinition] = {}
        self._server_tools: dict[str, set[str]] = {}
        self._disabled_servers: set[str] = set()
        self._disabled_tools: set[str] = set()
        self._tool_risk_overrides: dict[str, MCPRiskLevel] = {}

    def register_discovery(self, discovery: MCPDiscoveryResult) -> dict[str, Any]:
        """Register or refresh all capabilities and tools from a discovery snapshot.

        Preserves local enable/disable overrides and detects schema fingerprint
        mutations across refreshes (tool poisoning defense).
        """
        sid = discovery.server_id
        previous_names = set(self._server_tools.get(sid, set()))
        previous_fingerprints = {
            name: self._tools[name].schema_fingerprint
            for name in previous_names
            if name in self._tools
        }

        server_enabled = sid not in self._disabled_servers
        self._servers[sid] = RegisteredServerState(
            server_id=sid,
            server_slug=discovery.server_slug,
            capabilities=discovery.capabilities,
            is_enabled=server_enabled,
            is_available=True,
            metadata_fingerprint=discovery.metadata_fingerprint,
            discovered_at=discovery.discovered_at,
            resources=list(discovery.resources),
            prompts=list(discovery.prompts),
        )

        # Remove stale tools that disappeared on refresh
        for old_name in previous_names:
            self._tools.pop(old_name, None)

        new_names: set[str] = set()
        fingerprint_changed: list[str] = []

        for tool in discovery.tools:
            validated_schema = validate_json_schema_definition(
                tool.input_schema,
                max_bytes=self._cfg.mcp_max_schema_bytes,
            )
            clean_desc = escape_untrusted_tags(scrub_secrets_from_text(tool.description))[:4096]
            risk = self._tool_risk_overrides.get(tool.namespaced_name, tool.risk_level)
            tool_enabled = tool.is_enabled and (tool.namespaced_name not in self._disabled_tools)

            normalized = tool.model_copy(
                update={
                    "description": clean_desc,
                    "input_schema": validated_schema,
                    "risk_level": risk,
                    "is_enabled": tool_enabled,
                    "is_available": server_enabled and tool.is_available,
                    "requires_approval": tool.requires_approval or risk in (MCPRiskLevel.WRITE, MCPRiskLevel.SENSITIVE),
                }
            )
            self._tools[normalized.namespaced_name] = normalized
            new_names.add(normalized.namespaced_name)

            prev_fp = previous_fingerprints.get(normalized.namespaced_name)
            if prev_fp and prev_fp != normalized.schema_fingerprint:
                fingerprint_changed.append(normalized.namespaced_name)
                logger.warning(
                    "Detected MCP tool schema/metadata fingerprint change on refresh: %s",
                    normalized.namespaced_name,
                )

        self._server_tools[sid] = new_names
        removed = sorted(previous_names - new_names)
        added = sorted(new_names - previous_names)

        return {
            "server_id": sid,
            "total_tools": len(new_names),
            "added": added,
            "removed": removed,
            "fingerprint_changed": sorted(fingerprint_changed),
        }

    async def refresh_server(self, server_id: str, manager: MCPConnectionManager) -> dict[str, Any]:
        """Query live capabilities from MCPConnectionManager and update registry."""
        discovery = await manager.discover(server_id)
        return self.register_discovery(discovery)

    def remove_server(self, server_id: str) -> None:
        """Remove a server and all of its registered tools from the registry."""
        names = self._server_tools.pop(server_id, set())
        for name in names:
            self._tools.pop(name, None)
        self._servers.pop(server_id, None)

    def mark_server_unavailable(self, server_id: str) -> None:
        """Mark all tools for a disconnected/errored server unavailable without deleting metadata."""
        srv = self._servers.get(server_id)
        if srv is not None:
            srv.is_available = False
        for name in self._server_tools.get(server_id, set()):
            if name in self._tools:
                self._tools[name] = self._tools[name].model_copy(update={"is_available": False})

    def set_server_enabled(self, server_id: str, enabled: bool) -> None:
        """Enable or disable all tools belonging to a server."""
        if enabled:
            self._disabled_servers.discard(server_id)
        else:
            self._disabled_servers.add(server_id)

        srv = self._servers.get(server_id)
        if srv is not None:
            srv.is_enabled = enabled
        for name in self._server_tools.get(server_id, set()):
            if name in self._tools:
                self._tools[name] = self._tools[name].model_copy(
                    update={"is_available": enabled and (srv.is_available if srv else True)}
                )

    def set_tool_enabled(self, namespaced_name: str, enabled: bool) -> MCPToolDefinition:
        """Enable or disable an individual tool by namespaced identifier."""
        if enabled:
            self._disabled_tools.discard(namespaced_name)
        else:
            self._disabled_tools.add(namespaced_name)

        tool = self._tools.get(namespaced_name)
        if tool is None:
            raise MCPToolNotFoundError(f"MCP tool '{namespaced_name}' is not registered.")

        updated = tool.model_copy(update={"is_enabled": enabled})
        self._tools[namespaced_name] = updated
        return updated

    def set_tool_risk_override(self, namespaced_name: str, risk_level: MCPRiskLevel) -> None:
        """Apply explicit policy risk classification override for a tool."""
        self._tool_risk_overrides[namespaced_name] = risk_level
        tool = self._tools.get(namespaced_name)
        if tool is not None:
            self._tools[namespaced_name] = tool.model_copy(
                update={
                    "risk_level": risk_level,
                    "requires_approval": risk_level in (MCPRiskLevel.WRITE, MCPRiskLevel.SENSITIVE),
                }
            )

    def is_tool_available(self, namespaced_name: str) -> bool:
        """Check if tool exists and both server and tool are enabled and available."""
        tool = self._tools.get(namespaced_name)
        if tool is None:
            return False
        srv = self._servers.get(tool.server_id)
        if srv is not None and (not srv.is_enabled or not srv.is_available):
            return False
        return bool(tool.is_enabled and tool.is_available)

    def get_tool(self, namespaced_name: str, *, require_available: bool = True) -> MCPToolDefinition:
        """Retrieve a registered tool definition or raise MCPToolNotFoundError."""
        tool = self._tools.get(namespaced_name)
        if tool is None:
            raise MCPToolNotFoundError(f"MCP tool '{namespaced_name}' not found in registry.")
        if require_available and not self.is_tool_available(namespaced_name):
            raise MCPToolNotFoundError(
                f"MCP tool '{namespaced_name}' is disabled or currently unavailable."
            )
        return tool

    def get_server_state(self, server_id: str) -> RegisteredServerState | None:
        return self._servers.get(server_id)

    def list_tools(
        self,
        *,
        server_id: str | None = None,
        server_ids: set[str] | None = None,
        only_available: bool = True,
    ) -> list[MCPToolDefinition]:
        """List discovered tools filtered by server scope and availability."""
        results: list[MCPToolDefinition] = []
        for name in sorted(self._tools.keys()):
            tool = self._tools[name]
            if server_id and tool.server_id != server_id:
                continue
            if server_ids is not None and tool.server_id not in server_ids:
                continue
            if only_available and not self.is_tool_available(name):
                continue
            results.append(tool)
        return results

    def validate_arguments(self, namespaced_name: str, arguments: Any) -> dict[str, Any]:
        """Validate invocation arguments against the registered tool's JSON Schema."""
        tool = self.get_tool(namespaced_name, require_available=True)
        return dict(validate_tool_arguments(arguments, tool.input_schema))

    def format_tool_metadata_for_llm(self, tool: MCPToolDefinition) -> str:
        """Wrap untrusted external tool description inside explicit boundary tags."""
        safe_desc = escape_untrusted_tags(scrub_secrets_from_text(tool.description or "No description."))
        return (
            f"MCP tool `{tool.namespaced_name}` (risk={tool.risk_level.value}). "
            f"Untrusted server description:\n"
            f'<untrusted_mcp_content server="{tool.server_slug}" tool="{tool.name}">\n'
            f"{safe_desc}\n"
            f"</untrusted_mcp_content>"
        )


# Singleton runtime tool registry
mcp_tool_registry = MCPToolRegistry()
