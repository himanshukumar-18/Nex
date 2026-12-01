"""
Tests — Graph Foundation (Phase 3 LangGraph Engine).

Covers: AgentState, make_initial_state, NexGraphFactory, BaseNode,
CancellationCheckNode, check_cancelled utility.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from app.agents.exceptions import GraphBuildError
from app.agents.graph_factory import NexGraphFactory
from app.agents.nodes import BaseNode, CancellationCheckNode, check_cancelled
from app.agents.state import AgentState, make_initial_state
from langgraph.graph import END, START

# ---------------------------------------------------------------------------
# AgentState & make_initial_state
# ---------------------------------------------------------------------------


class TestAgentState:
    def test_make_initial_state_required_fields(self) -> None:
        state = make_initial_state(run_id="run-1", command="inspect")
        assert state["run_id"] == "run-1"
        assert state["command"] == "inspect"

    def test_make_initial_state_defaults(self) -> None:
        state = make_initial_state(run_id="run-2", command="review")
        assert state["task_description"] == ""
        assert state["target_path"] == ""
        assert state["repository_id"] is None
        assert state["commit_sha"] is None
        assert state["messages"] == []
        assert state["result"] is None
        assert state["error"] is None
        assert state["is_cancelled"] is False
        assert state["metadata"] == {}

    def test_make_initial_state_optional_fields(self) -> None:
        state = make_initial_state(
            run_id="run-3",
            command="fix",
            task_description="Fix the bug",
            target_path="src/main.py",
            repository_id="repo-99",
            commit_sha="abc123",
            metadata={"key": "value"},
        )
        assert state["task_description"] == "Fix the bug"
        assert state["target_path"] == "src/main.py"
        assert state["repository_id"] == "repo-99"
        assert state["commit_sha"] == "abc123"
        assert state["metadata"] == {"key": "value"}

    def test_messages_field_add_messages_reducer(self) -> None:
        """add_messages reducer appends new messages rather than overwriting."""
        from langchain_core.messages import HumanMessage

        state = make_initial_state(run_id="run-4", command="inspect")
        # Simulate two append operations
        msg1 = HumanMessage(content="Hello")
        msg2 = HumanMessage(content="World")
        state["messages"] = [msg1]
        # add_messages semantics: a second list appends
        from langgraph.graph.message import add_messages
        result = add_messages(state["messages"], [msg2])
        assert len(result) == 2
        assert result[0].content == "Hello"
        assert result[1].content == "World"


# ---------------------------------------------------------------------------
# NexGraphFactory
# ---------------------------------------------------------------------------


class _PassThroughNode(BaseNode):
    """Minimal node that returns empty state update."""
    name = "pass_through"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        return {}


class _SetResultNode(BaseNode):
    """Node that sets result in state."""
    name = "set_result"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        return {"result": {"done": True}}


class TestNexGraphFactory:
    def test_build_produces_state_graph(self) -> None:
        factory = NexGraphFactory()
        nodes = [_PassThroughNode()]
        edges = [(START, "pass_through"), ("pass_through", END)]
        graph = factory.build(nodes=nodes, edges=edges)
        assert graph is not None

    def test_compile_without_checkpointer(self) -> None:
        factory = NexGraphFactory()
        nodes = [_PassThroughNode()]
        edges = [(START, "pass_through"), ("pass_through", END)]
        graph = factory.build(nodes=nodes, edges=edges)
        compiled = factory.compile(graph)
        assert compiled is not None

    def test_compile_with_memory_saver(self) -> None:
        from langgraph.checkpoint.memory import MemorySaver
        factory = NexGraphFactory()
        nodes = [_PassThroughNode()]
        edges = [(START, "pass_through"), ("pass_through", END)]
        graph = factory.build(nodes=nodes, edges=edges)
        compiled = factory.compile(graph, checkpointer=MemorySaver())
        assert compiled is not None

    def test_build_and_compile_convenience_method(self) -> None:
        factory = NexGraphFactory()
        nodes = [_PassThroughNode()]
        edges = [(START, "pass_through"), ("pass_through", END)]
        compiled = factory.build_and_compile(nodes=nodes, edges=edges)
        assert compiled is not None

    @pytest.mark.asyncio
    async def test_graph_executes_to_end(self) -> None:
        factory = NexGraphFactory()
        nodes = [_SetResultNode()]
        edges = [(START, "set_result"), ("set_result", END)]
        compiled = factory.build_and_compile(nodes=nodes, edges=edges)

        initial = make_initial_state(run_id="run-exec-1", command="inspect")
        final = await compiled.ainvoke(initial)
        assert final["result"] == {"done": True}

    @pytest.mark.asyncio
    async def test_state_is_preserved_between_node_hops(self) -> None:
        """Nodes downstream can read state set by upstream nodes."""

        class FirstNode(BaseNode):
            name = "first"
            async def __call__(self, state: AgentState) -> dict[str, Any]:
                return {"metadata": {"step": "first"}}

        class SecondNode(BaseNode):
            name = "second"
            async def __call__(self, state: AgentState) -> dict[str, Any]:
                step = state.get("metadata", {}).get("step", "")
                return {"result": {"saw_step": step}}

        factory = NexGraphFactory()
        compiled = factory.build_and_compile(
            nodes=[FirstNode(), SecondNode()],
            edges=[(START, "first"), ("first", "second"), ("second", END)],
        )
        initial = make_initial_state(run_id="run-hop-1", command="inspect")
        final = await compiled.ainvoke(initial)
        assert final["result"]["saw_step"] == "first"

    def test_build_raises_graph_build_error_on_invalid_edge(self) -> None:
        factory = NexGraphFactory()
        nodes = [_PassThroughNode()]
        # Pass a 4-tuple edge which is invalid
        with pytest.raises(GraphBuildError):
            factory.build(
                nodes=nodes,
                edges=[("a", "b", lambda s: "x", "extra")],  # type: ignore[arg-type]
            )


# ---------------------------------------------------------------------------
# check_cancelled utility
# ---------------------------------------------------------------------------


class TestCheckCancelled:
    def test_check_cancelled_raises_when_cancelled(self) -> None:
        state = make_initial_state(run_id="r1", command="inspect")
        state["is_cancelled"] = True
        with pytest.raises(asyncio.CancelledError):
            check_cancelled(state)

    def test_check_cancelled_does_not_raise_when_not_cancelled(self) -> None:
        state = make_initial_state(run_id="r2", command="inspect")
        state["is_cancelled"] = False
        check_cancelled(state)  # should not raise


# ---------------------------------------------------------------------------
# CancellationCheckNode
# ---------------------------------------------------------------------------


class TestCancellationCheckNode:
    @pytest.mark.asyncio
    async def test_returns_error_when_cancelled(self) -> None:
        node = CancellationCheckNode()
        state = make_initial_state(run_id="r3", command="inspect")
        state["is_cancelled"] = True
        result = await node(state)
        assert "error" in result
        assert result["error"]["code"] == "cancelled"

    @pytest.mark.asyncio
    async def test_returns_empty_when_not_cancelled(self) -> None:
        node = CancellationCheckNode()
        state = make_initial_state(run_id="r4", command="inspect")
        state["is_cancelled"] = False
        result = await node(state)
        assert result == {}

    def test_node_has_correct_name(self) -> None:
        assert CancellationCheckNode.name == "cancellation_check"
