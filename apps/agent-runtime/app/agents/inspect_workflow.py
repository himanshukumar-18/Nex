"""
NEX Agent Runtime — Inspect Workflow (Phase 4).

Assembles the 12-node LangGraph inspection pipeline into an executable
InspectWorkflow adhering to the Phase 3 LangGraphWorkflow adapter.
"""

from __future__ import annotations

import logging
from typing import Any

from app.agents.checkpointer import checkpointer_manager
from app.agents.execution import LangGraphWorkflow
from app.agents.graph_factory import ConditionalEdge, SimpleEdge, graph_factory
from app.agents.inspect_nodes import (
    AnalyzeArchitectureNode,
    AnalyzeDataFlowNode,
    AnalyzeDependenciesNode,
    AnalyzeStructureNode,
    AssessEngineeringQualityNode,
    CollectContextNode,
    CreateAnalysisPlanNode,
    DetectTechnologiesNode,
    DiscoverRepositoryNode,
    GenerateReportNode,
    ValidateReportNode,
    VerifyEvidenceNode,
)
from app.agents.nodes import CancellationCheckNode
from app.agents.state import AgentState
from langgraph.graph import END, START
from langgraph.graph.state import CompiledStateGraph

logger = logging.getLogger("agent_runtime.agents.inspect_workflow")


def _route_after_cancel_check(state: AgentState) -> str:
    """Route directly to END if cancelled before start."""
    if state.get("is_cancelled") or state.get("error"):
        return END
    return "discover_repository"


class InspectWorkflow(LangGraphWorkflow):
    """
    Evidence-based repository inspection workflow.

    Executes 12 specialized analysis nodes to detect technologies,
    analyze architecture, map data flows, verify evidence, and produce
    a validated v1.0.0 InspectionReport.
    """

    def __init__(self, checkpointer: Any | None = None) -> None:
        self._checkpointer = checkpointer or checkpointer_manager.get()

        nodes = [
            CancellationCheckNode(),
            DiscoverRepositoryNode(),
            CollectContextNode(),
            DetectTechnologiesNode(),
            CreateAnalysisPlanNode(),
            AnalyzeStructureNode(),
            AnalyzeArchitectureNode(),
            AnalyzeDependenciesNode(),
            AnalyzeDataFlowNode(),
            VerifyEvidenceNode(),
            AssessEngineeringQualityNode(),
            GenerateReportNode(),
            ValidateReportNode(),
        ]

        edges: list[SimpleEdge | ConditionalEdge] = [
            (START, "cancellation_check"),
            (
                "cancellation_check",
                _route_after_cancel_check,
                {"discover_repository": "discover_repository", END: END},
            ),
            ("discover_repository", "collect_context"),
            ("collect_context", "detect_technologies"),
            ("detect_technologies", "create_analysis_plan"),
            ("create_analysis_plan", "analyze_structure"),
            ("analyze_structure", "analyze_architecture"),
            ("analyze_architecture", "analyze_dependencies"),
            ("analyze_dependencies", "analyze_data_flow"),
            ("analyze_data_flow", "verify_evidence"),
            ("verify_evidence", "assess_engineering_quality"),
            ("assess_engineering_quality", "generate_report"),
            ("generate_report", "validate_report"),
            ("validate_report", END),
        ]

        self._compiled_graph = graph_factory.build_and_compile(
            nodes=nodes,
            edges=edges,
            checkpointer=self._checkpointer,
        )
        logger.info("InspectWorkflow initialized with %d nodes", len(nodes))

    @property
    def graph(self) -> CompiledStateGraph:
        return self._compiled_graph
