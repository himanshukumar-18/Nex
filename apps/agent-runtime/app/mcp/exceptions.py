"""
NEX Agent Runtime — MCP Platform Exceptions (Step 16).

Normalized domain exceptions for Model Context Protocol operations.
All exceptions inherit from NexRuntimeError so FastAPI's centralized
exception handlers produce consistent JSON error envelopes without leaking
internal credentials, tokens, or stack traces.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import NexRuntimeError


class MCPError(NexRuntimeError):
    """Base domain exception for all MCP client, transport, registry, and policy errors."""

    def __init__(
        self,
        message: str,
        code: str = "MCP_ERROR",
        status_code: int = 500,
        detail: Any = None,
        error_category: str = "internal",
    ) -> None:
        super().__init__(
            message=message,
            code=code,
            status_code=status_code,
            detail=detail,
        )
        self.error_category = error_category


class MCPConnectionError(MCPError):
    """Raised when connecting to or communicating with an MCP server fails."""

    def __init__(
        self,
        message: str = "Failed to connect to MCP server.",
        detail: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="MCP_CONNECTION_ERROR",
            status_code=502,
            detail=detail,
            error_category="connection",
        )


class MCPTransportSecurityError(MCPError):
    """Raised when a transport configuration or destination violates SSRF or isolation policy."""

    def __init__(
        self,
        message: str = "MCP transport rejected by security policy.",
        detail: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="MCP_TRANSPORT_SECURITY_ERROR",
            status_code=403,
            detail=detail,
            error_category="security",
        )


class MCPTimeoutError(MCPError):
    """Raised when MCP handshake, discovery, or tool execution exceeds its timeout."""

    def __init__(
        self,
        message: str = "MCP operation timed out.",
        detail: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="MCP_TIMEOUT",
            status_code=504,
            detail=detail,
            error_category="timeout",
        )


class MCPProtocolError(MCPError):
    """Raised when an MCP server returns malformed protocol data or violates MCP contract."""

    def __init__(
        self,
        message: str = "MCP server returned a protocol error.",
        detail: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="MCP_PROTOCOL_ERROR",
            status_code=502,
            detail=detail,
            error_category="protocol",
        )


class MCPToolNotFoundError(MCPError):
    """Raised when a requested MCP tool or server does not exist or is unavailable."""

    def __init__(
        self,
        message: str = "Requested MCP tool was not found or is unavailable.",
        detail: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="MCP_TOOL_NOT_FOUND",
            status_code=404,
            detail=detail,
            error_category="not_found",
        )


class MCPSchemaValidationError(MCPError):
    """Raised when tool arguments or discovered JSON schemas fail validation."""

    def __init__(
        self,
        message: str = "MCP tool arguments failed schema validation.",
        detail: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="MCP_SCHEMA_VALIDATION_ERROR",
            status_code=422,
            detail=detail,
            error_category="validation",
        )


class MCPPolicyDeniedError(MCPError):
    """Raised when centralized policy denies access to an MCP server, tool, or resource."""

    def __init__(
        self,
        message: str = "MCP operation denied by security policy.",
        detail: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="MCP_POLICY_DENIED",
            status_code=403,
            detail=detail,
            error_category="policy_denied",
        )


class MCPApprovalRequiredError(MCPError):
    """Raised when an MCP tool call requires explicit human approval before execution."""

    def __init__(
        self,
        message: str = "Human approval is required before executing this MCP tool.",
        *,
        approval_id: str | None = None,
        server_id: str = "",
        tool_name: str = "",
        risk_level: str = "sensitive",
        detail: Any = None,
    ) -> None:
        merged_detail = dict(detail) if isinstance(detail, dict) else {}
        if approval_id:
            merged_detail["approval_id"] = approval_id
        if server_id:
            merged_detail["server_id"] = server_id
        if tool_name:
            merged_detail["tool_name"] = tool_name
        merged_detail["risk_level"] = risk_level
        super().__init__(
            message=message,
            code="MCP_APPROVAL_REQUIRED",
            status_code=409,
            detail=merged_detail,
            error_category="approval_required",
        )
        self.approval_id = approval_id
        self.server_id = server_id
        self.tool_name = tool_name
        self.risk_level = risk_level


class MCPBudgetExceededError(MCPError):
    """Raised when an AgentRun exceeds its configured MCP tool-call or failure budget."""

    def __init__(
        self,
        message: str = "MCP execution budget exceeded for this run.",
        detail: Any = None,
    ) -> None:
        super().__init__(
            message=message,
            code="MCP_BUDGET_EXCEEDED",
            status_code=429,
            detail=detail,
            error_category="budget_exceeded",
        )
