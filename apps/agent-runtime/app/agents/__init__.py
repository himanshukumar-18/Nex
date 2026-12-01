"""
NEX Agent Runtime — Agents Package (Phase 3 LangGraph Engine).

Public exports for the agents subsystem. Import from this package rather
than individual submodules where possible to insulate callers from future
internal reorganization.
"""

from app.agents.checkpointer import NexCheckpointerManager, checkpointer_manager
from app.agents.exceptions import (
    CheckpointerNotReadyError,
    CheckpointerSetupError,
    GraphBuildError,
    GraphExecutionError,
    LLMProviderError,
    LLMProviderNotConfiguredError,
    NodeExecutionError,
)
from app.agents.execution import (
    STUB_WORKFLOWS,
    LangGraphWorkflow,
    StubFixWorkflow,
    StubInspectWorkflow,
    StubReviewWorkflow,
    StubSecurityWorkflow,
    StubTestWorkflow,
)
from app.agents.graph_factory import NexGraphFactory, graph_factory
from app.agents.inspect_detection import detect_technologies_from_context
from app.agents.inspect_schemas import (
    EngineeringAssessment,
    Finding,
    FindingEvidence,
    InspectionReport,
    TechnologyItem,
)
from app.agents.inspect_workflow import InspectWorkflow
from app.agents.llm_provider import LLMProvider, llm_provider
from app.agents.nodes import BaseNode, CancellationCheckNode, check_cancelled
from app.agents.state import AgentState, make_initial_state

__all__ = [
    # State
    "AgentState",
    "make_initial_state",
    # Graph construction
    "NexGraphFactory",
    "graph_factory",
    # Nodes
    "BaseNode",
    "CancellationCheckNode",
    "check_cancelled",
    # LLM provider
    "LLMProvider",
    "llm_provider",
    # Checkpointing
    "NexCheckpointerManager",
    "checkpointer_manager",
    # Workflow adapter & real workflows
    "LangGraphWorkflow",
    "InspectWorkflow",
    # Inspect schemas & detection
    "InspectionReport",
    "Finding",
    "FindingEvidence",
    "TechnologyItem",
    "EngineeringAssessment",
    "detect_technologies_from_context",
    # Stub workflows
    "StubInspectWorkflow",
    "StubReviewWorkflow",
    "StubFixWorkflow",
    "StubTestWorkflow",
    "StubSecurityWorkflow",
    "STUB_WORKFLOWS",
    # Exceptions
    "GraphBuildError",
    "GraphExecutionError",
    "CheckpointerNotReadyError",
    "CheckpointerSetupError",
    "LLMProviderError",
    "LLMProviderNotConfiguredError",
    "NodeExecutionError",
]
