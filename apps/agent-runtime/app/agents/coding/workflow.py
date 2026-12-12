"""NEX Coding Agent — LangGraph Workflow Foundation (Steps 18.1 – 18.4)."""

from __future__ import annotations

import logging
from typing import Any

from app.agents.checkpointer import checkpointer_manager
from app.agents.coding.nodes import (
    AnalyzeDependenciesNode,
    AnalyzeRepositoryStructureNode,
    AnalyzeTaskContextNode,
    AssembleRepositoryContextNode,
    BuildPatchesNode,
    CodingApprovalGateNode,
    CreateImplementationPlanNode,
    GenerateCodeNode,
    PrepareReviewResultNode,
    RetrieveRepositoryContextNode,
    SelectRelevantFilesNode,
    UnderstandTaskNode,
    ValidateContextPackageNode,
    ValidateGeneratedChangesNode,
    ValidatePatchesNode,
    ValidatePlanNode,
)
from app.agents.execution import LangGraphWorkflow
from app.agents.graph_factory import ConditionalEdge, NexGraphFactory, SimpleEdge
from app.agents.nodes import CancellationCheckNode
from app.agents.state import AgentState
from langgraph.graph import END, START
from langgraph.graph.state import CompiledStateGraph

logger = logging.getLogger("agent_runtime.agents.coding.workflow")

graph_factory = NexGraphFactory()


def _route_after_cancel(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error"):
        return END
    return "understand_task"


def _route_after_analysis(state: AgentState) -> str:
    if state.get("error") or state.get("pending_approval"):
        return END
    return "create_implementation_plan"


def _route_after_approval(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error") or state.get("pending_approval"):
        return END
    return "generate_code"


class CodingAgentWorkflow(LangGraphWorkflow):
    """Step 18.4 Coding Agent LangGraph workflow (Understanding, Planning, Context & Generation).

    Graph topology:
        START -> cancellation_check -> understand_task -> retrieve_repository_context
              -> analyze_task_context -> create_implementation_plan -> validate_plan
              -> analyze_repository_structure -> select_relevant_files
              -> analyze_dependencies -> assemble_repository_context
              -> validate_context_package -> approval_gate
              -> generate_code -> validate_generated_changes
              -> build_patches -> validate_patches -> prepare_review_result -> END
    """

    def __init__(self, checkpointer: Any | None = None) -> None:
        self._checkpointer = checkpointer or checkpointer_manager.get()
        nodes = [
            CancellationCheckNode(),
            UnderstandTaskNode(),
            RetrieveRepositoryContextNode(),
            AnalyzeTaskContextNode(),
            CreateImplementationPlanNode(),
            ValidatePlanNode(),
            AnalyzeRepositoryStructureNode(),
            SelectRelevantFilesNode(),
            AnalyzeDependenciesNode(),
            AssembleRepositoryContextNode(),
            ValidateContextPackageNode(),
            CodingApprovalGateNode(),
            GenerateCodeNode(),
            ValidateGeneratedChangesNode(),
            BuildPatchesNode(),
            ValidatePatchesNode(),
            PrepareReviewResultNode(),
        ]
        edges: list[SimpleEdge | ConditionalEdge] = [
            (START, "cancellation_check"),
            (
                "cancellation_check",
                _route_after_cancel,
                {"understand_task": "understand_task", END: END},
            ),
            ("understand_task", "retrieve_repository_context"),
            ("retrieve_repository_context", "analyze_task_context"),
            (
                "analyze_task_context",
                _route_after_analysis,
                {"create_implementation_plan": "create_implementation_plan", END: END},
            ),
            ("create_implementation_plan", "validate_plan"),
            ("validate_plan", "analyze_repository_structure"),
            ("analyze_repository_structure", "select_relevant_files"),
            ("select_relevant_files", "analyze_dependencies"),
            ("analyze_dependencies", "assemble_repository_context"),
            ("assemble_repository_context", "validate_context_package"),
            ("validate_context_package", "approval_gate"),
            (
                "approval_gate",
                _route_after_approval,
                {"generate_code": "generate_code", END: END},
            ),
            ("generate_code", "validate_generated_changes"),
            ("validate_generated_changes", "build_patches"),
            ("build_patches", "validate_patches"),
            ("validate_patches", "prepare_review_result"),
            ("prepare_review_result", END),
        ]
        self._compiled_graph = graph_factory.build_and_compile(
            nodes=nodes,
            edges=edges,
            checkpointer=self._checkpointer,
        )
        logger.info("CodingAgentWorkflow initialized with %d nodes", len(nodes))

    @property
    def graph(self) -> CompiledStateGraph:
        return self._compiled_graph
