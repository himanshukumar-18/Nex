"""
NEX Agent Runtime — LangGraph Workflow Adapter & Stub Workflows (Phase 3).

LangGraphWorkflow(BaseWorkflow) bridges Phase 2's WorkflowRegistry/ExecutionCoordinator
with the LangGraph StateGraph execution engine. Phase 4+ workflows subclass
LangGraphWorkflow to supply their compiled graph.

Stub workflows (StubInspectWorkflow, etc.) are registered at startup to prove
the full dispatch chain works end-to-end. They return WorkflowResult.failed(
code="NOT_IMPLEMENTED") — semantically correct (the command exists but the
AI analysis is not yet implemented in Phase 3).

Security contract:
- Workflow state never contains API keys, JWTs, or private keys.
- Errors are sanitized — no internal stack traces in WorkflowResult.error.
- Cancellation is cooperative and always checked before expensive operations.
"""

from __future__ import annotations

import asyncio
import logging
from abc import abstractmethod
from typing import Any

from app.agents.events import runtime_event_publisher
from app.agents.state import AgentState, make_initial_state
from app.workflows.base import BaseWorkflow, WorkflowResult
from app.workflows.context import WorkflowContext
from langgraph.graph.state import CompiledStateGraph

logger = logging.getLogger("agent_runtime.agents.execution")


class LangGraphWorkflow(BaseWorkflow):
    """
    Abstract adapter bridging the Phase 2 ExecutionCoordinator ↔ LangGraph StateGraph.

    Subclasses must implement the `graph` property to return a compiled graph.
    The `execute` method handles:
    1. Mapping WorkflowContext → initial AgentState
    2. Injecting thread_id (run_id) into graph config for checkpointing
    3. Streaming graph events with cooperative cancellation polling
    4. Mapping final AgentState → WorkflowResult

    Usage (Phase 4+ workflow authors)::

        class InspectWorkflow(LangGraphWorkflow):

            def __init__(self, checkpointer):
                factory = NexGraphFactory()
                self._compiled_graph = factory.build_and_compile(
                    nodes=[...],
                    edges=[...],
                    checkpointer=checkpointer,
                )

            @property
            def graph(self) -> CompiledStateGraph:
                return self._compiled_graph
    """

    @property
    @abstractmethod
    def graph(self) -> CompiledStateGraph:
        """Return the compiled LangGraph for this workflow."""
        raise NotImplementedError

    def _make_graph_config(self, ctx: WorkflowContext) -> dict[str, Any]:
        """
        Build the LangGraph invocation config dict.

        Uses run_id as thread_id so each run has its own isolated checkpoint
        namespace in PostgreSQL. Injects NexLLMObservabilityCallbackHandler for LLM telemetry.
        """
        from app.agents.events import NexLLMObservabilityCallbackHandler
        from app.core.config import settings

        llm_callback = NexLLMObservabilityCallbackHandler(
            run_id=ctx.run_id,
            workflow=ctx.command,
            correlation_id=ctx.correlation_id,
        )
        return {
            "configurable": {
                "thread_id": ctx.run_id,
            },
            "recursion_limit": getattr(settings, "graph_recursion_limit", 50),
            "callbacks": [llm_callback],
        }

    def _make_initial_state(self, ctx: WorkflowContext) -> AgentState:
        """Map WorkflowContext fields into the initial AgentState for graph entry."""
        raw_cfg = dict(ctx.config) if isinstance(ctx.config, dict) else {}
        fallback_uid = raw_cfg.pop("_nex_user_id", None)
        cleaned_cfg = {
            k: v
            for k, v in raw_cfg.items()
            if not (isinstance(k, str) and (k.startswith("_nex_") or k == "user_id"))
        }
        resolved_user_id = (
            str(ctx.user_id).strip()
            if ctx.user_id is not None and str(ctx.user_id).strip()
            else (str(fallback_uid).strip() if fallback_uid else None)
        )
        return make_initial_state(
            run_id=ctx.run_id,
            command=ctx.command,
            task_description=ctx.task_description,
            target_path=ctx.target_path,
            repository_id=ctx.repository_id,
            commit_sha=ctx.commit_sha,
            correlation_id=ctx.correlation_id,
            user_id=resolved_user_id,
            metadata={
                "correlation_id": ctx.correlation_id,
                "attempt_id": ctx.attempt_id,
                "config": cleaned_cfg,
            },
        )

    def _map_state_to_result(self, final_state: AgentState | None) -> WorkflowResult:
        """
        Map the terminal AgentState to a WorkflowResult.

        Priority:
        1. If is_cancelled → WorkflowResult.cancelled()
        2. If pending_approval is set → WorkflowResult.waiting_approval()
        3. If error is set → WorkflowResult.failed()
        4. Otherwise → WorkflowResult.completed(result)
        """
        if not final_state:
            return WorkflowResult.failed(
                code="GRAPH_NO_STATE",
                message="Graph execution produced no final state.",
            )

        if final_state.get("is_cancelled"):
            error = final_state.get("error") or {}
            return WorkflowResult.cancelled(
                message=error.get("message", "Execution was cancelled.")
            )

        if final_state.get("pending_approval"):
            pending = final_state.get("pending_approval") or {}
            return WorkflowResult.waiting_approval(pending)

        if final_state.get("error"):
            err_dict: dict[str, Any] = final_state.get("error") or {}
            return WorkflowResult.failed(
                code=err_dict.get("code", "WORKFLOW_FAILED"),
                message=err_dict.get("message", "Workflow execution failed."),
                detail=err_dict.get("detail"),
            )

        return WorkflowResult.completed(result=final_state.get("result") or {})

    async def execute(self, ctx: WorkflowContext) -> WorkflowResult:
        """
        Execute the workflow graph with cooperative cancellation support.

        Runs the compiled graph via ainvoke and polls ctx.is_cancelled()
        throughout. If cancellation is requested, injects is_cancelled=True
        into state and returns a cancelled WorkflowResult.

        Args:
            ctx: WorkflowContext from ExecutionCoordinator.

        Returns:
            WorkflowResult — completed, failed, or cancelled.
        """
        run_id = ctx.run_id
        graph_config = self._make_graph_config(ctx)
        initial_state = self._make_initial_state(ctx)

        logger.info(
            "Starting LangGraph execution [run_id=%s, command=%s]",
            run_id,
            ctx.command,
        )

        await runtime_event_publisher.emit(
            run_id=run_id,
            event_type="workflow.started",
            workflow=ctx.command,
            message=f"Starting workflow '{ctx.command}'",
            correlation_id=ctx.correlation_id,
        )

        # Pre-flight cancellation check before touching the graph
        if ctx.is_cancelled():
            logger.info("Cancellation requested before graph start for run '%s'", run_id)
            return WorkflowResult.cancelled(
                message="Execution was cancelled before graph entry."
            )

        try:
            graph_input: Any = initial_state
            if ctx.resume and hasattr(self.graph, "aget_state"):
                try:
                    snap = await self.graph.aget_state(graph_config)  # type: ignore[arg-type]
                    snap_values = getattr(snap, "values", None)
                    snap_next = getattr(snap, "next", ())
                    if snap_next:
                        graph_input = None
                    elif isinstance(snap_values, dict) and snap_values:
                        graph_input = {
                            **snap_values,
                            "pending_approval": None,
                        }
                except Exception as exc:
                    logger.debug(
                        "Checkpoint lookup during resume for run '%s' fell back cleanly: %s",
                        run_id,
                        exc,
                    )

            final_raw: Any = await self.graph.ainvoke(
                input=graph_input,
                config=graph_config,  # type: ignore[arg-type]
            )
            final_state: AgentState | None = (
                final_raw if isinstance(final_raw, dict) else None  # type: ignore[assignment]
            )

            # Post-graph cancellation check
            if ctx.is_cancelled():
                await runtime_event_publisher.emit(
                    run_id=run_id,
                    event_type="run.cancellation.acknowledged",
                    workflow=ctx.command,
                    severity="warning",
                    message=f"Workflow '{ctx.command}' cancelled after graph execution",
                    correlation_id=ctx.correlation_id,
                )
                return WorkflowResult.cancelled(
                    message="Execution was cancelled after graph completion."
                )

            if final_state:
                from app.agents.state import validate_state_safety
                validate_state_safety(final_state)

            res = self._map_state_to_result(final_state)
            if res.status == "completed":
                await runtime_event_publisher.emit(
                    run_id=run_id,
                    event_type="workflow.completed",
                    workflow=ctx.command,
                    message=f"Workflow '{ctx.command}' completed successfully",
                    correlation_id=ctx.correlation_id,
                )
            elif res.status == "waiting_approval":
                await runtime_event_publisher.emit(
                    run_id=run_id,
                    event_type="run.waiting_approval",
                    workflow=ctx.command,
                    severity="warning",
                    message=f"Workflow '{ctx.command}' paused awaiting human approval",
                    correlation_id=ctx.correlation_id,
                    data=res.result or {},
                )
            elif res.status == "cancelled":
                await runtime_event_publisher.emit(
                    run_id=run_id,
                    event_type="run.cancellation.acknowledged",
                    workflow=ctx.command,
                    severity="warning",
                    message=f"Workflow '{ctx.command}' execution cancelled",
                    correlation_id=ctx.correlation_id,
                )
            else:
                await runtime_event_publisher.emit(
                    run_id=run_id,
                    event_type="workflow.stage.failed",
                    workflow=ctx.command,
                    severity="error",
                    message=f"Workflow '{ctx.command}' execution failed",
                    correlation_id=ctx.correlation_id,
                    data=res.error or {},
                )
            return res

        except asyncio.CancelledError:
            logger.info("LangGraph execution cancelled for run '%s'", run_id)
            return WorkflowResult.cancelled(message="Graph execution was cancelled.")

        except Exception as exc:
            logger.exception(
                "LangGraph execution failed for run '%s': %s",
                run_id,
                type(exc).__name__,
            )
            return WorkflowResult.failed(
                code="GRAPH_EXECUTION_ERROR",
                message=f"Graph execution failed: {type(exc).__name__}",
                # Sanitized — no raw exception message in production result
                detail={"exception_type": type(exc).__name__},
            )


# ---------------------------------------------------------------------------
# Stub Workflows (Phase 3)
#
# Registered at startup to prove the full dispatch chain works end-to-end.
# Phase 4 replaces each stub with a real LangGraphWorkflow subclass.
# Stubs return WorkflowResult.failed(code="NOT_IMPLEMENTED") — this is correct:
#   - HTTP 200 to Django (a valid result was produced)
#   - AgentRun.status set to "failed" with a clear NOT_IMPLEMENTED message
# ---------------------------------------------------------------------------


class _StubWorkflow(BaseWorkflow):
    """
    Base stub for unimplemented Phase 3 commands.
    Returns WorkflowResult.failed(NOT_IMPLEMENTED) without touching LangGraph.
    """

    _command: str = "unknown"

    async def execute(self, ctx: WorkflowContext) -> WorkflowResult:
        logger.info(
            "Stub workflow invoked [run_id=%s, command=%s] — Phase 4 not yet implemented",
            ctx.run_id,
            ctx.command,
        )
        return WorkflowResult.failed(
            code="NOT_IMPLEMENTED",
            message=(
                f"The '{ctx.command}' workflow is not yet implemented. "
                "AI analysis is scheduled for Phase 4."
            ),
            detail={"command": ctx.command, "phase": "Phase 3 (LangGraph Foundation)"},
        )


class StubInspectWorkflow(_StubWorkflow):
    """Stub for 'nex inspect' — implemented in Phase 4."""
    _command = "inspect"


class StubReviewWorkflow(_StubWorkflow):
    """Stub for 'nex review' — implemented in Phase 4."""
    _command = "review"


class StubFixWorkflow(_StubWorkflow):
    """Stub for 'nex fix' — implemented in Phase 4."""
    _command = "fix"


class StubTestWorkflow(_StubWorkflow):
    """Stub for 'nex test' — implemented in Phase 4."""
    _command = "test"


class StubSecurityWorkflow(_StubWorkflow):
    """Stub for 'nex security' — implemented in Phase 4."""
    _command = "security"


class StubCodingWorkflow(_StubWorkflow):
    """Stub for 'coding' — overridden by CodingAgentWorkflow (Step 18.1)."""
    _command = "coding"


# Registry of stub workflows for startup registration
STUB_WORKFLOWS: dict[str, BaseWorkflow] = {
    "inspect": StubInspectWorkflow(),
    "review": StubReviewWorkflow(),
    "fix": StubFixWorkflow(),
    "test": StubTestWorkflow(),
    "security": StubSecurityWorkflow(),
    "coding": StubCodingWorkflow(),
}
