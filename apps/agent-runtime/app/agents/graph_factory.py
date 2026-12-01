"""
NEX Agent Runtime — Graph Factory (Phase 3 LangGraph Engine).

Provides NexGraphFactory: a stateless builder that constructs and compiles
LangGraph StateGraph instances from a node list and edge specification.
Phase 4+ workflows use this factory to assemble their domain-specific graphs.

Design principles:
- Factory is stateless — creates fresh graph instances, holds no execution state.
- Checkpointer is injected at compile time, not held by the factory.
- Compilation is deterministic given the same node/edge inputs.
- All graph instances use AgentState as the shared state schema.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from typing import Any

from app.agents.events import runtime_event_publisher
from app.agents.exceptions import GraphBuildError
from app.agents.nodes import BaseNode
from app.agents.state import AgentState
from langgraph.graph import StateGraph
from langgraph.graph.state import CompiledStateGraph

logger = logging.getLogger("agent_runtime.agents.graph_factory")


# ---------------------------------------------------------------------------
# Edge specification types
# ---------------------------------------------------------------------------

# A simple directed edge: (from_node, to_node)
SimpleEdge = tuple[str, str]

# A conditional edge: (from_node, condition_fn, mapping_dict)
# where mapping_dict maps condition_fn return values to node names.
# Example: ("router", route_fn, {"inspect": "run_inspect", "end": END})
ConditionalEdge = tuple[str, Any, dict[str, str]]


def _wrap_node_with_telemetry(node: BaseNode) -> Any:
    """Wrap graph node to automatically emit start, completion, and failure events."""
    async def wrapped(state: AgentState) -> dict[str, Any]:
        run_id = state.get("run_id", "")
        stage = getattr(node, "stage", "") or node.name
        title = getattr(node, "title", "") or node.name.replace("_", " ").title()
        workflow = str(state.get("command", "") or "")
        cid = str(state.get("correlation_id", "") or "")

        t0 = time.perf_counter()
        if run_id:
            await runtime_event_publisher.emit(
                run_id=run_id,
                event_type="workflow.node.started",
                stage=stage,
                node=node.name,
                message=f"Starting {title}",
                workflow=workflow,
                correlation_id=cid,
                data={"node": node.name, "stage": stage, "title": title},
            )

        try:
            result = await node(state)
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            if run_id:
                if result and result.get("pending_approval"):
                    await runtime_event_publisher.emit(
                        run_id=run_id,
                        event_type="workflow.node.interrupted",
                        stage=stage,
                        node=node.name,
                        severity="warning",
                        message=f"Node {node.name} interrupted awaiting approval ({duration_ms}ms)",
                        workflow=workflow,
                        correlation_id=cid,
                        data={"node": node.name, "stage": stage, "duration_ms": duration_ms, "pending_approval": result["pending_approval"]},
                    )
                else:
                    await runtime_event_publisher.emit(
                        run_id=run_id,
                        event_type="workflow.node.completed",
                        stage=stage,
                        node=node.name,
                        message=f"Completed {title} ({duration_ms}ms)",
                        workflow=workflow,
                        correlation_id=cid,
                        data={"node": node.name, "stage": stage, "duration_ms": duration_ms},
                    )
            return result
        except asyncio.CancelledError:
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            if run_id:
                await runtime_event_publisher.emit(
                    run_id=run_id,
                    event_type="run.cancellation.acknowledged",
                    stage=stage,
                    node=node.name,
                    severity="warning",
                    message=f"Node {node.name} acknowledged cancellation after {duration_ms}ms",
                    workflow=workflow,
                    correlation_id=cid,
                )
            raise
        except Exception as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            if run_id:
                await runtime_event_publisher.emit(
                    run_id=run_id,
                    event_type="workflow.node.failed",
                    stage=stage,
                    node=node.name,
                    severity="error",
                    message=f"Node {node.name} failed ({duration_ms}ms): {exc}",
                    workflow=workflow,
                    correlation_id=cid,
                    data={"node": node.name, "stage": stage, "duration_ms": duration_ms, "error": str(exc)},
                )
            raise

    return wrapped


class NexGraphFactory:
    """
    Stateless builder that constructs and compiles LangGraph StateGraph instances.

    Usage::

        factory = NexGraphFactory()
        nodes = [MyNode(), AnotherNode()]
        edges = [
            (START, "my_node"),
            ("my_node", "another_node"),
            ("another_node", END),
        ]
        compiled = factory.build_and_compile(nodes=nodes, edges=edges)
        # compiled is ready for: await compiled.ainvoke(state, config={"configurable": {"thread_id": run_id}})

    Checkpointer injection::

        compiled = factory.build_and_compile(
            nodes=nodes,
            edges=edges,
            checkpointer=checkpointer_manager.get(),
        )
    """

    def build(
        self,
        nodes: Sequence[BaseNode],
        edges: Sequence[SimpleEdge | ConditionalEdge],
    ) -> StateGraph:
        """
        Construct a StateGraph with the given nodes and edges.

        Args:
            nodes: Ordered sequence of BaseNode instances to register.
            edges: Sequence of (from, to) simple edges or
                   (from, condition_fn, mapping) conditional edges.

        Returns:
            Configured but NOT yet compiled StateGraph.

        Raises:
            GraphBuildError: if graph construction fails.
        """
        try:
            graph = StateGraph(AgentState)

            # Register all nodes with telemetry wrapping
            for node in nodes:
                graph.add_node(node.name, _wrap_node_with_telemetry(node))
                logger.debug("Registered graph node with telemetry: %s (%s)", node.name, type(node).__name__)

            # Wire edges
            for edge in edges:
                if len(edge) == 2:
                    from_node, to_node = edge  # type: ignore[misc]
                    graph.add_edge(from_node, to_node)
                    logger.debug("Added edge: %s -> %s", from_node, to_node)
                elif len(edge) == 3:
                    from_node, condition_fn, mapping = edge  # type: ignore[misc]
                    graph.add_conditional_edges(from_node, condition_fn, mapping)  # type: ignore[arg-type]
                    logger.debug("Added conditional edges from: %s", from_node)
                else:
                    raise GraphBuildError(
                        f"Invalid edge specification: {edge!r}. "
                        "Expected (from, to) or (from, condition_fn, mapping)."
                    )

            return graph

        except GraphBuildError:
            raise
        except Exception as exc:
            raise GraphBuildError(
                message=f"Graph construction failed: {exc}",
                detail={"node_count": len(nodes), "edge_count": len(edges)},
            ) from exc

    def compile(
        self,
        graph: StateGraph,
        checkpointer: Any | None = None,
    ) -> CompiledStateGraph:
        """
        Compile a StateGraph into an executable CompiledStateGraph.

        Args:
            graph: Configured StateGraph from build().
            checkpointer: Optional checkpointer (AsyncPostgresSaver or MemorySaver).
                          If None, state is not persisted between runs.

        Returns:
            CompiledStateGraph ready for ainvoke/astream_events.

        Raises:
            GraphBuildError: if compilation fails.
        """
        try:
            compiled = graph.compile(checkpointer=checkpointer)  # type: ignore[arg-type]
            logger.debug(
                "Graph compiled successfully [checkpointer=%s]",
                type(checkpointer).__name__ if checkpointer else "none",
            )
            return compiled
        except Exception as exc:
            raise GraphBuildError(
                message=f"Graph compilation failed: {exc}",
            ) from exc

    def build_and_compile(
        self,
        nodes: Sequence[BaseNode],
        edges: Sequence[SimpleEdge | ConditionalEdge],
        checkpointer: object | None = None,
    ) -> CompiledStateGraph:
        """
        Convenience method: build and compile in one call.

        Args:
            nodes: BaseNode instances.
            edges: Edge specifications.
            checkpointer: Optional persistent checkpointer.

        Returns:
            Compiled and ready-to-execute graph.
        """
        graph = self.build(nodes=nodes, edges=edges)
        return self.compile(graph, checkpointer=checkpointer)


# Singleton factory instance
graph_factory = NexGraphFactory()
