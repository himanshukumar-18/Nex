"""NEX Coding Agent — LangGraph Workflow Foundation (Steps 18.1 – 18.7)."""

from __future__ import annotations

import logging
from typing import Any

from app.agents.checkpointer import checkpointer_manager
from app.agents.coding.boundaries import ControlledCodeEditBoundary
from app.agents.coding.contracts import (
    ApprovalStatus,
    CodingAgentState,
    DeliveryMode,
    DeliveryStatus,
    GenerationStatus,
    ReviewStatus,
    VerificationStatus,
)
from app.agents.coding.failure_analysis import FailureAnalysisEngine
from app.agents.coding.generation import CodeGenerationEngine
from app.agents.coding.git_delivery import GitDeliveryBoundary
from app.agents.coding.nodes import (
    AnalyzeDependenciesNode,
    AnalyzeRepositoryStructureNode,
    AnalyzeTaskContextNode,
    AnalyzeVerificationFailuresNode,
    ApplyFileOperationsNode,
    ApplyRepairPatchNode,
    AssembleRepositoryContextNode,
    AwaitDeveloperReviewNode,
    BuildPatchesNode,
    CodingApprovalGateNode,
    CreateDeliveryBranchNode,
    CreateDeliveryCommitNode,
    CreateDeliveryPullRequestNode,
    CreateImplementationPlanNode,
    DeliveryApprovalGateNode,
    ExecuteVerificationNode,
    FinalizeDeliveryNode,
    FinalizeVerificationNode,
    GenerateCodeNode,
    GenerateRepairProposalNode,
    PatchApprovalGateNode,
    PrepareDeliveryNode,
    PrepareDeveloperReviewNode,
    PrepareReviewResultNode,
    PrepareVerificationNode,
    ProcessReviewFeedbackNode,
    PushDeliveryBranchNode,
    RecordOperationResultsNode,
    RepairApprovalGateNode,
    RetrieveRepositoryContextNode,
    SelectRelevantFilesNode,
    StageApprovedChangesNode,
    UnderstandTaskNode,
    ValidateContextPackageNode,
    ValidateGeneratedChangesNode,
    ValidatePatchesNode,
    ValidatePlanNode,
    ValidateRepairPatchNode,
    ValidateWorkspaceNode,
    VerifyAppliedChangesNode,
    VerifyRepairApplicationNode,
)
from app.agents.coding.review import DeveloperReviewEngine
from app.agents.coding.verification import FunctionalVerificationEngine
from app.agents.coding.workspace import RepositoryWorkspaceManager
from app.agents.execution import LangGraphWorkflow
from app.agents.graph_factory import ConditionalEdge, NexGraphFactory, SimpleEdge
from app.agents.nodes import CancellationCheckNode
from app.agents.state import AgentState
from app.sandbox.manager import SandboxRuntimeManager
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


def _route_after_patch_approval(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error") or state.get("pending_approval"):
        return END
    raw_coding = (state.get("metadata") or {}).get("coding_agent")
    if not isinstance(raw_coding, dict):
        return END
    try:
        cs = CodingAgentState.model_validate(raw_coding)
    except Exception:
        return END
    if cs.patch_approval_status != ApprovalStatus.APPROVED or cs.patch_approval_record is None:
        return END
    return "validate_workspace"


def _parse_coding_state(state: AgentState) -> CodingAgentState | None:
    raw_coding = (state.get("metadata") or {}).get("coding_agent")
    if not isinstance(raw_coding, dict):
        return None
    try:
        return CodingAgentState.model_validate(raw_coding)
    except Exception:
        return None


def _route_after_record_operations(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error"):
        return END
    cs = _parse_coding_state(state)
    if cs is None or not cs.patches_applied:
        return END
    return "prepare_verification"


def _route_after_prepare_verification(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error"):
        return END
    cs = _parse_coding_state(state)
    if cs is None:
        return END
    if (
        cs.verification_status == VerificationStatus.VERIFICATION_UNAVAILABLE
        or not cs.planned_verification_profiles
    ):
        return "finalize_verification"
    return "execute_verification"


def _route_after_execute_verification(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error"):
        return END
    cs = _parse_coding_state(state)
    if cs is None:
        return END
    if cs.verification_status == VerificationStatus.PASSED:
        return "finalize_verification"
    return "analyze_verification_failures"


def _route_after_failure_analysis(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error"):
        return END
    cs = _parse_coding_state(state)
    if cs is None:
        return END
    if (
        cs.verification_status == VerificationStatus.PASSED
        or cs.repair_exhausted
        or cs.repair_attempt_count >= cs.max_repair_attempts
        or cs.sandbox_executions_used >= cs.max_sandbox_executions
        or not cs.failure_analyses
        or not cs.failure_analyses[-1].repair_appropriate
    ):
        return "finalize_verification"
    return "generate_repair_proposal"


def _route_after_validate_repair_patch(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error"):
        return END
    cs = _parse_coding_state(state)
    if (
        cs is None
        or cs.pending_repair_artifact is None
        or cs.pending_repair_artifact.generation_status != GenerationStatus.READY_FOR_REVIEW
    ):
        return "finalize_verification"
    return "repair_approval_gate"


def _route_after_repair_approval(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error") or state.get("pending_approval"):
        return END
    cs = _parse_coding_state(state)
    if cs is None:
        return END
    if cs.repair_approval_status == ApprovalStatus.REJECTED:
        return "finalize_verification"
    if cs.repair_approval_status == ApprovalStatus.APPROVED and cs.repair_approval_record is not None:
        return "apply_repair_patch"
    return "finalize_verification"


def _route_after_finalize_verification(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error"):
        return END
    cs = _parse_coding_state(state)
    if cs is None or cs.verification_status != VerificationStatus.PASSED:
        return END
    return "prepare_developer_review"


def _route_after_developer_review(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error") or state.get("pending_approval"):
        return END
    cs = _parse_coding_state(state)
    if cs is None:
        return END
    if cs.review_status == ReviewStatus.CHANGES_REQUESTED:
        return "process_review_feedback"
    if cs.review_status == ReviewStatus.REJECTED:
        return "finalize_delivery"
    if cs.review_status == ReviewStatus.APPROVED:
        if cs.delivery_mode == DeliveryMode.REVIEW_ONLY:
            return "finalize_delivery"
        return "prepare_delivery"
    return END


def _route_after_delivery_approval(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error") or state.get("pending_approval"):
        return END
    cs = _parse_coding_state(state)
    if cs is None:
        return END
    if cs.delivery_approval_status == ApprovalStatus.REJECTED or cs.delivery_status == DeliveryStatus.REJECTED:
        return "finalize_delivery"
    if cs.delivery_approval_status == ApprovalStatus.APPROVED and cs.delivery_approval_record is not None:
        return "create_delivery_branch"
    return "finalize_delivery"


class CodingAgentWorkflow(LangGraphWorkflow):
    """Step 18.7 Coding Agent LangGraph workflow with verification, review, and controlled Git delivery."""

    def __init__(
        self,
        checkpointer: Any | None = None,
        *,
        workspace_manager: RepositoryWorkspaceManager | None = None,
        edit_boundary: ControlledCodeEditBoundary | None = None,
        sandbox_manager: SandboxRuntimeManager | None = None,
        verification_engine: FunctionalVerificationEngine | None = None,
        failure_analyzer: FailureAnalysisEngine | None = None,
        repair_generator: CodeGenerationEngine | None = None,
        review_engine: DeveloperReviewEngine | None = None,
        git_delivery_boundary: GitDeliveryBoundary | None = None,
    ) -> None:
        self._checkpointer = checkpointer or checkpointer_manager.get()
        ws_mgr = workspace_manager or RepositoryWorkspaceManager()
        boundary = edit_boundary or ControlledCodeEditBoundary(workspace_manager=ws_mgr)
        ver_engine = verification_engine or FunctionalVerificationEngine(
            workspace_manager=ws_mgr,
            sandbox_manager=sandbox_manager,
        )
        rev_engine = review_engine or DeveloperReviewEngine(workspace_manager=ws_mgr)
        deliv_boundary = git_delivery_boundary or GitDeliveryBoundary(workspace_manager=ws_mgr)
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
            PatchApprovalGateNode(),
            ValidateWorkspaceNode(workspace_manager=ws_mgr),
            ApplyFileOperationsNode(workspace_manager=ws_mgr),
            VerifyAppliedChangesNode(workspace_manager=ws_mgr),
            RecordOperationResultsNode(edit_boundary=boundary),
            PrepareVerificationNode(engine=ver_engine),
            ExecuteVerificationNode(engine=ver_engine),
            AnalyzeVerificationFailuresNode(analyzer=failure_analyzer),
            GenerateRepairProposalNode(
                workspace_manager=ws_mgr,
                generator=repair_generator,
            ),
            ValidateRepairPatchNode(),
            RepairApprovalGateNode(),
            ApplyRepairPatchNode(workspace_manager=ws_mgr, edit_boundary=boundary),
            VerifyRepairApplicationNode(workspace_manager=ws_mgr),
            FinalizeVerificationNode(),
            PrepareDeveloperReviewNode(review_engine=rev_engine),
            AwaitDeveloperReviewNode(),
            ProcessReviewFeedbackNode(workspace_manager=ws_mgr),
            PrepareDeliveryNode(),
            DeliveryApprovalGateNode(),
            CreateDeliveryBranchNode(boundary=deliv_boundary),
            StageApprovedChangesNode(boundary=deliv_boundary),
            CreateDeliveryCommitNode(boundary=deliv_boundary),
            PushDeliveryBranchNode(boundary=deliv_boundary),
            CreateDeliveryPullRequestNode(boundary=deliv_boundary),
            FinalizeDeliveryNode(),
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
            ("prepare_review_result", "patch_approval_gate"),
            (
                "patch_approval_gate",
                _route_after_patch_approval,
                {"validate_workspace": "validate_workspace", END: END},
            ),
            ("validate_workspace", "apply_file_operations"),
            ("apply_file_operations", "verify_applied_changes"),
            ("verify_applied_changes", "record_operation_results"),
            (
                "record_operation_results",
                _route_after_record_operations,
                {"prepare_verification": "prepare_verification", END: END},
            ),
            (
                "prepare_verification",
                _route_after_prepare_verification,
                {
                    "execute_verification": "execute_verification",
                    "finalize_verification": "finalize_verification",
                    END: END,
                },
            ),
            (
                "execute_verification",
                _route_after_execute_verification,
                {
                    "analyze_verification_failures": "analyze_verification_failures",
                    "finalize_verification": "finalize_verification",
                    END: END,
                },
            ),
            (
                "analyze_verification_failures",
                _route_after_failure_analysis,
                {
                    "generate_repair_proposal": "generate_repair_proposal",
                    "finalize_verification": "finalize_verification",
                    END: END,
                },
            ),
            ("generate_repair_proposal", "validate_repair_patch"),
            (
                "validate_repair_patch",
                _route_after_validate_repair_patch,
                {
                    "repair_approval_gate": "repair_approval_gate",
                    "finalize_verification": "finalize_verification",
                    END: END,
                },
            ),
            (
                "repair_approval_gate",
                _route_after_repair_approval,
                {
                    "apply_repair_patch": "apply_repair_patch",
                    "finalize_verification": "finalize_verification",
                    END: END,
                },
            ),
            ("apply_repair_patch", "verify_repair_application"),
            ("verify_repair_application", "execute_verification"),
            (
                "finalize_verification",
                _route_after_finalize_verification,
                {"prepare_developer_review": "prepare_developer_review", END: END},
            ),
            ("prepare_developer_review", "await_developer_review"),
            (
                "await_developer_review",
                _route_after_developer_review,
                {
                    "process_review_feedback": "process_review_feedback",
                    "prepare_delivery": "prepare_delivery",
                    "finalize_delivery": "finalize_delivery",
                    END: END,
                },
            ),
            ("process_review_feedback", "generate_code"),
            ("prepare_delivery", "delivery_approval_gate"),
            (
                "delivery_approval_gate",
                _route_after_delivery_approval,
                {
                    "create_delivery_branch": "create_delivery_branch",
                    "finalize_delivery": "finalize_delivery",
                    END: END,
                },
            ),
            ("create_delivery_branch", "stage_approved_changes"),
            ("stage_approved_changes", "create_delivery_commit"),
            ("create_delivery_commit", "push_delivery_branch"),
            ("push_delivery_branch", "create_delivery_pull_request"),
            ("create_delivery_pull_request", "finalize_delivery"),
            ("finalize_delivery", END),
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
