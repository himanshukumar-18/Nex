"""
Tests — Workflow Integration (Phase 3 LangGraph Engine).

Covers: LangGraphWorkflow adapter, stub workflow registration,
WorkflowRegistry integration, coordinator dispatch chain,
WorkflowContext → AgentState mapping, thread config.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.agents.execution import (
    STUB_WORKFLOWS,
    LangGraphWorkflow,
    StubFixWorkflow,
    StubInspectWorkflow,
    StubReviewWorkflow,
    StubSecurityWorkflow,
    StubTestWorkflow,
)
from app.agents.graph_factory import NexGraphFactory
from app.agents.nodes import BaseNode
from app.agents.state import AgentState
from app.workflows.context import WorkflowContext
from app.workflows.registry import WorkflowRegistry
from langgraph.graph import END, START

# ---------------------------------------------------------------------------
# Helper: minimal compiled graph workflow for testing
# ---------------------------------------------------------------------------


class _PassNode(BaseNode):
    name = "pass_node"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        return {"result": {"done": True}}


def _make_compiled_workflow() -> LangGraphWorkflow:
    """Return a minimal LangGraphWorkflow with a simple pass-through graph."""
    factory = NexGraphFactory()
    compiled = factory.build_and_compile(
        nodes=[_PassNode()],
        edges=[(START, "pass_node"), ("pass_node", END)],
    )

    class _ConcreteWorkflow(LangGraphWorkflow):
        @property
        def graph(self):
            return compiled

    return _ConcreteWorkflow()


def _make_ctx(**kwargs: Any) -> WorkflowContext:
    base = dict(
        run_id="run-test-1",
        command="inspect",
        task_description="Test task",
        target_path="src/",
        correlation_id="cid-test",
        attempt_id="attempt-test",
    )
    base.update(kwargs)
    return WorkflowContext(**base)


# ---------------------------------------------------------------------------
# LangGraphWorkflow.execute()
# ---------------------------------------------------------------------------


class TestLangGraphWorkflowExecute:
    @pytest.mark.asyncio
    async def test_execute_returns_completed_result(self) -> None:
        workflow = _make_compiled_workflow()
        ctx = _make_ctx()
        result = await workflow.execute(ctx)
        assert result.success is True
        assert result.status == "completed"

    @pytest.mark.asyncio
    async def test_execute_returns_cancelled_when_pre_cancelled(self) -> None:
        workflow = _make_compiled_workflow()
        ctx = _make_ctx()
        ctx.cancellation_event.set()  # cancel before start
        result = await workflow.execute(ctx)
        assert result.status == "cancelled"
        assert result.success is False

    @pytest.mark.asyncio
    async def test_execute_returns_failed_on_graph_exception(self) -> None:
        """When the graph raises an unexpected exception, return WorkflowResult.failed()."""

        class _ExplodingNode(BaseNode):
            name = "exploding"
            async def __call__(self, state: AgentState) -> dict[str, Any]:
                raise RuntimeError("unexpected boom")

        factory = NexGraphFactory()
        compiled = factory.build_and_compile(
            nodes=[_ExplodingNode()],
            edges=[(START, "exploding"), ("exploding", END)],
        )

        class _ExplodingWorkflow(LangGraphWorkflow):
            @property
            def graph(self):
                return compiled

        ctx = _make_ctx()
        result = await _ExplodingWorkflow().execute(ctx)
        assert result.status == "failed"
        assert result.error is not None
        assert result.error["code"] == "GRAPH_EXECUTION_ERROR"

    @pytest.mark.asyncio
    async def test_graph_config_uses_run_id_as_thread_id(self) -> None:
        """Thread config must use run_id so checkpointing is scoped per run."""
        workflow = _make_compiled_workflow()
        ctx = _make_ctx(run_id="run-thread-test")
        config = workflow._make_graph_config(ctx)
        assert config["configurable"]["thread_id"] == "run-thread-test"

    @pytest.mark.asyncio
    async def test_initial_state_maps_context_fields(self) -> None:
        workflow = _make_compiled_workflow()
        ctx = _make_ctx(
            run_id="run-map",
            command="review",
            task_description="Check it",
            target_path="app/",
            repository_id="repo-1",
            commit_sha="dead1234",
        )
        state = workflow._make_initial_state(ctx)
        assert state["run_id"] == "run-map"
        assert state["command"] == "review"
        assert state["task_description"] == "Check it"
        assert state["target_path"] == "app/"
        assert state["repository_id"] == "repo-1"
        assert state["commit_sha"] == "dead1234"
        assert state["is_cancelled"] is False


# ---------------------------------------------------------------------------
# Stub workflows
# ---------------------------------------------------------------------------


class TestStubWorkflows:
    @pytest.mark.asyncio
    async def test_stub_inspect_returns_not_implemented(self) -> None:
        ctx = _make_ctx(command="inspect")
        result = await StubInspectWorkflow().execute(ctx)
        assert result.status == "failed"
        assert result.error is not None
        assert result.error["code"] == "NOT_IMPLEMENTED"

    @pytest.mark.asyncio
    async def test_stub_review_returns_not_implemented(self) -> None:
        ctx = _make_ctx(command="review")
        result = await StubReviewWorkflow().execute(ctx)
        assert result.error["code"] == "NOT_IMPLEMENTED"

    @pytest.mark.asyncio
    async def test_stub_fix_returns_not_implemented(self) -> None:
        ctx = _make_ctx(command="fix")
        result = await StubFixWorkflow().execute(ctx)
        assert result.error["code"] == "NOT_IMPLEMENTED"

    @pytest.mark.asyncio
    async def test_stub_test_returns_not_implemented(self) -> None:
        ctx = _make_ctx(command="test")
        result = await StubTestWorkflow().execute(ctx)
        assert result.error["code"] == "NOT_IMPLEMENTED"

    @pytest.mark.asyncio
    async def test_stub_security_returns_not_implemented(self) -> None:
        ctx = _make_ctx(command="security")
        result = await StubSecurityWorkflow().execute(ctx)
        assert result.error["code"] == "NOT_IMPLEMENTED"

    def test_stub_workflows_dict_covers_all_commands(self) -> None:
        from app.workflows.registry import ALLOWED_COMMANDS
        assert set(STUB_WORKFLOWS.keys()) == ALLOWED_COMMANDS


# ---------------------------------------------------------------------------
# WorkflowRegistry integration
# ---------------------------------------------------------------------------


class TestWorkflowRegistryWithStubs:
    def test_registry_resolves_stub_after_registration(self) -> None:
        registry = WorkflowRegistry()
        registry.register("inspect", StubInspectWorkflow())
        workflow = registry.get("inspect")
        assert isinstance(workflow, StubInspectWorkflow)

    def test_registry_has_returns_true_after_registration(self) -> None:
        registry = WorkflowRegistry()
        registry.register("review", StubReviewWorkflow())
        assert registry.has("review")

    def test_registry_clear_removes_stubs(self) -> None:
        registry = WorkflowRegistry()
        registry.register("inspect", StubInspectWorkflow())
        registry.clear()
        assert not registry.has("inspect")

    @pytest.mark.asyncio
    async def test_registry_resolves_and_executes_stub(self) -> None:
        registry = WorkflowRegistry()
        registry.register("inspect", StubInspectWorkflow())
        workflow = registry.get("inspect")
        ctx = _make_ctx(command="inspect")
        result = await workflow.execute(ctx)
        assert result.status == "failed"
        assert result.error["code"] == "NOT_IMPLEMENTED"
