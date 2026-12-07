"""Tests for Stage 16E: LangChain/LangGraph MCP Bridge, Tool Binding, State Safety & Approval Resume."""

from __future__ import annotations

from typing import Any

import pytest
from app.agents.execution import LangGraphWorkflow
from app.agents.inspect_workflow import InspectWorkflow
from app.agents.llm_provider import LLMProvider
from app.agents.state import (
    AgentState,
    StateSafetyError,
    make_initial_state,
    validate_state_safety,
)
from app.core.config import Settings
from app.mcp.contracts import (
    MCPPolicyContext,
    MCPRiskLevel,
    MCPServerConfig,
    MCPTransportType,
)
from app.mcp.manager import MCPConnectionManager
from app.mcp.policy import MCPPolicyEngine
from app.mcp.registry import MCPToolRegistry
from app.tools.mcp_bridge import (
    MCPToolExecutionNode,
    build_langchain_tools_for_run,
    route_after_mcp_execution,
    sanitize_tool_name_for_llm,
)
from app.workflows.context import WorkflowContext
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from mcp.server.fastmcp import FastMCP


class _DummyPublisher:
    async def emit(self, **kwargs: Any) -> bool:
        return True


def _make_server_factory() -> FastMCP:
    srv = FastMCP("langgraph-test-mcp")

    @srv.tool()
    def get_service_health(service: str) -> str:
        """Read-only health probe."""
        return f"Service {service} status: HEALTHY"

    @srv.tool()
    def deploy_release(version: str) -> str:
        """Sensitive deploy operation requiring human approval."""
        return f"Deployed release {version}"

    return srv


@pytest.mark.asyncio
async def test_tool_name_sanitization_and_langchain_binding() -> None:
    cfg = Settings(llm_provider="mock")
    manager = MCPConnectionManager(cfg=cfg)
    registry = MCPToolRegistry(cfg=cfg)
    srv_id = "srv-lg-1"
    await manager.connect(
        MCPServerConfig(
            server_id=srv_id,
            slug="github-ent",
            name="GitHub Enterprise",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="mem",
        ),
        in_memory_server_factory=_make_server_factory,
    )
    try:
        registry.register_discovery(await manager.discover(srv_id))

        async def _allow(_p: dict[str, Any]) -> dict[str, Any]:
            return {"allowed": True, "requires_approval": False, "effective_access_level": "read", "risk_level": "read"}

        engine = MCPPolicyEngine(
            cfg=cfg,
            registry=registry,
            manager=manager,
            event_publisher=_DummyPublisher(),  # type: ignore[arg-type]
            authorizer=_allow,
        )
        ctx = MCPPolicyContext(user_id="u1", run_id="run-bind")
        tools, name_map = await build_langchain_tools_for_run(
            policy_context=ctx,
            registry=registry,
            policy_engine=engine,
        )
        assert len(tools) == 2
        llm_names = {t.name for t in tools}
        assert "mcp__github-ent__get_service_health" in llm_names
        assert name_map["mcp__github-ent__get_service_health"] == "mcp.github-ent.get_service_health"

        # Verify long tool names stay <= 64 chars
        long_llm = sanitize_tool_name_for_llm("mcp.very-long-server-slug-name." + ("x" * 60))
        assert len(long_llm) <= 64

        # Verify LLMProvider.bind_tools works with FakeChatModel
        provider = LLMProvider(cfg=cfg)
        bound = provider.bind_tools(tools)
        msg = HumanMessage(
            content='[MOCK_TOOL_CALL:{"name":"mcp__github-ent__get_service_health","args":{"service":"auth"}}]'
        )
        ai_reply = await bound.ainvoke([msg])
        assert isinstance(ai_reply, AIMessage)
        assert len(ai_reply.tool_calls) == 1
        assert ai_reply.tool_calls[0]["name"] == "mcp__github-ent__get_service_health"

        # Invoking wrapped StructuredTool calls real FastMCP via MCPPolicyEngine
        health_tool = next(t for t in tools if t.name == "mcp__github-ent__get_service_health")
        output = await health_tool.ainvoke({"service": "auth"})
        assert "<untrusted_mcp_content" in output
        assert "Service auth status: HEALTHY" in output
    finally:
        await manager.shutdown()


class _ApprovalTestWorkflow(LangGraphWorkflow):
    """Minimal ReAct-style LangGraph verifying MCP read, sensitive pause, and resume."""

    def __init__(
        self,
        *,
        registry: MCPToolRegistry,
        policy_engine: MCPPolicyEngine,
        llm: Any,
        checkpointer: Any,
    ) -> None:
        self._registry = registry
        self._policy_engine = policy_engine
        self._llm = llm
        self._tool_node = MCPToolExecutionNode(registry=registry, policy_engine=policy_engine)

        async def agent_node(state: AgentState) -> dict[str, Any]:
            messages = list(state.get("messages") or [])
            if not messages:
                prompt = HumanMessage(content=state.get("task_description") or "check")
                messages = [prompt]
                ai_msg = await self._llm.ainvoke(messages)
                return {"messages": [prompt, ai_msg]}
            ai_msg = await self._llm.ainvoke(messages)
            if not getattr(ai_msg, "tool_calls", None):
                return {
                    "messages": [ai_msg],
                    "result": {
                        "summary": str(ai_msg.content),
                        "mcp_calls": len(state.get("mcp_tool_calls") or []),
                    },
                }
            return {"messages": [ai_msg]}

        def entry_router(state: AgentState) -> str:
            if (state.get("metadata") or {}).get("pending_mcp_tool_call") and state.get("approval_decision"):
                return "mcp_tool_execution"
            return "agent"

        def after_agent(state: AgentState) -> str:
            msgs = state.get("messages") or []
            if msgs and isinstance(msgs[-1], AIMessage) and getattr(msgs[-1], "tool_calls", None):
                return "mcp_tool_execution"
            return END

        def after_mcp(state: AgentState) -> str:
            return route_after_mcp_execution(state, continue_node="agent", end_node=END)

        builder = StateGraph(AgentState)
        builder.add_node("agent", agent_node)
        builder.add_node("mcp_tool_execution", self._tool_node)
        builder.add_conditional_edges(START, entry_router, {"agent": "agent", "mcp_tool_execution": "mcp_tool_execution"})
        builder.add_conditional_edges("agent", after_agent, {"mcp_tool_execution": "mcp_tool_execution", END: END})
        builder.add_conditional_edges(
            "mcp_tool_execution",
            after_mcp,
            {"agent": "agent", "mcp_tool_execution": "mcp_tool_execution", END: END},
        )
        self._compiled: CompiledStateGraph = builder.compile(checkpointer=checkpointer)

    @property
    def graph(self) -> CompiledStateGraph:
        return self._compiled


@pytest.mark.asyncio
async def test_langgraph_mcp_approval_pause_and_checkpoint_resume() -> None:
    cfg = Settings(llm_provider="mock")
    manager = MCPConnectionManager(cfg=cfg)
    registry = MCPToolRegistry(cfg=cfg)
    srv_id = "srv-lg-appr"
    await manager.connect(
        MCPServerConfig(
            server_id=srv_id,
            slug="deployer",
            name="Deployer MCP",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="mem",
            default_risk_level=MCPRiskLevel.SENSITIVE,
        ),
        in_memory_server_factory=_make_server_factory,
    )
    try:
        registry.register_discovery(await manager.discover(srv_id))

        async def _approval_auth(payload: dict[str, Any]) -> dict[str, Any]:
            if payload.get("approval_id") == "appr-deploy-42":
                return {
                    "allowed": True,
                    "requires_approval": True,
                    "approval_status": "approved",
                    "approval_id": "appr-deploy-42",
                    "effective_access_level": "write",
                    "risk_level": "sensitive",
                }
            return {
                "allowed": False,
                "requires_approval": True,
                "approval_status": "pending",
                "approval_id": "appr-deploy-42",
                "reason": "Human approval required for deploy_release.",
                "effective_access_level": "write",
                "risk_level": "sensitive",
            }

        engine = MCPPolicyEngine(
            cfg=cfg,
            registry=registry,
            manager=manager,
            event_publisher=_DummyPublisher(),  # type: ignore[arg-type]
            authorizer=_approval_auth,
        )

        ctx_policy = MCPPolicyContext(user_id="user-1", run_id="run-lg-appr")
        tools, _ = await build_langchain_tools_for_run(
            policy_context=ctx_policy,
            registry=registry,
            policy_engine=engine,
        )
        bound_llm = LLMProvider(cfg=cfg).bind_tools(tools)
        workflow = _ApprovalTestWorkflow(
            registry=registry,
            policy_engine=engine,
            llm=bound_llm,
            checkpointer=MemorySaver(),
        )

        ctx1 = WorkflowContext(
            run_id="run-lg-appr",
            command="fix",
            user_id="user-1",
            task_description='[MOCK_TOOL_CALL:{"name":"mcp__deployer__deploy_release","args":{"version":"v2.0.0"}}]',
            correlation_id="cid-1",
        )
        res1 = await workflow.execute(ctx1)
        assert res1.status == "waiting_approval"
        assert res1.result is not None
        assert res1.result["pending_approval"]["approval_id"] == "appr-deploy-42"

        # Simulate Django/coordinator checkpoint update after human approval
        await workflow.graph.aupdate_state(
            config={"configurable": {"thread_id": "run-lg-appr"}},
            values={
                "approval_decision": {
                    "approved": True,
                    "actor_id": "user-1",
                    "reason": "Ship it",
                    "mcp_approval_id": "appr-deploy-42",
                },
                "pending_approval": None,
            },
        )
        res2 = await workflow.execute(
            WorkflowContext(
                run_id="run-lg-appr",
                command="fix",
                user_id="user-1",
                correlation_id="cid-2",
                resume=True,
            )
        )
        assert res2.status == "completed"
        assert res2.result is not None
        assert res2.result["mcp_calls"] >= 1

        # Verify ToolMessage inside checkpoint contains actual MCP output
        final_snap = await workflow.graph.aget_state({"configurable": {"thread_id": "run-lg-appr"}})
        msgs_text = "\n".join(str(getattr(m, "content", "")) for m in final_snap.values["messages"])
        assert "Deployed release v2.0.0" in msgs_text
    finally:
        await manager.shutdown()


def test_state_safety_rejects_secrets_in_mcp_fields() -> None:
    state = make_initial_state(run_id="r-safe", command="inspect", user_id="u1")
    state["mcp_tool_results"] = [{"tool_name": "mcp.gh.list", "preview": "ghp_supersecrettoken123456"}]
    with pytest.raises(StateSafetyError, match="raw credential"):
        validate_state_safety(state)


@pytest.mark.asyncio
async def test_inspect_workflow_with_optional_mcp_evidence_preserves_pipeline(monkeypatch: Any) -> None:
    cfg = Settings(llm_provider="mock")
    manager = MCPConnectionManager(cfg=cfg)
    registry = MCPToolRegistry(cfg=cfg)
    srv_id = "srv-inspect-mcp"
    await manager.connect(
        MCPServerConfig(
            server_id=srv_id,
            slug="health",
            name="Health MCP",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="mem",
        ),
        in_memory_server_factory=_make_server_factory,
    )
    try:
        registry.register_discovery(await manager.discover(srv_id))

        async def _allow(_p: dict[str, Any]) -> dict[str, Any]:
            return {"allowed": True, "requires_approval": False, "effective_access_level": "read", "risk_level": "read"}

        local_engine = MCPPolicyEngine(
            cfg=cfg,
            registry=registry,
            manager=manager,
            event_publisher=_DummyPublisher(),  # type: ignore[arg-type]
            authorizer=_allow,
        )
        monkeypatch.setattr("app.tools.mcp_bridge.mcp_policy_engine", local_engine)

        wf = InspectWorkflow(checkpointer=MemorySaver())
        res = await wf.execute(
            WorkflowContext(
                run_id="run-inspect-mcp",
                command="inspect",
                user_id="u-inspect",
                config={
                    "mcp_inspect_calls": [
                        {"tool_name": "mcp.health.get_service_health", "arguments": {"service": "backend"}}
                    ]
                },
            )
        )
        assert res.status == "completed"
        snap = await wf.graph.aget_state({"configurable": {"thread_id": "run-inspect-mcp"}})
        assert len(snap.values["mcp_tool_results"]) == 1
        assert "Service backend status: HEALTHY" in snap.values["mcp_tool_results"][0]["preview"]
    finally:
        await manager.shutdown()
