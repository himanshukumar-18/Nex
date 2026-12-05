"""
NEX Agent Runtime — MCP Core Data Contracts & Schemas (Step 16).

Defines strict Pydantic v2 contracts for:
  - Transport configurations (Streamable HTTP, controlled STDIO, internal adapter)
  - Credential references (SecretStr isolation, never serialized publicly)
  - Discovered server capabilities, tools, resources, and prompts
  - Policy authorization context and decisions
  - Tool call requests and bounded structured results
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, SecretStr, field_validator


class MCPTransportType(StrEnum):
    """Supported official MCP transport mechanisms."""

    STREAMABLE_HTTP = "streamable_http"
    STDIO = "stdio"
    INTERNAL_ADAPTER = "internal_adapter"


class MCPServerStatus(StrEnum):
    """Operational connection states for an MCP server."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DEGRADED = "degraded"
    ERROR = "error"
    DISABLED = "disabled"


class MCPRiskLevel(StrEnum):
    """Security risk classifications for MCP operations."""

    READ = "read"
    WRITE = "write"
    SENSITIVE = "sensitive"


class MCPAccessLevel(StrEnum):
    """Permission tiers matching NEX least-privilege defaults."""

    DENY = "deny"
    READ = "read"
    WRITE = "write"
    ADMIN = "admin"


class MCPCredentialReference(BaseModel):
    """Runtime credential descriptor resolved strictly at connection time."""

    auth_type: str = Field(
        default="none",
        description="none | bearer | custom_header | github_app",
    )
    header_name: str = Field(default="Authorization", max_length=128)
    secret_value: SecretStr | None = Field(
        default=None,
        description="Ephemeral secret value fetched internally; never logged or stored in checkpoints.",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="Optional expiration timestamp for short-lived installation credentials.",
    )
    env_vars: dict[str, SecretStr] = Field(
        default_factory=dict,
        description="Explicitly allowed environment overrides for STDIO subprocesses.",
    )


class MCPServerConfig(BaseModel):
    """Validated runtime configuration for connecting to an MCP server."""

    server_id: str = Field(..., min_length=1, max_length=128)
    slug: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(..., min_length=1, max_length=128)
    transport: MCPTransportType
    is_enabled: bool = True
    is_builtin: bool = False
    adapter_name: str = Field(default="", max_length=64)
    repository_id: str | None = Field(default=None, max_length=128)
    repository_full_name: str = Field(default="", max_length=256)

    # Streamable HTTP fields
    endpoint_url: str = Field(default="", max_length=2048)

    # STDIO fields (strictly static executable + args; never shell strings)
    command: str = Field(default="", max_length=256)
    args: list[str] = Field(default_factory=list, max_length=32)
    working_dir: str = Field(default="", max_length=1024)

    # Operational limits & policy
    connect_timeout_seconds: float = Field(default=10.0, gt=0, le=120.0)
    tool_timeout_seconds: float = Field(default=30.0, gt=0, le=300.0)
    default_risk_level: MCPRiskLevel = MCPRiskLevel.READ
    allowed_domains: list[str] = Field(default_factory=list)
    credential: MCPCredentialReference = Field(default_factory=MCPCredentialReference)

    @field_validator("slug", mode="before")
    @classmethod
    def normalize_slug(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip().lower()
        return v


class MCPServerCapabilitiesSummary(BaseModel):
    """Capabilities negotiated during MCP session initialization."""

    protocol_version: str = ""
    server_name: str = ""
    server_version: str = ""
    supports_tools: bool = False
    supports_resources: bool = False
    supports_prompts: bool = False
    supports_logging: bool = False


class MCPToolDefinition(BaseModel):
    """Normalized metadata for a single discovered MCP tool (treated as untrusted data)."""

    namespaced_name: str = Field(..., min_length=1, max_length=255)
    server_id: str = Field(..., min_length=1, max_length=128)
    server_slug: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=128)
    description: str = Field(default="", max_length=4096)
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    risk_level: MCPRiskLevel = MCPRiskLevel.READ
    is_enabled: bool = True
    is_available: bool = True
    requires_approval: bool = False
    schema_fingerprint: str = Field(default="", max_length=64)
    discovered_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    annotations: dict[str, Any] = Field(default_factory=dict)


class MCPResourceDefinition(BaseModel):
    """Normalized metadata for a discovered MCP resource."""

    server_id: str
    uri: str
    name: str = ""
    description: str = ""
    mime_type: str = ""


class MCPPromptDefinition(BaseModel):
    """Normalized metadata for a discovered MCP prompt template."""

    server_id: str
    name: str
    description: str = ""
    arguments: list[dict[str, Any]] = Field(default_factory=list)


class MCPDiscoveryResult(BaseModel):
    """Complete capability and catalog snapshot discovered from an MCP server."""

    server_id: str
    server_slug: str
    status: MCPServerStatus = MCPServerStatus.CONNECTED
    capabilities: MCPServerCapabilitiesSummary = Field(default_factory=MCPServerCapabilitiesSummary)
    tools: list[MCPToolDefinition] = Field(default_factory=list)
    resources: list[MCPResourceDefinition] = Field(default_factory=list)
    prompts: list[MCPPromptDefinition] = Field(default_factory=list)
    metadata_fingerprint: str = ""
    discovered_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class MCPPolicyContext(BaseModel):
    """Authoritative execution identity and scope evaluated before every MCP tool call."""

    user_id: str = Field(..., min_length=1, max_length=128)
    user_role: str = Field(default="member", max_length=32)
    repository_id: str | None = Field(default=None, max_length=128)
    workspace_root: str | None = Field(default=None, max_length=1024)
    run_id: str | None = Field(default=None, max_length=128)
    command: str = Field(default="", max_length=32)
    correlation_id: str = Field(default="", max_length=64)
    approval_id: str | None = Field(default=None, max_length=128)


class MCPPolicyDecision(BaseModel):
    """Result returned by policy evaluation."""

    allowed: bool
    requires_approval: bool = False
    approval_status: str = Field(default="not_required")
    approval_id: str | None = None
    reason: str = ""
    effective_access_level: MCPAccessLevel = MCPAccessLevel.READ
    risk_level: MCPRiskLevel = MCPRiskLevel.READ


class MCPToolCallRequest(BaseModel):
    """Validated request to invoke an MCP tool inside a bounded run context."""

    namespaced_name: str = Field(..., min_length=1, max_length=255)
    arguments: dict[str, Any] = Field(default_factory=dict)
    policy_context: MCPPolicyContext
    timeout_seconds: float | None = Field(default=None, gt=0, le=300.0)


class MCPToolCallResult(BaseModel):
    """Structured, prompt-injection-hardened result of an MCP tool execution."""

    execution_id: str
    server_id: str
    server_slug: str
    tool_name: str
    namespaced_name: str
    success: bool
    is_error: bool = False
    status: str = "succeeded"
    error_category: str | None = None
    error_message: str | None = None
    content_blocks: list[dict[str, Any]] = Field(default_factory=list)
    structured_content: dict[str, Any] | None = None
    untrusted_formatted_text: str = ""
    truncated: bool = False
    response_bytes: int = 0
    duration_ms: float = 0.0
    correlation_id: str = ""
