"""Tests for FastAPI MCPPolicyEngine: budgets, approvals, isolation & real FastMCP execution."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.agents import events
from app.core.config import Settings
from app.mcp.contracts import (
    MCPPolicyContext,
    MCPServerConfig,
    MCPToolCallRequest,
    MCPTransportType,
)
from app.mcp.exceptions import (
    MCPApprovalRequiredError,
    MCPBudgetExceededError,
    MCPPolicyDeniedError,
    MCPSchemaValidationError,
    MCPTimeoutError,
)
from app.mcp.manager import MCPConnectionManager
from app.mcp.policy import MCPPolicyEngine
from app.mcp.registry import MCPToolRegistry
from mcp.server.fastmcp import FastMCP


class _RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def emit(self, **kwargs: Any) -> bool:
        self.events.append(kwargs)
        return True


def _build_local_fastmcp() -> FastMCP:
    mcp_srv = FastMCP("policy-test-server")

    @mcp_srv.tool()
    def echo_safe(message: str) -> str:
        """Echo message cleanly."""
        return f"ECHO:{message}"

    @mcp_srv.tool()
    def delete_branch(branch: str) -> str:
        """Sensitive operation."""
        return f"DELETED:{branch}"

    return mcp_srv


async def _setup_connected_stack(
    *,
    cfg: Settings | None = None,
    authorizer: Any = None,
    recorder: Any = None,
    backend_transport: httpx.AsyncBaseTransport | None = None,
    max_identical_calls_per_run: int = 3,
) -> tuple[MCPPolicyEngine, MCPToolRegistry, MCPConnectionManager, _RecordingPublisher, list[dict[str, Any]]]:
    effective_cfg = cfg or Settings(mcp_max_tool_calls_per_run=5, mcp_max_consecutive_failures=2)
    manager = MCPConnectionManager(cfg=effective_cfg)
    registry = MCPToolRegistry(cfg=effective_cfg)
    publisher = _RecordingPublisher()
    recorded: list[dict[str, Any]] = []

    async def _default_recorder(payload: dict[str, Any]) -> None:
        recorded.append(payload)

    srv_id = "11111111-1111-1111-1111-111111111111"
    config = MCPServerConfig(
        server_id=srv_id,
        slug="local",
        name="Local Policy Test MCP",
        transport=MCPTransportType.INTERNAL_ADAPTER,
        adapter_name="test_memory",
        tool_timeout_seconds=2.0,
    )
    await manager.connect(config, in_memory_server_factory=_build_local_fastmcp)
    discovery = await manager.discover(srv_id)
    registry.register_discovery(discovery)

    engine = MCPPolicyEngine(
        cfg=effective_cfg,
        registry=registry,
        manager=manager,
        event_publisher=publisher,  # type: ignore[arg-type]
        authorizer=authorizer,
        execution_recorder=recorder or _default_recorder,
        backend_transport=backend_transport,
        max_identical_calls_per_run=max_identical_calls_per_run,
    )
    return engine, registry, manager, publisher, recorded


@pytest.mark.asyncio
async def test_policy_engine_executes_authorized_read_tool_with_real_fastmcp() -> None:
    seen_auth_payloads: list[dict[str, Any]] = []

    async def _allow_auth(payload: dict[str, Any]) -> dict[str, Any]:
        seen_auth_payloads.append(payload)
        return {
            "allowed": True,
            "requires_approval": False,
            "approval_status": "not_required",
            "effective_access_level": "read",
            "risk_level": "read",
        }

    engine, _, manager, publisher, recorded = await _setup_connected_stack(authorizer=_allow_auth)
    try:
        res = await engine.execute_tool(
            MCPToolCallRequest(
                namespaced_name="mcp.local.echo_safe",
                arguments={"message": "hello nex"},
                policy_context=MCPPolicyContext(
                    user_id="user-1",
                    repository_id="repo-1",
                    run_id="run-1",
                    correlation_id="cid-1",
                ),
            )
        )
        assert res.success is True
        assert "ECHO:hello nex" in res.untrusted_formatted_text
        assert len(seen_auth_payloads) == 1
        assert seen_auth_payloads[0]["agent_run_id"] == "run-1"
        assert [e["event_type"] for e in publisher.events] == [events.TOOL_STARTED, events.TOOL_COMPLETED]
        assert len(recorded) == 1
        assert recorded[0]["status"] == "succeeded"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_policy_engine_blocks_invalid_schema_before_authorization() -> None:
    called = False

    async def _auth(_payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"allowed": True}

    engine, _, manager, _, _ = await _setup_connected_stack(authorizer=_auth)
    try:
        with pytest.raises(MCPSchemaValidationError):
            await engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name="mcp.local.echo_safe",
                    arguments={"message": 12345},  # expects string
                    policy_context=MCPPolicyContext(user_id="user-1", run_id="run-schema"),
                )
            )
        assert called is False
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_policy_engine_enforces_approval_gating_and_denials() -> None:
    async def _gated_auth(payload: dict[str, Any]) -> dict[str, Any]:
        if payload["tool_name"] == "mcp.local.delete_branch":
            if not payload.get("approval_id"):
                return {
                    "allowed": False,
                    "requires_approval": True,
                    "approval_status": "pending",
                    "approval_id": "appr-999",
                    "reason": "Human approval required to delete branch.",
                    "effective_access_level": "write",
                    "risk_level": "sensitive",
                }
            if payload["approval_id"] == "appr-999":
                return {
                    "allowed": True,
                    "requires_approval": True,
                    "approval_status": "approved",
                    "approval_id": "appr-999",
                    "effective_access_level": "write",
                    "risk_level": "sensitive",
                }
        return {
            "allowed": False,
            "requires_approval": False,
            "approval_status": "denied",
            "reason": "Denied by RBAC policy.",
            "effective_access_level": "deny",
            "risk_level": "read",
        }

    engine, _, manager, publisher, recorded = await _setup_connected_stack(authorizer=_gated_auth)
    try:
        # Unapproved sensitive call pauses with MCPApprovalRequiredError
        with pytest.raises(MCPApprovalRequiredError) as exc_info:
            await engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name="mcp.local.delete_branch",
                    arguments={"branch": "feature/x"},
                    policy_context=MCPPolicyContext(user_id="user-1", run_id="run-appr"),
                )
            )
        assert exc_info.value.approval_id == "appr-999"
        assert publisher.events[-1]["event_type"] == events.MCP_APPROVAL_REQUESTED

        # Approved sensitive call succeeds
        approved_res = await engine.execute_tool(
            MCPToolCallRequest(
                namespaced_name="mcp.local.delete_branch",
                arguments={"branch": "feature/x"},
                policy_context=MCPPolicyContext(
                    user_id="user-1",
                    run_id="run-appr",
                    approval_id="appr-999",
                ),
            )
        )
        assert "DELETED:feature/x" in approved_res.untrusted_formatted_text
        assert recorded[-1]["approval_request_id"] == "appr-999"

        # Non-approved denied call raises MCPPolicyDeniedError
        with pytest.raises(MCPPolicyDeniedError):
            await engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name="mcp.local.echo_safe",
                    arguments={"message": "x"},
                    policy_context=MCPPolicyContext(user_id="user-2", run_id="run-deny"),
                )
            )
        assert publisher.events[-1]["event_type"] == events.MCP_POLICY_DENIED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_policy_engine_enforces_call_budget_and_repeat_loop_guard() -> None:
    async def _allow(_p: dict[str, Any]) -> dict[str, Any]:
        return {"allowed": True, "requires_approval": False, "effective_access_level": "read", "risk_level": "read"}

    cfg = Settings(mcp_max_tool_calls_per_run=4, mcp_max_consecutive_failures=2)
    engine, _, manager, _, _ = await _setup_connected_stack(
        cfg=cfg,
        authorizer=_allow,
        max_identical_calls_per_run=2,
    )
    try:
        ctx = MCPPolicyContext(user_id="u1", run_id="run-budget")
        # Two identical calls allowed; third blocked by infinite-loop guard
        for _ in range(2):
            await engine.execute_tool(
                MCPToolCallRequest(namespaced_name="mcp.local.echo_safe", arguments={"message": "same"}, policy_context=ctx)
            )
        with pytest.raises(MCPBudgetExceededError, match="Infinite-loop guard"):
            await engine.execute_tool(
                MCPToolCallRequest(namespaced_name="mcp.local.echo_safe", arguments={"message": "same"}, policy_context=ctx)
            )

        # Two more unique calls reach max_calls=4, then 5th blocked by call limit
        await engine.execute_tool(
            MCPToolCallRequest(namespaced_name="mcp.local.echo_safe", arguments={"message": "a"}, policy_context=ctx)
        )
        await engine.execute_tool(
            MCPToolCallRequest(namespaced_name="mcp.local.echo_safe", arguments={"message": "b"}, policy_context=ctx)
        )
        with pytest.raises(MCPBudgetExceededError, match="maximum MCP tool call limit"):
            await engine.execute_tool(
                MCPToolCallRequest(namespaced_name="mcp.local.echo_safe", arguments={"message": "c"}, policy_context=ctx)
            )
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_policy_engine_consecutive_failures_and_timeout_audit(tmp_path: Path) -> None:
    slow_script = tmp_path / "slow_mcp.py"
    slow_script.write_text(
        "import time\n"
        "from mcp.server.fastmcp import FastMCP\n"
        "srv = FastMCP('slow')\n"
        "@srv.tool()\n"
        "def hang() -> str:\n"
        "    time.sleep(2.5)\n"
        "    return 'done'\n"
        "srv.run()\n",
        encoding="utf-8",
    )

    cfg = Settings(
        mcp_allow_stdio=True,
        mcp_stdio_allowed_commands=[sys.executable],
        mcp_max_consecutive_failures=2,
        mcp_max_tool_calls_per_run=10,
    )
    manager = MCPConnectionManager(cfg=cfg)
    registry = MCPToolRegistry(cfg=cfg)
    publisher = _RecordingPublisher()
    recorded: list[dict[str, Any]] = []

    async def _allow(_p: dict[str, Any]) -> dict[str, Any]:
        return {"allowed": True, "requires_approval": False, "effective_access_level": "read", "risk_level": "read"}

    async def _rec(p: dict[str, Any]) -> None:
        recorded.append(p)

    srv_cfg = MCPServerConfig(
        server_id="slow-srv",
        slug="slow",
        name="Slow Server",
        transport=MCPTransportType.STDIO,
        command=sys.executable,
        args=[str(slow_script)],
        tool_timeout_seconds=0.25,
    )
    await manager.connect(srv_cfg)
    registry.register_discovery(await manager.discover("slow-srv"))
    engine = MCPPolicyEngine(
        cfg=cfg,
        registry=registry,
        manager=manager,
        event_publisher=publisher,  # type: ignore[arg-type]
        authorizer=_allow,
        execution_recorder=_rec,
        max_identical_calls_per_run=5,
    )
    try:
        ctx = MCPPolicyContext(user_id="u1", run_id="run-timeout")
        with pytest.raises(MCPTimeoutError):
            await engine.execute_tool(
                MCPToolCallRequest(namespaced_name="mcp.slow.hang", arguments={}, policy_context=ctx, timeout_seconds=0.25)
            )
        assert recorded[-1]["status"] == "timeout"

        with pytest.raises(MCPTimeoutError):
            await engine.execute_tool(
                MCPToolCallRequest(namespaced_name="mcp.slow.hang", arguments={}, policy_context=ctx, timeout_seconds=0.25)
            )
        assert engine.get_run_budget_snapshot("run-timeout")["consecutive_failures"] == 2

        with pytest.raises(MCPBudgetExceededError, match="consecutive MCP tool failures"):
            await engine.execute_tool(
                MCPToolCallRequest(namespaced_name="mcp.slow.hang", arguments={}, policy_context=ctx, timeout_seconds=0.25)
            )
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_policy_engine_http_backend_contract_and_fail_closed() -> None:
    calls: list[tuple[str, str, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.headers.get("X-Internal-Service-Key")))
        if request.url.path == "/api/v1/internal/mcp/authorize/":
            body = json.loads(request.content.decode("utf-8"))
            if body["user_id"] == "down":
                return httpx.Response(503, json={"error": "backend unavailable"})
            return httpx.Response(
                200,
                json={
                    "allowed": True,
                    "requires_approval": False,
                    "approval_status": "not_required",
                    "effective_access_level": "read",
                    "risk_level": "read",
                },
            )
        if request.url.path.endswith("/sync-tools/"):
            return httpx.Response(200, json={"server_id": "11111111-1111-1111-1111-111111111111", "total_tools": 2, "fingerprint_changed": []})
        if request.url.path == "/api/v1/internal/mcp/executions/":
            return httpx.Response(201, json={"execution_record_id": "rec-1", "status": "succeeded"})
        return httpx.Response(404)

    cfg = Settings(backend_url="http://backend.test", internal_service_secret="internal-xyz")
    engine, registry, manager, _, _ = await _setup_connected_stack(
        cfg=cfg,
        recorder=None,
        backend_transport=httpx.MockTransport(_handler),
    )
    # Remove default mock recorder override when recorder=None is passed cleanly
    engine._recorder = None
    try:
        res = await engine.execute_tool(
            MCPToolCallRequest(
                namespaced_name="mcp.local.echo_safe",
                arguments={"message": "via http"},
                policy_context=MCPPolicyContext(user_id="user-http", run_id="run-http"),
            )
        )
        assert res.success is True
        assert any(path == "/api/v1/internal/mcp/authorize/" and key == "internal-xyz" for _, path, key in calls)
        assert any(path == "/api/v1/internal/mcp/executions/" for _, path, _ in calls)

        # Sync discovery roundtrip
        discovery = await manager.discover("11111111-1111-1111-1111-111111111111")
        sync_res = await engine.sync_discovery_to_backend(discovery)
        assert sync_res["total_tools"] == 2

        # Fail closed when backend returns 503
        with pytest.raises(MCPPolicyDeniedError, match="failing closed"):
            await engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name="mcp.local.echo_safe",
                    arguments={"message": "fail closed"},
                    policy_context=MCPPolicyContext(user_id="down", run_id="run-down"),
                )
            )
    finally:
        await manager.shutdown()
