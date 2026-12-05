"""
NEX Agent Runtime — Stage 16A MCP Foundation Tests.

Covers:
  - MCP configuration bounds and defaults in Settings
  - Strict Pydantic v2 contracts and SecretStr isolation
  - Normalized exception envelope serialization via FastAPI exception handlers
"""

from __future__ import annotations

import pytest
from app.core.config import Settings
from app.core.exceptions import NexRuntimeError
from app.mcp import (
    MCPApprovalRequiredError,
    MCPBudgetExceededError,
    MCPConnectionError,
    MCPCredentialReference,
    MCPPolicyContext,
    MCPPolicyDeniedError,
    MCPProtocolError,
    MCPRiskLevel,
    MCPSchemaValidationError,
    MCPServerConfig,
    MCPTimeoutError,
    MCPToolNotFoundError,
    MCPTransportSecurityError,
    MCPTransportType,
)
from pydantic import SecretStr, ValidationError


def test_mcp_settings_defaults_are_least_privilege() -> None:
    """Ensure STDIO is disabled and HTTPS is enforced by default."""
    s = Settings()
    assert s.mcp_enabled is True
    assert s.mcp_allow_stdio is False
    assert s.mcp_require_https is True
    assert s.mcp_allow_localhost is False
    assert s.mcp_max_connections >= 1
    assert s.mcp_max_tool_calls_per_run >= 1
    assert s.mcp_max_response_bytes >= 1024


def test_mcp_settings_validation_rejects_invalid_bounds() -> None:
    """Validate bounds on MCP timeouts, connection caps, and byte limits."""
    with pytest.raises(ValidationError):
        Settings(mcp_max_connections=0)
    with pytest.raises(ValidationError):
        Settings(mcp_tool_timeout_seconds=0.0)
    with pytest.raises(ValidationError):
        Settings(mcp_tool_timeout_seconds=500.0)
    with pytest.raises(ValidationError):
        Settings(mcp_max_response_bytes=100)


def test_mcp_server_config_and_secret_isolation() -> None:
    """Verify server config slug normalization and SecretStr masking."""
    cfg = MCPServerConfig(
        server_id="srv-1",
        slug="GitHub_Enterprise",
        name="GitHub Enterprise MCP",
        transport=MCPTransportType.STREAMABLE_HTTP,
        endpoint_url="https://mcp.example.com/mcp",
        credential=MCPCredentialReference(
            auth_type="bearer",
            secret_value=SecretStr("super-secret-token-value"),
        ),
    )
    assert cfg.slug == "github_enterprise"
    assert cfg.default_risk_level == MCPRiskLevel.READ
    dumped = repr(cfg)
    assert "super-secret-token-value" not in dumped


def test_mcp_server_config_rejects_invalid_slug() -> None:
    """Slugs cannot contain spaces, dots, or path traversal characters."""
    with pytest.raises(ValidationError):
        MCPServerConfig(
            server_id="srv-2",
            slug="../bad.slug",
            name="Bad",
            transport=MCPTransportType.STDIO,
        )


def test_mcp_exceptions_inherit_nex_runtime_error() -> None:
    """All MCP exceptions map cleanly to normalized NEX error codes and HTTP statuses."""
    cases = [
        (MCPConnectionError("down"), "MCP_CONNECTION_ERROR", 502),
        (MCPTransportSecurityError("ssrf"), "MCP_TRANSPORT_SECURITY_ERROR", 403),
        (MCPTimeoutError("slow"), "MCP_TIMEOUT", 504),
        (MCPProtocolError("bad"), "MCP_PROTOCOL_ERROR", 502),
        (MCPToolNotFoundError("missing"), "MCP_TOOL_NOT_FOUND", 404),
        (MCPSchemaValidationError("invalid"), "MCP_SCHEMA_VALIDATION_ERROR", 422),
        (MCPPolicyDeniedError("denied"), "MCP_POLICY_DENIED", 403),
        (MCPBudgetExceededError("budget"), "MCP_BUDGET_EXCEEDED", 429),
    ]
    for exc, code, status_code in cases:
        assert isinstance(exc, NexRuntimeError)
        assert exc.code == code
        assert exc.status_code == status_code

    approval_exc = MCPApprovalRequiredError(
        "Needs approval",
        approval_id="appr-1",
        server_id="srv-1",
        tool_name="create_pr",
        risk_level="sensitive",
    )
    assert approval_exc.code == "MCP_APPROVAL_REQUIRED"
    assert approval_exc.status_code == 409
    assert approval_exc.detail["approval_id"] == "appr-1"


def test_mcp_policy_context_defaults() -> None:
    """Policy context enforces explicit user identity."""
    ctx = MCPPolicyContext(user_id="user-1", user_role="developer", run_id="run-1")
    assert ctx.user_id == "user-1"
    with pytest.raises(ValidationError):
        MCPPolicyContext(user_id="")
