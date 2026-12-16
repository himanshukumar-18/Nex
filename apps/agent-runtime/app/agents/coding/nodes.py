"""NEX Coding Agent — LangGraph Nodes (Step 18.1 + Step 18.2).

Graph flow:
  UnderstandTaskNode
    -> RetrieveRepositoryContextNode
    -> AnalyzeTaskContextNode
    -> CreateImplementationPlanNode
    -> ValidatePlanNode
    -> CodingApprovalGateNode
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from app.agents.coding.analyzer import RepositoryTaskAnalyzer
from app.agents.coding.assembler import (
    RepositoryContextAssembler,
    validate_context_package,
)
from app.agents.coding.boundaries import ControlledCodeEditBoundary
from app.agents.coding.contracts import (
    ApprovalScope,
    ApprovalStatus,
    BatchOperationStatus,
    ChangeValidationStatus,
    ClarificationStatus,
    CodeChange,
    CodeChangeOperation,
    CodeGenerationResult,
    CodingAgentResult,
    CodingAgentState,
    CodingTask,
    CodingTaskStatus,
    DeliveryAction,
    DeliveryApprovalRecord,
    DeliveryMode,
    DeliveryStatus,
    FileOperationStatus,
    FunctionalVerificationResult,
    GenerationStatus,
    GitDeliveryResult,
    GitOperationRecord,
    ImpactSummary,
    PatchApprovalRecord,
    RepairAttemptRecord,
    RepositoryAnalysis,
    RepositoryDependency,
    ReviewComment,
    ReviewRevisionRecord,
    ReviewStatus,
    RiskSensitiveCategory,
    VerificationStatus,
)
from app.agents.coding.dependencies import RepositoryDependencyAnalyzer
from app.agents.coding.failure_analysis import FailureAnalysisEngine
from app.agents.coding.file_ops import (
    ControlledFileOperationsEngine,
    PatchApprovalValidationError,
    PatchApprovalValidator,
    WorkspaceVerifier,
    classify_risk_sensitive_changes,
    compute_change_patch_hash,
)
from app.agents.coding.generation import CodeGenerationEngine, CodeGenerationValidator
from app.agents.coding.git_delivery import (
    DeliveryApprovalValidationError,
    DeliveryApprovalValidator,
    GitDeliveryBoundary,
    GitDeliveryBoundaryError,
    required_actions_for_mode,
    validate_delivery_branch_name,
)
from app.agents.coding.lifecycle import (
    TaskOwnershipError,
    advance_coding_state_status,
    validate_task_ownership,
)
from app.agents.coding.review import (
    DeveloperReviewEngine,
    build_default_branch_name,
    build_default_commit_message,
    build_default_pr_body,
)
from app.agents.coding.verification import FunctionalVerificationEngine
from app.agents.coding.patch_builder import PatchBuilder, PatchValidator
from app.agents.coding.planner import (
    ImplementationPlanner,
    PlanValidationError,
    validate_coding_plan,
)
from app.agents.coding.selector import RepositoryFileSelector
from app.agents.coding.structure import RepositoryStructureAnalyzer
from app.agents.coding.understanding import (
    TaskUnderstandingEngine,
    evaluate_clarification,
)
from app.agents.coding.workspace import (
    RepositoryWorkspaceManager,
    WorkspaceError,
    compute_workspace_inventory_hashes,
)
from app.agents.events import runtime_event_publisher
from app.agents.nodes import BaseNode, check_cancelled
from app.agents.repo_intelligence.retriever import RetrievedEvidenceItem
from app.agents.state import AgentState
from app.core.config import settings
from app.mcp.security import scrub_secrets_from_text

logger = logging.getLogger("agent_runtime.agents.coding.nodes")


def _load_coding_state(state: AgentState) -> CodingAgentState | None:
    raw = (state.get("metadata") or {}).get("coding_agent")
    if isinstance(raw, dict):
        return CodingAgentState.model_validate(raw)
    return None


def _save_coding_state(
    state: AgentState,
    coding_state: CodingAgentState,
    *,
    formatted_context: str | None = None,
    evidence_items: list[dict[str, Any]] | None = None,
    clear_scratch: bool = False,
) -> dict[str, Any]:
    metadata = dict(state.get("metadata") or {})
    metadata["coding_agent"] = coding_state.model_dump(mode="json")
    if formatted_context is not None:
        metadata["coding_formatted_context"] = formatted_context
    if evidence_items is not None:
        metadata["coding_evidence_items"] = evidence_items
    if clear_scratch:
        metadata.pop("coding_formatted_context", None)
        metadata.pop("coding_evidence_items", None)
        metadata.pop("coding_dependencies", None)
        metadata.pop("coding_impact", None)
        metadata.pop("coding_pre_inventory_hashes", None)
        metadata.pop("pending_patch_approval", None)
        metadata.pop("pending_repair_approval", None)
        metadata.pop("coding_repair_base_snapshots", None)
    return metadata


def _is_post_planning_status(status: CodingTaskStatus) -> bool:
    return status in {
        CodingTaskStatus.AWAITING_APPROVAL,
        CodingTaskStatus.IMPLEMENTING,
        CodingTaskStatus.TESTING,
        CodingTaskStatus.REVIEWING,
        CodingTaskStatus.COMPLETED,
        CodingTaskStatus.REJECTED,
    }


async def _emit_coding_event(
    state: AgentState,
    *,
    event_type: str,
    stage: str,
    message: str,
    severity: str = "info",
    data: dict[str, Any] | None = None,
) -> None:
    run_id = str(state.get("run_id") or "")
    if not run_id:
        return
    await runtime_event_publisher.emit(
        run_id=run_id,
        event_type=event_type,
        workflow=str(state.get("command") or "coding"),
        stage=stage,
        severity=severity,
        message=message,
        correlation_id=str(state.get("correlation_id") or ""),
        data=data or {},
    )


class UnderstandTaskNode(BaseNode):
    """Initialize CodingTask and run TaskUnderstandingEngine."""

    name: ClassVar[str] = "understand_task"
    stage: ClassVar[str] = "understanding"
    title: ClassVar[str] = "Understand Coding Task"

    def __init__(self, engine: TaskUnderstandingEngine | None = None) -> None:
        self._engine = engine or TaskUnderstandingEngine()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error"):
            return {}

        existing = _load_coding_state(state)
        if existing is not None and _is_post_planning_status(existing.task.task_status):
            validate_task_ownership(
                task=existing.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
            return {}

        user_id = str(state.get("user_id") or "").strip()
        repo_id = str(state.get("repository_id") or "").strip()
        run_id = str(state.get("run_id") or "").strip()
        instruction = str(state.get("task_description") or "").strip()
        target_path = str(state.get("target_path") or "").strip()

        if not user_id:
            return {
                "error": {
                    "code": "CODING_USER_REQUIRED",
                    "message": "Coding Agent requires an authenticated user_id.",
                }
            }
        if not repo_id:
            return {
                "error": {
                    "code": "CODING_REPOSITORY_REQUIRED",
                    "message": "Coding Agent requires a valid repository_id.",
                }
            }
        if not instruction:
            return {
                "error": {
                    "code": "CODING_INSTRUCTION_REQUIRED",
                    "message": "Coding Agent requires a non-empty task instruction.",
                }
            }

        try:
            task = CodingTask(
                task_id=f"task-{run_id[:24] or uuid.uuid4().hex[:12]}",
                agent_run_id=run_id,
                repository_id=repo_id,
                user_id=user_id,
                instruction=instruction,
                target_path=target_path,
                commit_sha=str(state.get("commit_sha") or "").strip(),
            )
        except ValueError as exc:
            return {
                "error": {
                    "code": "CODING_TASK_INVALID",
                    "message": f"Invalid coding task input: {exc}",
                }
            }

        await _emit_coding_event(
            state,
            event_type="coding.understanding.started",
            stage=self.stage,
            message="Understanding developer coding task.",
            data={"task_id": task.task_id},
        )

        coding_state = CodingAgentState(task=task)
        coding_state = advance_coding_state_status(coding_state, CodingTaskStatus.UNDERSTANDING)

        try:
            understanding = await self._engine.understand(coding_state.task)
        except Exception as exc:
            logger.warning("Task understanding failed [run=%s]: %s", run_id, type(exc).__name__)
            return {
                "error": {
                    "code": getattr(exc, "code", "CODING_UNDERSTANDING_FAILED"),
                    "message": f"Task understanding failed: {type(exc).__name__}",
                }
            }

        coding_state = coding_state.model_copy(update={"understanding": understanding})
        await _emit_coding_event(
            state,
            event_type="coding.understanding.completed",
            stage=self.stage,
            message=f"Task classified as '{understanding.task_category.value}'.",
            data={
                "task_id": task.task_id,
                "category": understanding.task_category.value,
                "confidence_level": understanding.confidence_level,
            },
        )
        return {"metadata": _save_coding_state(state, coding_state)}


class RetrieveRepositoryContextNode(BaseNode):
    """Retrieve and classify grounded repository context via Hybrid RAG."""

    name: ClassVar[str] = "retrieve_repository_context"
    stage: ClassVar[str] = "context_retrieval"
    title: ClassVar[str] = "Retrieve Repository Context"

    def __init__(self, analyzer: RepositoryTaskAnalyzer | None = None) -> None:
        self._analyzer = analyzer or RepositoryTaskAnalyzer()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.understanding is None:
            return {
                "error": {
                    "code": "CODING_STATE_MISSING",
                    "message": "CodingAgentState or TaskUnderstanding missing before retrieval.",
                }
            }
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
        except TaskOwnershipError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        await _emit_coding_event(
            state,
            event_type="coding.analysis.started",
            stage=self.stage,
            message="Retrieving repository intelligence context.",
            data={"task_id": coding_state.task.task_id},
        )

        formatted_context = ""
        raw_items_dicts: list[dict[str, Any]] = []
        try:
            analysis, formatted_context, raw_items = await self._analyzer.retrieve_and_analyze_with_items(
                task=coding_state.task,
                understanding=coding_state.understanding,
            )
            raw_items_dicts = [
                it.model_dump(mode="json") if hasattr(it, "model_dump") else dict(it)
                for it in raw_items
            ]
        except Exception as exc:
            logger.warning(
                "Repository context retrieval degraded [run=%s]: %s",
                coding_state.task.agent_run_id,
                type(exc).__name__,
            )
            analysis = RepositoryAnalysis(
                repository_id=coding_state.task.repository_id,
                uncertain_files=[coding_state.task.target_path] if coding_state.task.target_path else [],
                degraded=True,
                degraded_reason=f"Context retrieval unavailable ({type(exc).__name__}).",
            )

        if analysis.degraded:
            await _emit_coding_event(
                state,
                event_type="coding.context.degraded",
                stage=self.stage,
                severity="warning",
                message="Repository intelligence context degraded; proceeding with explicit constraints.",
                data={"reason": analysis.degraded_reason or "degraded"},
            )

        updated = coding_state.model_copy(
            update={
                "repository_context_refs": analysis.evidence_refs,
                "repository_analysis": analysis,
                "relevant_files": list(analysis.confirmed_files),
                "context_degraded": analysis.degraded,
                "context_degraded_reason": analysis.degraded_reason,
            }
        )
        return {
            "metadata": _save_coding_state(
                state,
                updated,
                formatted_context=formatted_context,
                evidence_items=raw_items_dicts,
            )
        }


class AnalyzeTaskContextNode(BaseNode):
    """Evaluate clarification rules against task understanding and repository evidence."""

    name: ClassVar[str] = "analyze_task_context"
    stage: ClassVar[str] = "analysis"
    title: ClassVar[str] = "Analyze Task & Clarification Rules"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.understanding is None:
            return {
                "error": {
                    "code": "CODING_STATE_MISSING",
                    "message": "CodingAgentState missing before task analysis.",
                }
            }
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        clarification = evaluate_clarification(
            coding_state.understanding,
            analysis=coding_state.repository_analysis,
        )
        await _emit_coding_event(
            state,
            event_type="coding.analysis.completed",
            stage=self.stage,
            message=f"Repository analysis completed (clarification={clarification.status.value}).",
            data={
                "clarification_status": clarification.status.value,
                "confirmed_files_count": len(
                    coding_state.repository_analysis.confirmed_files
                    if coding_state.repository_analysis
                    else []
                ),
            },
        )

        if clarification.status == ClarificationStatus.REJECTED_UNSUPPORTED:
            rejected_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.REJECTED
            ).model_copy(
                update={
                    "clarification": clarification,
                    "final_summary": clarification.rejection_reason,
                }
            )
            return {
                "error": {
                    "code": "CODING_TASK_UNSUPPORTED",
                    "message": clarification.rejection_reason or "Coding task is unsupported.",
                },
                "result": CodingAgentResult(
                    task_id=rejected_state.task.task_id,
                    agent_run_id=rejected_state.task.agent_run_id,
                    repository_id=rejected_state.task.repository_id,
                    task_status=CodingTaskStatus.REJECTED,
                    implementation_summary=clarification.rejection_reason,
                    understanding=rejected_state.understanding,
                    clarification=clarification,
                    approval_status=ApprovalStatus.REJECTED,
                ).model_dump(mode="json"),
                "metadata": _save_coding_state(state, rejected_state),
            }

        if clarification.status == ClarificationStatus.CLARIFICATION_REQUIRED:
            await _emit_coding_event(
                state,
                event_type="coding.clarification.required",
                stage=self.stage,
                severity="warning",
                message="Developer clarification required before generating implementation plan.",
                data={"questions": [q.model_dump(mode="json") for q in clarification.questions]},
            )
            awaiting_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.AWAITING_APPROVAL
            ).model_copy(
                update={
                    "clarification": clarification,
                    "approval_status": ApprovalStatus.PENDING,
                    "final_summary": "Clarification required before implementation planning.",
                }
            )
            return {
                "pending_approval": {
                    "action": "coding_clarification_required",
                    "description": "Clarification required before creating an implementation plan.",
                    "risk_level": "medium",
                    "details": {
                        "task_id": awaiting_state.task.task_id,
                        "questions": [q.model_dump(mode="json") for q in clarification.questions],
                    },
                },
                "result": CodingAgentResult(
                    task_id=awaiting_state.task.task_id,
                    agent_run_id=awaiting_state.task.agent_run_id,
                    repository_id=awaiting_state.task.repository_id,
                    task_status=CodingTaskStatus.AWAITING_APPROVAL,
                    implementation_summary=awaiting_state.final_summary,
                    understanding=awaiting_state.understanding,
                    clarification=clarification,
                    approval_status=ApprovalStatus.PENDING,
                ).model_dump(mode="json"),
                "metadata": _save_coding_state(state, awaiting_state),
            }

        updated = coding_state.model_copy(update={"clarification": clarification})
        return {"metadata": _save_coding_state(state, updated)}


class CreateImplementationPlanNode(BaseNode):
    """Generate a grounded CodingPlan via ImplementationPlanner."""

    name: ClassVar[str] = "create_implementation_plan"
    stage: ClassVar[str] = "planning"
    title: ClassVar[str] = "Create Implementation Plan"

    def __init__(self, planner: ImplementationPlanner | None = None) -> None:
        self._planner = planner or ImplementationPlanner()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {
                "error": {
                    "code": "CODING_STATE_MISSING",
                    "message": "CodingAgentState missing understanding or repository analysis.",
                }
            }
        understanding = coding_state.understanding
        analysis = coding_state.repository_analysis
        if understanding is None or analysis is None:
            return {
                "error": {
                    "code": "CODING_STATE_MISSING",
                    "message": "CodingAgentState missing understanding or repository analysis.",
                }
            }
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
        except TaskOwnershipError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        await _emit_coding_event(
            state,
            event_type="coding.planning.started",
            stage=self.stage,
            message="Generating structured implementation plan.",
            data={"task_id": coding_state.task.task_id},
        )
        coding_state = advance_coding_state_status(coding_state, CodingTaskStatus.PLANNING)
        formatted_context = str((state.get("metadata") or {}).get("coding_formatted_context") or "")

        try:
            plan = await self._planner.create_plan(
                task=coding_state.task,
                understanding=understanding,
                analysis=analysis,
                formatted_context=formatted_context,
            )
        except Exception as exc:
            await _emit_coding_event(
                state,
                event_type="coding.planning.failed",
                stage=self.stage,
                severity="error",
                message=f"Implementation planning failed: {type(exc).__name__}",
                data={"code": getattr(exc, "code", "CODING_PLANNING_FAILED")},
            )
            return {
                "error": {
                    "code": getattr(exc, "code", "CODING_PLANNING_FAILED"),
                    "message": f"Implementation planning failed: {exc}",
                }
            }

        await _emit_coding_event(
            state,
            event_type="coding.planning.completed",
            stage=self.stage,
            message=f"Generated implementation plan '{plan.plan_id}' ({len(plan.implementation_steps)} steps).",
            data={
                "plan_id": plan.plan_id,
                "steps_count": len(plan.implementation_steps),
                "affected_files_count": len(plan.affected_files),
            },
        )

        coding_state = coding_state.model_copy(update={"current_plan": plan})
        return {"metadata": _save_coding_state(state, coding_state)}


class ValidatePlanNode(BaseNode):
    """Deterministically validate plan grounding and transition to awaiting_approval."""

    name: ClassVar[str] = "validate_plan"
    stage: ClassVar[str] = "plan_validation"
    title: ClassVar[str] = "Validate Implementation Plan"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "CodingAgentState missing."}}
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        if coding_state.current_plan is None or coding_state.repository_analysis is None:
            return {
                "error": {
                    "code": "CODING_PLAN_MISSING",
                    "message": "CodingPlan missing before validation.",
                }
            }

        errors = validate_coding_plan(coding_state.current_plan, coding_state.repository_analysis)
        if errors:
            raise PlanValidationError(errors)

        validated_state = coding_state.model_copy(
            update={
                "plan_validated": True,
                "plan_validation_errors": [],
            }
        )
        return {"metadata": _save_coding_state(state, validated_state)}


class AnalyzeRepositoryStructureNode(BaseNode):
    """Build framework-agnostic RepositoryStructureSummary from indexed metadata."""

    name: ClassVar[str] = "analyze_repository_structure"
    stage: ClassVar[str] = "structure_analysis"
    title: ClassVar[str] = "Analyze Repository Structure"

    def __init__(self, analyzer: RepositoryStructureAnalyzer | None = None) -> None:
        self._analyzer = analyzer or RepositoryStructureAnalyzer()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.repository_analysis is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "Repository analysis missing."}}
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        structure = await self._analyzer.analyze(
            task=coding_state.task,
            analysis=coding_state.repository_analysis,
        )
        await _emit_coding_event(
            state,
            event_type="coding.structure.completed",
            stage=self.stage,
            message=f"Analyzed repository structure (indexed={structure.indexed}).",
            data={"indexed": structure.indexed, "boundaries": structure.app_boundaries[:10]},
        )
        updated = coding_state.model_copy(update={"repository_structure": structure})
        return {"metadata": _save_coding_state(state, updated)}


class SelectRelevantFilesNode(BaseNode):
    """Score, rank, deduplicate, and select relevant repository files."""

    name: ClassVar[str] = "select_relevant_files"
    stage: ClassVar[str] = "file_selection"
    title: ClassVar[str] = "Select Relevant Files"

    def __init__(self, selector: RepositoryFileSelector | None = None) -> None:
        self._selector = selector or RepositoryFileSelector()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "CodingAgentState missing."}}
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        understanding = coding_state.understanding
        plan = coding_state.current_plan
        analysis = coding_state.repository_analysis
        structure = coding_state.repository_structure
        if understanding is None or plan is None or analysis is None or structure is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "Missing inputs for file selection."}}

        raw_items = (state.get("metadata") or {}).get("coding_evidence_items") or []
        evidence_items = [RetrievedEvidenceItem.model_validate(it) for it in raw_items]
        selection, merged_items = await self._selector.select_files(
            task=coding_state.task,
            understanding=understanding,
            plan=plan,
            analysis=analysis,
            structure=structure,
            evidence_items=evidence_items,
            allow_secondary_rag=not bool(evidence_items),
        )
        await _emit_coding_event(
            state,
            event_type="coding.file_selection.completed",
            stage=self.stage,
            message=selection.selection_summary,
            data={"selected_count": len(selection.selected_files)},
        )
        updated = coding_state.model_copy(
            update={
                "file_selection": selection,
                "relevant_files": [c.file_path for c in selection.selected_files],
            }
        )
        return {
            "metadata": _save_coding_state(
                state,
                updated,
                evidence_items=[it.model_dump(mode="json") for it in merged_items],
            )
        }


class AnalyzeDependenciesNode(BaseNode):
    """Analyze confirmed and inferred dependencies plus blast-radius impact."""

    name: ClassVar[str] = "analyze_dependencies"
    stage: ClassVar[str] = "dependency_analysis"
    title: ClassVar[str] = "Analyze Dependencies & Impact"

    def __init__(self, analyzer: RepositoryDependencyAnalyzer | None = None) -> None:
        self._analyzer = analyzer or RepositoryDependencyAnalyzer()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.file_selection is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "File selection missing."}}
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        raw_items = (state.get("metadata") or {}).get("coding_evidence_items") or []
        evidence_items = [RetrievedEvidenceItem.model_validate(it) for it in raw_items]
        deps, impact = self._analyzer.analyze(
            selection=coding_state.file_selection,
            evidence_items=evidence_items,
        )
        metadata = _save_coding_state(state, coding_state)
        metadata["coding_dependencies"] = [d.model_dump(mode="json") for d in deps]
        metadata["coding_impact"] = impact.model_dump(mode="json")
        return {"metadata": metadata}


class AssembleRepositoryContextNode(BaseNode):
    """Assemble bounded, secret-scrubbed RepositoryContextPackage."""

    name: ClassVar[str] = "assemble_repository_context"
    stage: ClassVar[str] = "context_assembly"
    title: ClassVar[str] = "Assemble Repository Context"

    def __init__(self, assembler: RepositoryContextAssembler | None = None) -> None:
        self._assembler = assembler or RepositoryContextAssembler()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "CodingAgentState missing."}}
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        understanding = coding_state.understanding
        plan = coding_state.current_plan
        structure = coding_state.repository_structure
        selection = coding_state.file_selection
        if understanding is None or plan is None or structure is None or selection is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "Missing inputs for context assembly."}}

        meta = state.get("metadata") or {}
        evidence_items = [
            RetrievedEvidenceItem.model_validate(it)
            for it in (meta.get("coding_evidence_items") or [])
        ]
        deps = [
            RepositoryDependency.model_validate(d)
            for d in (meta.get("coding_dependencies") or [])
        ]
        raw_impact = meta.get("coding_impact")
        impact = ImpactSummary.model_validate(raw_impact) if isinstance(raw_impact, dict) else ImpactSummary()

        pkg = self._assembler.assemble(
            task=coding_state.task,
            understanding=understanding,
            plan=plan,
            structure=structure,
            selection=selection,
            dependencies=deps,
            impact_summary=impact,
            evidence_items=evidence_items,
        )
        updated = coding_state.model_copy(update={"context_package": pkg})
        return {"metadata": _save_coding_state(state, updated, clear_scratch=True)}


class ValidateContextPackageNode(BaseNode):
    """Validate bounded RepositoryContextPackage and advance to awaiting_approval."""

    name: ClassVar[str] = "validate_context_package"
    stage: ClassVar[str] = "context_validation"
    title: ClassVar[str] = "Validate Context Package"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "CodingAgentState missing."}}
        if _is_post_planning_status(coding_state.task.task_status):
            return {}

        if coding_state.context_package is None:
            return {"error": {"code": "CODING_CONTEXT_MISSING", "message": "Context package missing."}}

        errors = validate_context_package(coding_state.context_package)
        if errors:
            return {
                "error": {
                    "code": "CODING_CONTEXT_INVALID",
                    "message": "; ".join(errors),
                }
            }

        awaiting_state = advance_coding_state_status(
            coding_state,
            CodingTaskStatus.AWAITING_APPROVAL,
        ).model_copy(
            update={
                "context_package_validated": True,
                "approval_status": ApprovalStatus.PENDING,
            }
        )
        return {"metadata": _save_coding_state(state, awaiting_state)}


class CodingApprovalGateNode(BaseNode):
    """Interrupt for human plan approval and resume cleanly upon decision."""

    name: ClassVar[str] = "approval_gate"
    stage: ClassVar[str] = "approval_gate"
    title: ClassVar[str] = "Coding Plan Approval Gate"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.current_plan is None:
            return {
                "error": {
                    "code": "CODING_PLAN_MISSING",
                    "message": "CodingPlan missing before approval gate.",
                }
            }

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
        except TaskOwnershipError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        decision = state.get("approval_decision")
        plan = coding_state.current_plan

        if not decision:
            await _emit_coding_event(
                state,
                event_type="coding.approval.required",
                stage=self.stage,
                severity="warning",
                message=f"Implementation plan '{plan.plan_id}' awaiting developer approval.",
                data={"plan_id": plan.plan_id, "affected_files": plan.affected_files},
            )
            return {
                "pending_approval": {
                    "action": "coding_plan_approval",
                    "description": f"Approve coding implementation plan ({plan.plan_id}).",
                    "risk_level": "high",
                    "resume_as_node": "validate_context_package",
                    "details": {
                        "task_id": coding_state.task.task_id,
                        "plan_id": plan.plan_id,
                        "summary": plan.summary,
                        "affected_files": plan.affected_files,
                        "uncertain_files": plan.uncertain_files,
                    },
                },
                "metadata": _save_coding_state(state, coding_state),
            }

        if not decision.get("approved"):
            reason = str(decision.get("reason") or "Coding plan rejected by reviewer.")
            rejected_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.REJECTED
            ).model_copy(
                update={
                    "approval_status": ApprovalStatus.REJECTED,
                    "final_summary": f"Coding plan rejected: {reason}",
                }
            )
            result = CodingAgentResult(
                task_id=rejected_state.task.task_id,
                agent_run_id=rejected_state.task.agent_run_id,
                repository_id=rejected_state.task.repository_id,
                task_status=CodingTaskStatus.REJECTED,
                implementation_summary=rejected_state.final_summary,
                understanding=rejected_state.understanding,
                clarification=rejected_state.clarification,
                plan=plan,
                file_selection=rejected_state.file_selection,
                context_package=rejected_state.context_package,
                approval_status=ApprovalStatus.REJECTED,
                unresolved_issues=[reason],
            )
            return {
                "pending_approval": None,
                "is_cancelled": True,
                "error": {
                    "code": "APPROVAL_REJECTED",
                    "message": f"Coding plan '{plan.plan_id}' was rejected: {reason}",
                    "detail": {"plan_id": plan.plan_id, "reason": reason},
                },
                "result": result.model_dump(mode="json"),
                "metadata": _save_coding_state(state, rejected_state),
            }

        if coding_state.generated_artifact is not None and coding_state.task.task_status in {
            CodingTaskStatus.REVIEWING,
            CodingTaskStatus.TESTING,
            CodingTaskStatus.COMPLETED,
        }:
            return {}

        plan_approval_ref = str(
            decision.get("approval_id")
            or decision.get("mcp_approval_id")
            or f"plan-appr-{plan.plan_id}"
        )
        consumed = list(dict.fromkeys([*coding_state.consumed_approval_ids, plan_approval_ref]))
        approved_state = advance_coding_state_status(
            coding_state, CodingTaskStatus.IMPLEMENTING
        ).model_copy(
            update={
                "approval_status": ApprovalStatus.APPROVED,
                "plan_approval_ref": plan_approval_ref,
                "consumed_approval_ids": consumed,
                "final_summary": (
                    f"Implementation plan '{plan.plan_id}' approved; proceeding to code generation."
                ),
            }
        )
        return {
            "pending_approval": None,
            "approval_decision": None,
            "metadata": _save_coding_state(state, approved_state),
        }


class GenerateCodeNode(BaseNode):
    """Generate structured code changes after plan approval (never writes files)."""

    name: ClassVar[str] = "generate_code"
    stage: ClassVar[str] = "code_generation"
    title: ClassVar[str] = "Generate Code Changes"

    def __init__(self, engine: CodeGenerationEngine | None = None) -> None:
        self._engine = engine or CodeGenerationEngine()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "CodingAgentState missing."}}
        if coding_state.generated_artifact is not None:
            return {}

        understanding = coding_state.understanding
        plan = coding_state.current_plan
        pkg = coding_state.context_package
        if understanding is None or plan is None or pkg is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "Missing inputs for code generation."}}

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
        except TaskOwnershipError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        await _emit_coding_event(
            state,
            event_type="coding.generation.started",
            stage=self.stage,
            message=f"Generating proposed code changes for plan '{plan.plan_id}'.",
            data={"plan_id": plan.plan_id},
        )

        raw_snapshots = (state.get("metadata") or {}).get("coding_base_snapshots")
        base_snapshots = raw_snapshots if isinstance(raw_snapshots, dict) else {}

        try:
            artifact = await self._engine.generate(
                task=coding_state.task,
                understanding=understanding,
                plan=plan,
                context_package=pkg,
                base_snapshots=base_snapshots,
            )
        except Exception as exc:
            await _emit_coding_event(
                state,
                event_type="coding.generation.failed",
                stage=self.stage,
                severity="error",
                message=f"Code generation failed: {type(exc).__name__}",
                data={"code": getattr(exc, "code", "CODING_GENERATION_FAILED")},
            )
            return {
                "error": {
                    "code": getattr(exc, "code", "CODING_GENERATION_FAILED"),
                    "message": f"Code generation failed: {exc}",
                }
            }

        if artifact.generation_status == GenerationStatus.CONTEXT_INSUFFICIENT:
            await _emit_coding_event(
                state,
                event_type="coding.generation.context_insufficient",
                stage=self.stage,
                severity="warning",
                message="Insufficient repository context to generate code changes.",
                data={"artifact_id": artifact.artifact_id},
            )

        updated = coding_state.model_copy(update={"generated_artifact": artifact})
        return {"metadata": _save_coding_state(state, updated)}


class ValidateGeneratedChangesNode(BaseNode):
    """Run non-executing structural & syntax checks on generated changes."""

    name: ClassVar[str] = "validate_generated_changes"
    stage: ClassVar[str] = "generation_validation"
    title: ClassVar[str] = "Validate Generated Changes"

    def __init__(self, validator: CodeGenerationValidator | None = None) -> None:
        self._validator = validator or CodeGenerationValidator()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.generated_artifact is None or coding_state.current_plan is None:
            return {"error": {"code": "CODING_ARTIFACT_MISSING", "message": "Generated artifact missing."}}
        if coding_state.task.task_status in {
            CodingTaskStatus.REVIEWING,
            CodingTaskStatus.TESTING,
            CodingTaskStatus.COMPLETED,
        } and coding_state.generation_result is not None:
            return {}

        artifact = coding_state.generated_artifact
        if artifact.generation_status == GenerationStatus.CONTEXT_INSUFFICIENT:
            return {}

        validated_changes, errs = self._validator.validate_changes(
            changes=artifact.changes,
            plan=coding_state.current_plan,
        )
        new_status = GenerationStatus.REJECTED if errs else GenerationStatus.STRUCTURALLY_VALIDATED
        updated_artifact = artifact.model_copy(
            update={
                "changes": validated_changes,
                "generation_status": new_status,
                "unresolved_issues": list(dict.fromkeys([*artifact.unresolved_issues, *errs])),
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.generation.validated",
            stage=self.stage,
            message=f"Validated {len(validated_changes)} generated change(s) (errors={len(errs)}).",
            data={"artifact_id": artifact.artifact_id, "errors_count": len(errs)},
        )
        updated = coding_state.model_copy(update={"generated_artifact": updated_artifact})
        return {"metadata": _save_coding_state(state, updated)}


class BuildPatchesNode(BaseNode):
    """Build isolated unified diff artifacts without writing to repository workspace."""

    name: ClassVar[str] = "build_patches"
    stage: ClassVar[str] = "patch_building"
    title: ClassVar[str] = "Build Controlled Patches"

    def __init__(self, builder: PatchBuilder | None = None) -> None:
        self._builder = builder or PatchBuilder()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.generated_artifact is None:
            return {"error": {"code": "CODING_ARTIFACT_MISSING", "message": "Generated artifact missing."}}
        if coding_state.task.task_status in {
            CodingTaskStatus.REVIEWING,
            CodingTaskStatus.TESTING,
            CodingTaskStatus.COMPLETED,
        } and coding_state.generation_result is not None:
            return {}

        artifact = coding_state.generated_artifact
        if artifact.generation_status == GenerationStatus.CONTEXT_INSUFFICIENT:
            return {}

        await _emit_coding_event(
            state,
            event_type="coding.patch.building_started",
            stage=self.stage,
            message=f"Building unified diff patches for {len(artifact.changes)} change(s).",
            data={"artifact_id": artifact.artifact_id},
        )
        meta = state.get("metadata") or {}
        base_snapshots = meta.get("coding_base_snapshots") if isinstance(meta.get("coding_base_snapshots"), dict) else {}
        expected_hashes = meta.get("coding_expected_base_hashes") if isinstance(meta.get("coding_expected_base_hashes"), dict) else {}

        patched_changes, patch_errs = self._builder.build_patches(
            changes=artifact.changes,
            base_snapshots=base_snapshots,
            expected_base_hashes=expected_hashes,
        )
        updated_artifact = artifact.model_copy(
            update={
                "changes": patched_changes,
                "unresolved_issues": list(dict.fromkeys([*artifact.unresolved_issues, *patch_errs])),
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.patch.building_completed",
            stage=self.stage,
            message=f"Built {len(patched_changes)} patch artifact(s) (errors={len(patch_errs)}).",
            data={"artifact_id": artifact.artifact_id, "errors_count": len(patch_errs)},
        )
        updated = coding_state.model_copy(update={"generated_artifact": updated_artifact})
        return {"metadata": _save_coding_state(state, updated)}


class ValidatePatchesNode(BaseNode):
    """Validate patch syntax, paths, base hashes, and bounds before review."""

    name: ClassVar[str] = "validate_patches"
    stage: ClassVar[str] = "patch_validation"
    title: ClassVar[str] = "Validate Controlled Patches"

    def __init__(self, validator: PatchValidator | None = None) -> None:
        self._validator = validator or PatchValidator()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.generated_artifact is None or coding_state.current_plan is None:
            return {"error": {"code": "CODING_ARTIFACT_MISSING", "message": "Generated artifact missing."}}
        if coding_state.task.task_status in {
            CodingTaskStatus.REVIEWING,
            CodingTaskStatus.TESTING,
            CodingTaskStatus.COMPLETED,
        } and coding_state.generation_result is not None:
            return {}

        artifact = coding_state.generated_artifact
        if artifact.generation_status == GenerationStatus.CONTEXT_INSUFFICIENT:
            return {}

        meta = state.get("metadata") or {}
        base_snapshots = meta.get("coding_base_snapshots") if isinstance(meta.get("coding_base_snapshots"), dict) else {}

        results = self._validator.validate(
            changes=artifact.changes,
            plan=coding_state.current_plan,
            base_snapshots=base_snapshots,
        )
        all_valid = bool(results) and all(r.is_valid for r in results)
        final_changes = [
            ch.model_copy(update={"validation_status": res.validation_status})
            for ch, res in zip(artifact.changes, results, strict=False)
        ]
        if not all_valid:
            await _emit_coding_event(
                state,
                event_type="coding.patch.rejected",
                stage=self.stage,
                severity="warning",
                message="One or more generated patches failed validation.",
                data={"artifact_id": artifact.artifact_id},
            )

        updated_artifact = artifact.model_copy(
            update={
                "changes": final_changes,
                "generation_status": (
                    GenerationStatus.READY_FOR_REVIEW if all_valid else GenerationStatus.REJECTED
                ),
            }
        )
        updated = coding_state.model_copy(
            update={
                "generated_artifact": updated_artifact,
                "patch_validation_results": results,
            }
        )
        return {"metadata": _save_coding_state(state, updated)}


class PrepareReviewResultNode(BaseNode):
    """Assemble final unapplied CodeGenerationResult and CodingAgentResult for developer review."""

    name: ClassVar[str] = "prepare_review_result"
    stage: ClassVar[str] = "review_preparation"
    title: ClassVar[str] = "Prepare Review Package"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.generated_artifact is None or coding_state.current_plan is None:
            return {"error": {"code": "CODING_ARTIFACT_MISSING", "message": "Generated artifact missing."}}
        if coding_state.task.task_status in {
            CodingTaskStatus.REVIEWING,
            CodingTaskStatus.TESTING,
            CodingTaskStatus.COMPLETED,
        } and coding_state.generation_result is not None:
            return {}

        artifact = coding_state.generated_artifact
        plan = coding_state.current_plan
        val_results = coding_state.patch_validation_results
        gen_status = artifact.generation_status

        unresolved = list(artifact.unresolved_issues)
        unresolved.append("Patches are unapplied; functional verification in the Docker Sandbox is pending.")
        unresolved = list(dict.fromkeys(unresolved))

        code_changes = [
            CodeChange(
                file_path=ch.file_path,
                operation=ch.operation,
                change_summary=ch.change_summary,
                diff_ref=ch.patch_content[:16_000],
                validation_status=(
                    ChangeValidationStatus.VALIDATED
                    if ch.validation_status == GenerationStatus.READY_FOR_REVIEW
                    else ChangeValidationStatus.REJECTED
                ),
            )
            for ch in artifact.changes
        ]

        gen_result = CodeGenerationResult(
            task_id=coding_state.task.task_id,
            agent_run_id=coding_state.task.agent_run_id,
            repository_id=coding_state.task.repository_id,
            generation_status=gen_status,
            generated_artifact_ref=artifact.artifact_id,
            generated_changes=artifact.changes,
            validation_results=val_results,
            unresolved_issues=unresolved,
            functional_verification_pending=True,
            summary=artifact.generation_summary,
        )

        review_state = advance_coding_state_status(
            coding_state, CodingTaskStatus.REVIEWING
        ).model_copy(
            update={
                "proposed_changes": code_changes,
                "generation_result": gen_result,
                "functional_verification_pending": True,
                "final_summary": (
                    f"{artifact.generation_summary} "
                    "(Unapplied patches ready for developer review; functional tests not yet executed.)"
                ),
            }
        )

        await _emit_coding_event(
            state,
            event_type="coding.review.prepared",
            stage=self.stage,
            message=f"Prepared {len(code_changes)} unapplied change(s) for developer review.",
            data={"artifact_id": artifact.artifact_id, "generation_status": gen_status.value},
        )

        result = CodingAgentResult(
            task_id=review_state.task.task_id,
            agent_run_id=review_state.task.agent_run_id,
            repository_id=review_state.task.repository_id,
            task_status=CodingTaskStatus.REVIEWING,
            implementation_summary=review_state.final_summary,
            understanding=review_state.understanding,
            clarification=review_state.clarification,
            plan=plan,
            file_selection=review_state.file_selection,
            context_package=review_state.context_package,
            generated_artifact=artifact,
            patch_validation_results=val_results,
            generation_result=gen_result,
            functional_verification_pending=True,
            changed_files=code_changes,
            unresolved_issues=unresolved,
            approval_status=ApprovalStatus.APPROVED,
            iteration_count=review_state.iteration_count,
        )
        return {
            "pending_approval": None,
            "result": result.model_dump(mode="json"),
            "metadata": _save_coding_state(state, review_state, clear_scratch=True),
        }


def _parse_optional_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


class PatchApprovalGateNode(BaseNode):
    """Mandatory human approval boundary distinguishing PATCH approval from PLAN approval."""

    name: ClassVar[str] = "patch_approval_gate"
    stage: ClassVar[str] = "patch_approval_gate"
    title: ClassVar[str] = "Coding Patch Approval Gate"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.generated_artifact is None:
            return {"error": {"code": "CODING_ARTIFACT_MISSING", "message": "Generated artifact missing."}}

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
        except TaskOwnershipError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        if coding_state.patches_applied or coding_state.task.task_status in {
            CodingTaskStatus.TESTING,
            CodingTaskStatus.COMPLETED,
        }:
            return {}

        artifact = coding_state.generated_artifact
        val_results = coding_state.patch_validation_results
        if (
            artifact.generation_status != GenerationStatus.READY_FOR_REVIEW
            or not artifact.changes
            or not val_results
            or any(not r.is_valid for r in val_results)
        ):
            await _emit_coding_event(
                state,
                event_type="coding.patch.application_blocked",
                stage=self.stage,
                severity="warning",
                message="Generated patches are not READY_FOR_REVIEW; skipping file operations.",
                data={"artifact_id": artifact.artifact_id, "generation_status": artifact.generation_status.value},
            )
            return {}

        meta = dict(state.get("metadata") or {})
        pending_meta = meta.get("pending_patch_approval")
        decision = state.get("approval_decision")

        risk_cats, risk_paths = classify_risk_sensitive_changes(artifact.changes)
        deletions = [ch.file_path for ch in artifact.changes if ch.operation == CodeChangeOperation.DELETE]

        if not decision:
            if not isinstance(pending_meta, dict) or pending_meta.get("artifact_id") != artifact.artifact_id:
                patch_approval_id = f"patch-appr-{uuid.uuid4().hex[:12]}"
                change_hashes = {
                    ch.change_id: compute_change_patch_hash(ch) for ch in artifact.changes
                }
                base_hashes = {
                    ch.file_path: ch.base_content_hash
                    for ch in artifact.changes
                    if ch.base_content_hash
                }
                expires_at_iso = (
                    datetime.now(UTC)
                    + timedelta(seconds=max(60, int(settings.coding_patch_approval_ttl_seconds)))
                ).isoformat()
                pending_meta = {
                    "approval_id": patch_approval_id,
                    "artifact_id": artifact.artifact_id,
                    "approved_change_hashes": change_hashes,
                    "approved_base_hashes": base_hashes,
                    "risk_sensitive_categories": [c.value for c in risk_cats],
                    "risk_sensitive_files": risk_paths,
                    "deletions": deletions,
                    "expires_at": expires_at_iso,
                }
                meta["pending_patch_approval"] = pending_meta

            patch_approval_id = str(pending_meta["approval_id"])
            updated_state = coding_state.model_copy(
                update={"patch_approval_status": ApprovalStatus.PENDING}
            )
            meta["coding_agent"] = updated_state.model_dump(mode="json")

            await _emit_coding_event(
                state,
                event_type="coding.patch_approval.required",
                stage=self.stage,
                severity="warning",
                message=(
                    f"Patch artifact '{artifact.artifact_id}' ({len(artifact.changes)} change(s)) "
                    "awaiting explicit patch approval before workspace writes."
                ),
                data={
                    "approval_id": patch_approval_id,
                    "artifact_id": artifact.artifact_id,
                    "files": [ch.file_path for ch in artifact.changes],
                    "risk_sensitive_categories": [c.value for c in risk_cats],
                    "deletions": deletions,
                },
            )
            return {
                "pending_approval": {
                    "action": "coding_patch_approval",
                    "approval_id": patch_approval_id,
                    "description": (
                        f"Approve applying {len(artifact.changes)} validated patch(es) "
                        f"from artifact '{artifact.artifact_id}' to repository workspace."
                    ),
                    "risk_level": "critical" if (risk_cats or deletions) else "high",
                    "resume_as_node": "prepare_review_result",
                    "details": {
                        "approval_scope": ApprovalScope.PATCH.value,
                        "task_id": coding_state.task.task_id,
                        "artifact_id": artifact.artifact_id,
                        "files": [ch.file_path for ch in artifact.changes],
                        "operations": [
                            {"change_id": ch.change_id, "file_path": ch.file_path, "operation": ch.operation.value}
                            for ch in artifact.changes
                        ],
                        "risk_sensitive_categories": [c.value for c in risk_cats],
                        "risk_sensitive_files": risk_paths,
                        "deletions": deletions,
                        "requires_explicit_risk_approval": bool(risk_cats or deletions),
                        "patch_hashes": pending_meta["approved_change_hashes"],
                    },
                },
                "metadata": meta,
            }

        # Reject path
        if not decision.get("approved"):
            reason = str(decision.get("reason") or "Patch application rejected by reviewer.")
            rejected_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.REJECTED
            ).model_copy(
                update={
                    "patch_approval_status": ApprovalStatus.REJECTED,
                    "patches_applied": False,
                    "final_summary": f"Patch application rejected: {reason}",
                }
            )
            meta["coding_agent"] = rejected_state.model_dump(mode="json")
            meta.pop("pending_patch_approval", None)
            await _emit_coding_event(
                state,
                event_type="coding.patch_approval.rejected",
                stage=self.stage,
                severity="warning",
                message=f"Patch approval rejected: {scrub_secrets_from_text(reason)[:240]}",
                data={"artifact_id": artifact.artifact_id},
            )
            result = CodingAgentResult(
                task_id=rejected_state.task.task_id,
                agent_run_id=rejected_state.task.agent_run_id,
                repository_id=rejected_state.task.repository_id,
                task_status=CodingTaskStatus.REJECTED,
                implementation_summary=rejected_state.final_summary,
                understanding=rejected_state.understanding,
                clarification=rejected_state.clarification,
                plan=rejected_state.current_plan,
                file_selection=rejected_state.file_selection,
                context_package=rejected_state.context_package,
                generated_artifact=artifact,
                patch_validation_results=val_results,
                generation_result=rejected_state.generation_result,
                patch_approval_status=ApprovalStatus.REJECTED,
                patches_applied=False,
                functional_verification_pending=True,
                approval_status=rejected_state.approval_status,
                unresolved_issues=[reason],
            )
            return {
                "pending_approval": None,
                "approval_decision": None,
                "is_cancelled": True,
                "error": {
                    "code": "APPROVAL_REJECTED",
                    "message": f"Patch artifact '{artifact.artifact_id}' was rejected: {reason}",
                    "detail": {"artifact_id": artifact.artifact_id, "reason": reason},
                },
                "result": result.model_dump(mode="json"),
                "metadata": meta,
            }

        # Enforce distinct PATCH approval binding (cannot infer from prior plan approval)
        dec_action = str(decision.get("pending_action") or "").strip()
        dec_scope = str(decision.get("approval_scope") or "").strip().lower()
        dec_id = str(decision.get("approval_id") or decision.get("mcp_approval_id") or "").strip()

        if dec_scope == ApprovalScope.PLAN.value or dec_action == "coding_plan_approval":
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "PATCH_APPROVAL_WRONG_SCOPE",
                    "message": "Plan approval cannot authorize workspace file modifications.",
                },
            }

        if dec_id and dec_id in coding_state.consumed_approval_ids:
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "PATCH_APPROVAL_ALREADY_CONSUMED",
                    "message": "Approval decision was already consumed by an earlier stage.",
                },
            }

        expected_id = str((pending_meta or {}).get("approval_id") or "").strip()
        if expected_id:
            if not dec_id or dec_id != expected_id:
                return {
                    "pending_approval": None,
                    "approval_decision": None,
                    "error": {
                        "code": "PATCH_APPROVAL_ID_MISMATCH",
                        "message": "Approval ID does not match active patch approval request.",
                    },
                }
        elif not (dec_scope == ApprovalScope.PATCH.value and dec_id and decision.get("artifact_id") == artifact.artifact_id):
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "PATCH_APPROVAL_MISSING",
                    "message": "Valid patch-scoped approval record is required before workspace writes.",
                },
            }

        if decision.get("repository_id") and str(decision.get("repository_id")).strip().lower() != coding_state.task.repository_id.lower():
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "PATCH_APPROVAL_SCOPE_MISMATCH",
                    "message": "Patch approval repository_id does not match CodingTask.",
                },
            }
        if decision.get("agent_run_id") and str(decision.get("agent_run_id")).strip() != coding_state.task.agent_run_id:
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "PATCH_APPROVAL_SCOPE_MISMATCH",
                    "message": "Patch approval agent_run_id does not match CodingTask.",
                },
            }

        snap_hashes = (
            dict((pending_meta or {}).get("approved_change_hashes") or {})
            if isinstance(pending_meta, dict) and pending_meta.get("approved_change_hashes")
            else dict(decision.get("approved_change_hashes") or {ch.change_id: compute_change_patch_hash(ch) for ch in artifact.changes})
        )
        snap_base_hashes = (
            dict((pending_meta or {}).get("approved_base_hashes") or {})
            if isinstance(pending_meta, dict) and pending_meta.get("approved_base_hashes") is not None
            else dict(decision.get("approved_base_hashes") or {ch.file_path: ch.base_content_hash for ch in artifact.changes if ch.base_content_hash})
        )
        expires_at = _parse_optional_dt((pending_meta or {}).get("expires_at") if isinstance(pending_meta, dict) else None) or _parse_optional_dt(
            decision.get("expires_at")
        )
        decided_at = _parse_optional_dt(decision.get("decided_at")) or datetime.now(UTC)

        try:
            approval_record = PatchApprovalRecord(
                approval_id=dec_id,
                approval_scope=ApprovalScope.PATCH,
                user_id=coding_state.task.user_id,
                repository_id=coding_state.task.repository_id,
                agent_run_id=coding_state.task.agent_run_id,
                task_id=coding_state.task.task_id,
                plan_id=coding_state.current_plan.plan_id if coding_state.current_plan else "plan-unknown",
                artifact_id=artifact.artifact_id,
                approved=True,
                approved_change_hashes=snap_hashes,
                approved_base_hashes=snap_base_hashes,
                risk_sensitive_categories=[RiskSensitiveCategory(c) for c in risk_cats],
                explicit_risk_acknowledged=bool(decision.get("explicit_risk_acknowledged", False)),
                allow_deletions=bool(decision.get("allow_deletions", False)),
                actor_id=str(decision.get("actor_id") or "").strip(),
                reason=str(decision.get("reason") or "")[:1000],
                decided_at=decided_at,
                expires_at=expires_at,
                revoked=bool(decision.get("revoked", False)),
            )
            PatchApprovalValidator().validate_approval(
                approval=approval_record,
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                artifact=artifact,
                consumed_approval_ids=coding_state.consumed_approval_ids,
            )
        except (PatchApprovalValidationError, Exception) as exc:
            err_code = getattr(exc, "code", "PATCH_APPROVAL_INVALID")
            err_msg = scrub_secrets_from_text(str(exc))[:500]
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {"code": str(err_code), "message": err_msg},
            }

        consumed = list(dict.fromkeys([*coding_state.consumed_approval_ids, dec_id]))
        implementing_state = advance_coding_state_status(
            coding_state, CodingTaskStatus.IMPLEMENTING
        ).model_copy(
            update={
                "patch_approval_status": ApprovalStatus.APPROVED,
                "patch_approval_record": approval_record,
                "consumed_approval_ids": consumed,
                "final_summary": (
                    f"Patch artifact '{artifact.artifact_id}' approved; validating workspace for controlled writes."
                ),
            }
        )
        meta["coding_agent"] = implementing_state.model_dump(mode="json")
        meta.pop("pending_patch_approval", None)
        await _emit_coding_event(
            state,
            event_type="coding.patch_approval.granted",
            stage=self.stage,
            message=f"Patch approval '{dec_id}' granted for artifact '{artifact.artifact_id}'.",
            data={"approval_id": dec_id, "artifact_id": artifact.artifact_id},
        )
        return {
            "pending_approval": None,
            "approval_decision": None,
            "metadata": meta,
        }


class ValidateWorkspaceNode(BaseNode):
    """Authorize, validate revision, and prepare isolated run workspace before writing."""

    name: ClassVar[str] = "validate_workspace"
    stage: ClassVar[str] = "workspace_validation"
    title: ClassVar[str] = "Validate Controlled Workspace"

    def __init__(self, workspace_manager: RepositoryWorkspaceManager | None = None) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.generated_artifact is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "Coding state missing."}}
        if coding_state.patches_applied or coding_state.task.task_status in {
            CodingTaskStatus.TESTING,
            CodingTaskStatus.COMPLETED,
        }:
            return {}

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
            PatchApprovalValidator().validate_approval(
                approval=coding_state.patch_approval_record,
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                artifact=coding_state.generated_artifact,
            )
            async with self._workspace_manager.acquire_session(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                expected_base_revision=coding_state.task.commit_sha or "",
                correlation_id=str(state.get("correlation_id") or ""),
            ) as desc:
                pre_inventory = compute_workspace_inventory_hashes(desc.workspace_path)
        except (TaskOwnershipError, PatchApprovalValidationError, WorkspaceError) as exc:
            safe_msg = scrub_secrets_from_text(str(exc))[:500]
            await _emit_coding_event(
                state,
                event_type="coding.workspace.validation_failed",
                stage=self.stage,
                severity="error",
                message=safe_msg,
                data={"code": getattr(exc, "code", "WORKSPACE_VALIDATION_FAILED")},
            )
            return {"error": {"code": getattr(exc, "code", "WORKSPACE_VALIDATION_FAILED"), "message": safe_msg}}

        meta = dict(state.get("metadata") or {})
        meta["coding_pre_inventory_hashes"] = pre_inventory
        await _emit_coding_event(
            state,
            event_type="coding.workspace.validated",
            stage=self.stage,
            message=f"Validated isolated workspace for repository '{desc.repository_id}'.",
            data={"repository_id": desc.repository_id, "tracked_files": len(pre_inventory)},
        )
        return {"metadata": meta}


class ApplyFileOperationsNode(BaseNode):
    """Apply validated, approved file operations safely via ControlledFileOperationsEngine."""

    name: ClassVar[str] = "apply_file_operations"
    stage: ClassVar[str] = "file_operations"
    title: ClassVar[str] = "Apply Controlled File Operations"

    def __init__(
        self,
        *,
        workspace_manager: RepositoryWorkspaceManager | None = None,
        operations_engine: ControlledFileOperationsEngine | None = None,
    ) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()
        self._engine = operations_engine or ControlledFileOperationsEngine()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.generated_artifact is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "Coding state missing."}}

        if (
            coding_state.workspace_batch is not None
            and coding_state.workspace_batch.batch_status == BatchOperationStatus.SUCCEEDED
        ):
            return {}

        artifact = coding_state.generated_artifact
        approval = coding_state.patch_approval_record
        if approval is None:
            return {"error": {"code": "PATCH_APPROVAL_MISSING", "message": "Missing PatchApprovalRecord."}}

        batch_id = f"batch-{coding_state.task.task_id}-{uuid.uuid4().hex[:8]}"[:64]
        batch = self._engine.build_operation_batch(
            batch_id=batch_id,
            task=coding_state.task,
            artifact=artifact,
            approval=approval,
        )
        prior_map = {}
        if coding_state.workspace_batch is not None:
            for r in coding_state.workspace_batch.results:
                if r.idempotency_key:
                    prior_map[r.idempotency_key] = r

        try:
            async with self._workspace_manager.acquire_session(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                expected_base_revision=coding_state.task.commit_sha or "",
                correlation_id=str(state.get("correlation_id") or ""),
            ) as desc:
                completed_batch, audits, errs = self._engine.execute_batch(
                    batch=batch,
                    workspace=desc,
                    task=coding_state.task,
                    actor_user_id=str(state.get("user_id") or ""),
                    artifact=artifact,
                    approval=approval,
                    consumed_approval_ids=coding_state.consumed_approval_ids,
                    prior_results_by_idempotency=prior_map,
                    rollback_on_failure=True,
                    cancellation_check=lambda: bool(state.get("is_cancelled")),
                )
        except (PatchApprovalValidationError, WorkspaceError) as exc:
            safe_msg = scrub_secrets_from_text(str(exc))[:500]
            return {"error": {"code": getattr(exc, "code", "FILE_OPERATION_ERROR"), "message": safe_msg}}

        applied_ids = list(
            dict.fromkeys(
                [
                    *coding_state.applied_operation_ids,
                    *[r.operation_id for r in completed_batch.results if r.status == FileOperationStatus.APPLIED],
                ]
            )
        )
        updated = coding_state.model_copy(
            update={
                "workspace_batch": completed_batch,
                "operation_audit_records": audits,
                "applied_operation_ids": applied_ids,
            }
        )
        if errs:
            updated = updated.model_copy(
                update={
                    "errors": [
                        *updated.errors,
                        *[{"code": "FILE_OPERATION_ERROR", "message": e[:500]} for e in errs],
                    ]
                }
            )
        await _emit_coding_event(
            state,
            event_type="coding.file_operations.batch_executed",
            stage=self.stage,
            severity="info" if completed_batch.batch_status == BatchOperationStatus.SUCCEEDED else "warning",
            message=f"File operations batch completed with status '{completed_batch.batch_status.value}'.",
            data={
                "batch_id": completed_batch.batch_id,
                "batch_status": completed_batch.batch_status.value,
                "operation_count": len(completed_batch.results),
            },
        )
        return {"metadata": _save_coding_state(state, updated)}


class VerifyAppliedChangesNode(BaseNode):
    """Non-executing post-write hash, presence, absence, and confinement verification."""

    name: ClassVar[str] = "verify_applied_changes"
    stage: ClassVar[str] = "workspace_verification"
    title: ClassVar[str] = "Verify Applied Workspace Changes"

    def __init__(
        self,
        *,
        workspace_manager: RepositoryWorkspaceManager | None = None,
        verifier: WorkspaceVerifier | None = None,
    ) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()
        self._verifier = verifier or WorkspaceVerifier()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.workspace_batch is None:
            return {"error": {"code": "CODING_BATCH_MISSING", "message": "WorkspaceOperationBatch missing."}}

        pre_inv = (state.get("metadata") or {}).get("coding_pre_inventory_hashes")
        pre_inventory = pre_inv if isinstance(pre_inv, dict) else {}

        try:
            async with self._workspace_manager.acquire_session(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                expected_base_revision=coding_state.task.commit_sha or "",
                correlation_id=str(state.get("correlation_id") or ""),
            ) as desc:
                report = self._verifier.verify(
                    workspace=desc,
                    batch=coding_state.workspace_batch,
                    pre_inventory_hashes=pre_inventory,
                )
        except WorkspaceError as exc:
            safe_msg = scrub_secrets_from_text(str(exc))[:500]
            return {"error": {"code": getattr(exc, "code", "WORKSPACE_VERIFY_FAILED"), "message": safe_msg}}

        updated = coding_state.model_copy(update={"workspace_verification": report})
        await _emit_coding_event(
            state,
            event_type=(
                "coding.workspace.verified" if report.workspace_verified else "coding.workspace.verification_failed"
            ),
            stage=self.stage,
            severity="info" if report.workspace_verified else "warning",
            message=report.summary,
            data={"workspace_verified": report.workspace_verified},
        )
        return {"metadata": _save_coding_state(state, updated)}


class RecordOperationResultsNode(BaseNode):
    """Persist sanitized operation audits and assemble final Step 18.5 CodingAgentResult."""

    name: ClassVar[str] = "record_operation_results"
    stage: ClassVar[str] = "operation_recording"
    title: ClassVar[str] = "Record Operation Results"

    def __init__(self, edit_boundary: ControlledCodeEditBoundary | None = None) -> None:
        self._boundary = edit_boundary or ControlledCodeEditBoundary()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.workspace_batch is None:
            return {"error": {"code": "CODING_BATCH_MISSING", "message": "WorkspaceOperationBatch missing."}}

        batch = coding_state.workspace_batch
        verification = coding_state.workspace_verification
        audits = coding_state.operation_audit_records

        await self._boundary.persist_operation_audits(
            task=coding_state.task,
            actor_user_id=str(state.get("user_id") or ""),
            audits=audits,
            correlation_id=str(state.get("correlation_id") or ""),
        )

        status_by_change = {r.change_id: r.status for r in batch.results}
        applied_changes = [
            ch.model_copy(
                update={
                    "validation_status": (
                        ChangeValidationStatus.APPLIED
                        if status_by_change.get(
                            next((r.change_id for r in batch.results if r.file_path == ch.file_path), ""),
                            FileOperationStatus.FAILED,
                        )
                        == FileOperationStatus.APPLIED
                        else ChangeValidationStatus.REJECTED
                    )
                }
            )
            for ch in coding_state.proposed_changes
        ]

        if batch.batch_status == BatchOperationStatus.CANCELLED:
            cancelled_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.CANCELLED
            ).model_copy(
                update={
                    "proposed_changes": applied_changes,
                    "patches_applied": False,
                    "functional_verification_pending": True,
                    "final_summary": "Repository file operations cancelled mid-batch.",
                }
            )
            res = CodingAgentResult(
                task_id=cancelled_state.task.task_id,
                agent_run_id=cancelled_state.task.agent_run_id,
                repository_id=cancelled_state.task.repository_id,
                task_status=CodingTaskStatus.CANCELLED,
                implementation_summary=cancelled_state.final_summary,
                understanding=cancelled_state.understanding,
                clarification=cancelled_state.clarification,
                plan=cancelled_state.current_plan,
                file_selection=cancelled_state.file_selection,
                context_package=cancelled_state.context_package,
                generated_artifact=cancelled_state.generated_artifact,
                patch_validation_results=cancelled_state.patch_validation_results,
                generation_result=cancelled_state.generation_result,
                patch_approval_status=cancelled_state.patch_approval_status,
                patch_approval_record=cancelled_state.patch_approval_record,
                workspace_batch=batch,
                operation_audit_records=audits,
                workspace_verification=verification,
                patches_applied=False,
                functional_verification_pending=True,
                changed_files=applied_changes,
                approval_status=cancelled_state.approval_status,
                iteration_count=cancelled_state.iteration_count,
            )
            return {
                "is_cancelled": True,
                "error": {"code": "CANCELLED", "message": cancelled_state.final_summary},
                "result": res.model_dump(mode="json"),
                "metadata": _save_coding_state(state, cancelled_state, clear_scratch=True),
            }

        all_ok = (
            batch.batch_status == BatchOperationStatus.SUCCEEDED
            and verification is not None
            and verification.workspace_verified
        )
        if all_ok:
            applied_count = sum(1 for r in batch.results if r.status == FileOperationStatus.APPLIED)
            final_summary = (
                f"Applied {applied_count} approved file operation(s) to isolated repository workspace "
                "and verified file hashes; functional sandbox tests deferred to Step 18.6."
            )
            next_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.TESTING
            ).model_copy(
                update={
                    "proposed_changes": applied_changes,
                    "patches_applied": True,
                    "functional_verification_pending": True,
                    "final_summary": final_summary,
                }
            )
            await _emit_coding_event(
                state,
                event_type="coding.file_operations.completed",
                stage=self.stage,
                message=final_summary,
                data={"batch_id": batch.batch_id, "applied_count": applied_count},
            )
            res = CodingAgentResult(
                task_id=next_state.task.task_id,
                agent_run_id=next_state.task.agent_run_id,
                repository_id=next_state.task.repository_id,
                task_status=CodingTaskStatus.TESTING,
                implementation_summary=final_summary,
                understanding=next_state.understanding,
                clarification=next_state.clarification,
                plan=next_state.current_plan,
                file_selection=next_state.file_selection,
                context_package=next_state.context_package,
                generated_artifact=next_state.generated_artifact,
                patch_validation_results=next_state.patch_validation_results,
                generation_result=next_state.generation_result,
                patch_approval_status=next_state.patch_approval_status,
                patch_approval_record=next_state.patch_approval_record,
                workspace_batch=batch,
                operation_audit_records=audits,
                workspace_verification=verification,
                patches_applied=True,
                functional_verification_pending=True,
                changed_files=applied_changes,
                unresolved_issues=[
                    "Functional tests and self-correction in the Docker Sandbox are deferred to Step 18.6."
                ],
                approval_status=next_state.approval_status,
                iteration_count=next_state.iteration_count,
            )
            return {
                "result": res.model_dump(mode="json"),
                "metadata": _save_coding_state(state, next_state, clear_scratch=True),
            }

        failure_reasons = [
            *(r.error_summary for r in batch.results if r.status == FileOperationStatus.FAILED and r.error_summary),
            *(verification.errors if verification is not None else []),
        ]
        err_summary = scrub_secrets_from_text(
            "; ".join(dict.fromkeys(failure_reasons)) or f"Workspace batch ended in status '{batch.batch_status.value}'."
        )[:500]
        failed_state = advance_coding_state_status(
            coding_state, CodingTaskStatus.FAILED
        ).model_copy(
            update={
                "proposed_changes": applied_changes,
                "patches_applied": False,
                "functional_verification_pending": True,
                "final_summary": f"Controlled file operations failed: {err_summary}",
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.file_operations.failed",
            stage=self.stage,
            severity="error",
            message=failed_state.final_summary,
            data={"batch_id": batch.batch_id, "batch_status": batch.batch_status.value},
        )
        res = CodingAgentResult(
            task_id=failed_state.task.task_id,
            agent_run_id=failed_state.task.agent_run_id,
            repository_id=failed_state.task.repository_id,
            task_status=CodingTaskStatus.FAILED,
            implementation_summary=failed_state.final_summary,
            understanding=failed_state.understanding,
            clarification=failed_state.clarification,
            plan=failed_state.current_plan,
            file_selection=failed_state.file_selection,
            context_package=failed_state.context_package,
            generated_artifact=failed_state.generated_artifact,
            patch_validation_results=failed_state.patch_validation_results,
            generation_result=failed_state.generation_result,
            patch_approval_status=failed_state.patch_approval_status,
            patch_approval_record=failed_state.patch_approval_record,
            workspace_batch=batch,
            operation_audit_records=audits,
            workspace_verification=verification,
            patches_applied=False,
            functional_verification_pending=True,
            changed_files=applied_changes,
            unresolved_issues=list(dict.fromkeys(failure_reasons)),
            approval_status=failed_state.approval_status,
            iteration_count=failed_state.iteration_count,
        )
        return {
            "error": {"code": "CODING_FILE_OPERATIONS_FAILED", "message": err_summary},
            "result": res.model_dump(mode="json"),
            "metadata": _save_coding_state(state, failed_state, clear_scratch=True),
        }


def _build_verification_summary_dicts(
    history: list[FunctionalVerificationResult],
) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for item in history:
        summaries.append(
            {
                "verification_id": item.verification_id,
                "attempt_number": item.attempt_number,
                "verification_status": item.verification_status.value,
                "command_profiles_executed": list(item.command_profiles_executed),
                "sandbox_execution_ids": list(item.sandbox_execution_ids),
                "total_tests": item.total_tests,
                "passed_tests": item.passed_tests,
                "failed_tests": item.failed_tests,
                "skipped_tests": item.skipped_tests,
                "error_count": item.error_count,
                "duration_ms": item.duration_ms,
                "failure_signature": item.failure_signature,
                "summary": item.summary,
            }
        )
    return summaries


def _build_final_coding_result(
    coding_state: CodingAgentState,
    *,
    task_status: CodingTaskStatus,
    summary: str,
    functional_verification_pending: bool,
    unresolved_issues: list[str] | None = None,
) -> CodingAgentResult:
    batch = coding_state.workspace_batch
    audits = coding_state.operation_audit_records
    verification = coding_state.workspace_verification
    return CodingAgentResult(
        task_id=coding_state.task.task_id,
        agent_run_id=coding_state.task.agent_run_id,
        repository_id=coding_state.task.repository_id,
        task_status=task_status,
        implementation_summary=summary,
        understanding=coding_state.understanding,
        clarification=coding_state.clarification,
        plan=coding_state.current_plan,
        file_selection=coding_state.file_selection,
        context_package=coding_state.context_package,
        generated_artifact=coding_state.generated_artifact,
        patch_validation_results=coding_state.patch_validation_results,
        generation_result=coding_state.generation_result,
        patch_approval_status=coding_state.patch_approval_status,
        patch_approval_record=coding_state.patch_approval_record,
        workspace_batch=batch,
        operation_audit_records=audits,
        workspace_verification=verification,
        patches_applied=coding_state.patches_applied,
        functional_verification_pending=functional_verification_pending,
        changed_files=coding_state.proposed_changes,
        verification_results=_build_verification_summary_dicts(coding_state.verification_results_history),
        verification_status=coding_state.verification_status,
        latest_verification=coding_state.latest_verification,
        verification_results_history=coding_state.verification_results_history,
        failure_analyses=coding_state.failure_analyses,
        repair_attempts=coding_state.repair_attempts,
        repair_attempt_count=coding_state.repair_attempt_count,
        max_repair_attempts=coding_state.max_repair_attempts,
        sandbox_executions_used=coding_state.sandbox_executions_used,
        repair_exhausted=coding_state.repair_exhausted,
        repair_stop_reason=coding_state.repair_stop_reason,
        review_revision=coding_state.review_revision,
        review_status=coding_state.review_status,
        review_package=coding_state.review_package,
        review_history=coding_state.review_history,
        delivery_mode=coding_state.delivery_mode,
        delivery_status=coding_state.delivery_status,
        delivery_approval_status=coding_state.delivery_approval_status,
        delivery_approval_record=coding_state.delivery_approval_record,
        git_operations=coding_state.git_operations,
        git_delivery_result=coding_state.git_delivery_result,
        unresolved_issues=list(dict.fromkeys(unresolved_issues or [])),
        approval_status=coding_state.approval_status,
        iteration_count=coding_state.iteration_count,
    )


class PrepareVerificationNode(BaseNode):
    """Inspect modified coding workspace and detect approved sandbox test profiles (Step 18.6)."""

    name: ClassVar[str] = "prepare_verification"
    stage: ClassVar[str] = "verification_preparation"
    title: ClassVar[str] = "Prepare Functional Verification"

    def __init__(self, engine: FunctionalVerificationEngine | None = None) -> None:
        self._engine = engine or FunctionalVerificationEngine()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or not coding_state.patches_applied:
            return {}

        meta = dict(state.get("metadata") or {})
        raw_cfg = meta.get("config")
        cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
        raw_explicit = cfg.get("verification_profiles")
        explicit_profiles = raw_explicit if isinstance(raw_explicit, list) else None
        changed_files = [ch.file_path for ch in coding_state.proposed_changes]

        try:
            desc, profiles, unavailable_reason = await self._engine.prepare_verification(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                expected_base_revision=coding_state.task.commit_sha or "",
                explicit_profiles=explicit_profiles,
                changed_files=changed_files,
                correlation_id=str(state.get("correlation_id") or ""),
            )
        except WorkspaceError as exc:
            safe_msg = scrub_secrets_from_text(exc.message)[:500]
            err_ver = FunctionalVerificationResult(
                verification_id=f"ver-{uuid.uuid4().hex[:12]}",
                task_id=coding_state.task.task_id,
                agent_run_id=coding_state.task.agent_run_id,
                repository_id=coding_state.task.repository_id,
                attempt_number=coding_state.repair_attempt_count,
                verification_status=VerificationStatus.ERROR,
                workspace_revision=coding_state.task.commit_sha or "",
                unavailable_reason=safe_msg,
                summary=f"Modified workspace verification failed closed: {safe_msg}",
            )
            updated = coding_state.model_copy(
                update={
                    "verification_status": VerificationStatus.ERROR,
                    "latest_verification": err_ver,
                    "verification_results_history": [*coding_state.verification_results_history, err_ver],
                    "repair_stop_reason": safe_msg,
                }
            )
            return {"metadata": _save_coding_state(state, updated)}

        if not profiles:
            unavail_ver = FunctionalVerificationResult(
                verification_id=f"ver-{uuid.uuid4().hex[:12]}",
                task_id=coding_state.task.task_id,
                agent_run_id=coding_state.task.agent_run_id,
                repository_id=coding_state.task.repository_id,
                attempt_number=coding_state.repair_attempt_count,
                verification_status=VerificationStatus.VERIFICATION_UNAVAILABLE,
                workspace_revision=desc.base_revision,
                unavailable_reason=unavailable_reason,
                summary=unavailable_reason,
            )
            updated = coding_state.model_copy(
                update={
                    "planned_verification_profiles": [],
                    "verification_status": VerificationStatus.VERIFICATION_UNAVAILABLE,
                    "latest_verification": unavail_ver,
                    "verification_results_history": [*coding_state.verification_results_history, unavail_ver],
                    "repair_stop_reason": unavailable_reason,
                }
            )
            await _emit_coding_event(
                state,
                event_type="coding.verification.unavailable",
                stage=self.stage,
                severity="warning",
                message=unavailable_reason,
                data={"verification_id": unavail_ver.verification_id},
            )
            return {"metadata": _save_coding_state(state, updated)}

        planned = [
            {"runtime_profile": rt.value, "command_profile": cmd.value}
            for rt, cmd in profiles
        ]
        updated = coding_state.model_copy(
            update={
                "planned_verification_profiles": planned,
                "verification_status": VerificationStatus.PENDING,
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.verification.prepared",
            stage=self.stage,
            message=f"Prepared {len(planned)} sandbox verification profile(s): {[p['command_profile'] for p in planned]}.",
            data={"profiles": planned},
        )
        return {"metadata": _save_coding_state(state, updated)}


class ExecuteVerificationNode(BaseNode):
    """Execute isolated Docker Sandbox tests against the verified modified run workspace."""

    name: ClassVar[str] = "execute_verification"
    stage: ClassVar[str] = "functional_verification"
    title: ClassVar[str] = "Execute Sandbox Verification"

    def __init__(self, engine: FunctionalVerificationEngine | None = None) -> None:
        self._engine = engine or FunctionalVerificationEngine()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if (
            coding_state is None
            or not coding_state.patches_applied
            or coding_state.verification_status == VerificationStatus.VERIFICATION_UNAVAILABLE
        ):
            return {}

        meta = dict(state.get("metadata") or {})
        raw_cfg = meta.get("config")
        cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
        timeout_override = cfg.get("sandbox_timeout_seconds")
        applied_hashes = {
            aud.file_path: aud.resulting_hash
            for aud in coding_state.operation_audit_records
            if aud.resulting_hash
        }

        await _emit_coding_event(
            state,
            event_type="coding.verification.started",
            stage=self.stage,
            message=f"Running sandbox verification (attempt #{coding_state.repair_attempt_count}).",
            data={
                "attempt_number": coding_state.repair_attempt_count,
                "profiles": coding_state.planned_verification_profiles,
            },
        )

        ver_res = await self._engine.verify_workspace(
            task=coding_state.task,
            actor_user_id=str(state.get("user_id") or ""),
            attempt_number=coding_state.repair_attempt_count,
            expected_base_revision=coding_state.task.commit_sha or "",
            applied_patch_hashes=applied_hashes,
            explicit_profiles=coding_state.planned_verification_profiles or None,
            changed_files=[ch.file_path for ch in coding_state.proposed_changes],
            sandbox_executions_used=coding_state.sandbox_executions_used,
            max_sandbox_executions=coding_state.max_sandbox_executions,
            timeout_seconds=int(timeout_override) if timeout_override else None,
            correlation_id=str(state.get("correlation_id") or ""),
        )

        new_exec_count = coding_state.sandbox_executions_used + len(ver_res.executions)
        new_sbx_refs = list(
            dict.fromkeys([*coding_state.sandbox_execution_refs, *ver_res.sandbox_execution_ids])
        )
        new_report_refs = [
            *coding_state.test_report_refs,
            *_build_verification_summary_dicts([ver_res]),
        ]

        updated_attempts = list(coding_state.repair_attempts)
        if updated_attempts and updated_attempts[-1].applied and updated_attempts[-1].reverification_status == VerificationStatus.PENDING:
            updated_attempts[-1] = updated_attempts[-1].model_copy(
                update={
                    "reverification_status": ver_res.verification_status,
                    "status": "verified" if ver_res.verification_status == VerificationStatus.PASSED else "failed",
                }
            )

        passed = ver_res.verification_status == VerificationStatus.PASSED
        updated = coding_state.model_copy(
            update={
                "verification_status": ver_res.verification_status,
                "latest_verification": ver_res,
                "verification_results_history": [*coding_state.verification_results_history, ver_res],
                "sandbox_executions_used": new_exec_count,
                "sandbox_execution_refs": new_sbx_refs,
                "test_report_refs": new_report_refs,
                "repair_attempts": updated_attempts,
                "functional_verification_pending": not passed,
            }
        )

        await _emit_coding_event(
            state,
            event_type=(
                "coding.verification.passed"
                if passed
                else f"coding.verification.{ver_res.verification_status.value}"
            ),
            stage=self.stage,
            severity="info" if passed else "warning",
            message=ver_res.summary,
            data={
                "verification_id": ver_res.verification_id,
                "verification_status": ver_res.verification_status.value,
                "attempt_number": ver_res.attempt_number,
                "passed_tests": ver_res.passed_tests,
                "failed_tests": ver_res.failed_tests,
                "total_tests": ver_res.total_tests,
                "sandbox_execution_ids": ver_res.sandbox_execution_ids,
            },
        )
        return {"metadata": _save_coding_state(state, updated)}


class AnalyzeVerificationFailuresNode(BaseNode):
    """Classify sandbox verification failures and enforce bounded repair-loop guardrails."""

    name: ClassVar[str] = "analyze_verification_failures"
    stage: ClassVar[str] = "failure_analysis"
    title: ClassVar[str] = "Analyze Verification Failures"

    def __init__(self, analyzer: FailureAnalysisEngine | None = None) -> None:
        self._analyzer = analyzer or FailureAnalysisEngine()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.latest_verification is None:
            return {}

        latest = coding_state.latest_verification
        if latest.verification_status == VerificationStatus.PASSED:
            return {}

        report = await self._analyzer.analyze(
            task=coding_state.task,
            verification=latest,
            plan=coding_state.current_plan,
            applied_files=[ch.file_path for ch in coding_state.proposed_changes],
        )

        sig = latest.failure_signature
        seen_sigs = list(coding_state.seen_failure_signatures)
        exhausted = coding_state.repair_exhausted
        stop_reason = coding_state.repair_stop_reason

        if sig and sig in seen_sigs:
            exhausted = True
            stop_reason = (
                f"Repeated identical failure signature '{sig}' detected across repair attempts."
            )
        elif sig:
            seen_sigs.append(sig)

        if not report.repair_appropriate:
            stop_reason = (
                report.non_repairable_reason
                or f"Failure category '{report.category.value}' is not eligible for automated repair."
            )
        elif coding_state.repair_attempt_count >= coding_state.max_repair_attempts:
            exhausted = True
            stop_reason = (
                f"Repair retry budget exhausted ({coding_state.repair_attempt_count}/"
                f"{coding_state.max_repair_attempts})."
            )
        elif coding_state.sandbox_executions_used >= coding_state.max_sandbox_executions:
            exhausted = True
            stop_reason = (
                f"Per-run sandbox execution quota exhausted ({coding_state.sandbox_executions_used}/"
                f"{coding_state.max_sandbox_executions})."
            )

        updated = coding_state.model_copy(
            update={
                "failure_analyses": [*coding_state.failure_analyses, report],
                "seen_failure_signatures": seen_sigs,
                "repair_exhausted": exhausted,
                "repair_stop_reason": stop_reason,
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.verification.analyzed",
            stage=self.stage,
            severity="info" if report.repair_appropriate and not exhausted else "warning",
            message=(
                f"Failure classified as '{report.category.value}' "
                f"(repair_appropriate={report.repair_appropriate})."
            ),
            data={
                "analysis_id": report.analysis_id,
                "category": report.category.value,
                "repair_appropriate": report.repair_appropriate,
                "failed_tests": report.failed_tests[:10],
                "repair_exhausted": exhausted,
                "stop_reason": stop_reason,
            },
        )
        return {"metadata": _save_coding_state(state, updated)}


class GenerateRepairProposalNode(BaseNode):
    """Generate an isolated, targeted repair patch artifact from verified workspace state."""

    name: ClassVar[str] = "generate_repair_proposal"
    stage: ClassVar[str] = "repair_generation"
    title: ClassVar[str] = "Generate Repair Proposal"

    def __init__(
        self,
        *,
        workspace_manager: RepositoryWorkspaceManager | None = None,
        generator: CodeGenerationEngine | None = None,
        patch_builder: PatchBuilder | None = None,
    ) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()
        self._generator = generator or CodeGenerationEngine()
        self._patch_builder = patch_builder or PatchBuilder()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if (
            coding_state is None
            or coding_state.latest_verification is None
            or not coding_state.failure_analyses
        ):
            return {}

        analysis = coding_state.failure_analyses[-1]
        verification = coding_state.latest_verification
        attempt_num = coding_state.repair_attempt_count + 1

        try:
            desc = await self._workspace_manager.verify_existing_run_workspace(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                expected_base_revision=coding_state.task.commit_sha or "",
                correlation_id=str(state.get("correlation_id") or ""),
            )
        except WorkspaceError as exc:
            safe_msg = scrub_secrets_from_text(exc.message)[:500]
            updated = coding_state.model_copy(
                update={
                    "repair_exhausted": True,
                    "repair_stop_reason": f"Cannot generate repair because workspace verification failed: {safe_msg}",
                }
            )
            return {"metadata": _save_coding_state(state, updated)}

        candidate_files = list(
            dict.fromkeys(
                [
                    *analysis.affected_files,
                    *(ch.file_path for ch in coding_state.proposed_changes),
                ]
            )
        )
        current_snapshots = self._workspace_manager.read_safe_text_snapshots(desc, candidate_files)

        raw_artifact = await self._generator.generate_repair(
            task=coding_state.task,
            plan=coding_state.current_plan,
            failure_analysis=analysis,
            verification_result=verification,
            current_snapshots=current_snapshots,
            previous_repair_attempts=coding_state.repair_attempts,
        )

        expected_hashes = {
            c.file_path: c.base_content_hash
            for c in raw_artifact.changes
            if c.base_content_hash
        }
        patched_changes, patch_errs = self._patch_builder.build_patches(
            changes=raw_artifact.changes,
            base_snapshots=current_snapshots,
            expected_base_hashes=expected_hashes,
        )
        repair_artifact = raw_artifact.model_copy(
            update={
                "changes": patched_changes,
                "unresolved_issues": list(dict.fromkeys([*raw_artifact.unresolved_issues, *patch_errs])),
            }
        )

        record = RepairAttemptRecord(
            attempt_number=attempt_num,
            verification_id=verification.verification_id,
            analysis_id=analysis.analysis_id,
            failure_signature=verification.failure_signature,
            repair_artifact_id=repair_artifact.artifact_id,
            status="proposed",
            summary=repair_artifact.generation_summary[:500],
        )

        updated = advance_coding_state_status(
            coding_state,
            CodingTaskStatus.TESTING,
            increment_iteration=True,
        ) if coding_state.task.task_status != CodingTaskStatus.TESTING else coding_state.model_copy(
            update={"iteration_count": coding_state.iteration_count + 1}
        )
        updated = updated.model_copy(
            update={
                "repair_attempt_count": attempt_num,
                "pending_repair_artifact": repair_artifact,
                "pending_repair_validation_results": [],
                "repair_approval_status": ApprovalStatus.NOT_REQUIRED,
                "repair_approval_record": None,
                "repair_attempts": [*coding_state.repair_attempts, record],
            }
        )

        meta = _save_coding_state(state, updated)
        meta["coding_repair_base_snapshots"] = current_snapshots
        await _emit_coding_event(
            state,
            event_type="coding.repair.proposed",
            stage=self.stage,
            message=f"Proposed repair attempt #{attempt_num} ({len(repair_artifact.changes)} change(s)).",
            data={
                "attempt_number": attempt_num,
                "repair_artifact_id": repair_artifact.artifact_id,
                "files": [c.file_path for c in repair_artifact.changes],
            },
        )
        return {"metadata": meta}


class ValidateRepairPatchNode(BaseNode):
    """Validate repair patch structure, base hashes, and duplicate-patch guards."""

    name: ClassVar[str] = "validate_repair_patch"
    stage: ClassVar[str] = "repair_validation"
    title: ClassVar[str] = "Validate Repair Patch"

    def __init__(
        self,
        *,
        code_validator: CodeGenerationValidator | None = None,
        patch_validator: PatchValidator | None = None,
    ) -> None:
        self._code_validator = code_validator or CodeGenerationValidator()
        self._patch_validator = patch_validator or PatchValidator()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.pending_repair_artifact is None:
            return {}

        artifact = coding_state.pending_repair_artifact
        if coding_state.repair_approval_status in {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED}:
            return {}

        meta = dict(state.get("metadata") or {})
        base_snapshots = (
            meta.get("coding_repair_base_snapshots")
            if isinstance(meta.get("coding_repair_base_snapshots"), dict)
            else {}
        )
        attempts = list(coding_state.repair_attempts)

        if artifact.generation_status == GenerationStatus.CONTEXT_INSUFFICIENT or not artifact.changes:
            reason = "Repair generation returned insufficient context or zero changes."
            if attempts:
                attempts[-1] = attempts[-1].model_copy(update={"status": "validation_failed", "summary": reason})
            updated = coding_state.model_copy(
                update={
                    "pending_repair_artifact": None,
                    "repair_attempts": attempts,
                    "repair_exhausted": True,
                    "repair_stop_reason": reason,
                }
            )
            return {"metadata": _save_coding_state(state, updated)}

        assert coding_state.current_plan is not None or True
        from app.agents.coding.contracts import CodingPlan, CodingPlanStep
        effective_plan = coding_state.current_plan or CodingPlan(
            plan_id="plan-repair-fallback",
            task_id=coding_state.task.task_id,
            summary="Repair validation fallback plan",
            primary_objective=coding_state.task.instruction[:200],
            expected_result="Passing verification",
            implementation_steps=[
                CodingPlanStep(
                    step_id="step-1",
                    title="Repair step",
                    description="Apply validated repair",
                    purpose="Fix failure",
                    expected_outcome="Tests pass",
                )
            ],
        )

        validated_changes, syntax_errs = self._code_validator.validate_changes(
            changes=artifact.changes,
            plan=effective_plan,
        )
        patch_results = self._patch_validator.validate(
            changes=validated_changes,
            plan=effective_plan,
            base_snapshots=base_snapshots,
        )
        all_valid = bool(patch_results) and not syntax_errs and all(r.is_valid for r in patch_results)

        if not all_valid:
            reason = "Generated repair patch failed structural, syntax, or base-hash validation."
            if attempts:
                attempts[-1] = attempts[-1].model_copy(update={"status": "validation_failed", "summary": reason})
            updated = coding_state.model_copy(
                update={
                    "pending_repair_artifact": artifact.model_copy(
                        update={"generation_status": GenerationStatus.REJECTED}
                    ),
                    "pending_repair_validation_results": patch_results,
                    "repair_attempts": attempts,
                    "repair_stop_reason": reason,
                }
            )
            return {"metadata": _save_coding_state(state, updated)}

        patch_hashes = {ch.change_id: compute_change_patch_hash(ch) for ch in validated_changes}
        bundle_hash = hashlib.sha256(json.dumps(patch_hashes, sort_keys=True).encode("utf-8")).hexdigest()[:24]
        if bundle_hash in coding_state.seen_repair_patch_hashes:
            reason = "Proposed repair patch is identical to a previously attempted repair."
            if attempts:
                attempts[-1] = attempts[-1].model_copy(
                    update={"status": "duplicate_rejected", "patch_hashes": patch_hashes, "summary": reason}
                )
            updated = coding_state.model_copy(
                update={
                    "pending_repair_artifact": None,
                    "pending_repair_validation_results": patch_results,
                    "repair_attempts": attempts,
                    "repair_exhausted": True,
                    "repair_stop_reason": reason,
                }
            )
            await _emit_coding_event(
                state,
                event_type="coding.repair.duplicate_rejected",
                stage=self.stage,
                severity="warning",
                message=reason,
                data={"repair_artifact_id": artifact.artifact_id, "bundle_hash": bundle_hash},
            )
            return {"metadata": _save_coding_state(state, updated)}

        final_changes = [
            ch.model_copy(update={"validation_status": res.validation_status})
            for ch, res in zip(validated_changes, patch_results, strict=False)
        ]
        ready_artifact = artifact.model_copy(
            update={"changes": final_changes, "generation_status": GenerationStatus.READY_FOR_REVIEW}
        )
        if attempts:
            attempts[-1] = attempts[-1].model_copy(
                update={"patch_hashes": patch_hashes, "status": "validated"}
            )
        updated = coding_state.model_copy(
            update={
                "pending_repair_artifact": ready_artifact,
                "pending_repair_validation_results": patch_results,
                "seen_repair_patch_hashes": [*coding_state.seen_repair_patch_hashes, bundle_hash],
                "repair_attempts": attempts,
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.repair.validated",
            stage=self.stage,
            message=f"Repair artifact '{ready_artifact.artifact_id}' validated and ready for fresh human approval.",
            data={"repair_artifact_id": ready_artifact.artifact_id, "bundle_hash": bundle_hash},
        )
        return {"metadata": _save_coding_state(state, updated)}


class RepairApprovalGateNode(BaseNode):
    """Mandatory fresh human approval gate for every repair patch (cannot reuse earlier approvals)."""

    name: ClassVar[str] = "repair_approval_gate"
    stage: ClassVar[str] = "repair_approval_gate"
    title: ClassVar[str] = "Repair Patch Approval Gate"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.pending_repair_artifact is None:
            return {}

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
        except TaskOwnershipError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        artifact = coding_state.pending_repair_artifact
        if artifact.generation_status != GenerationStatus.READY_FOR_REVIEW or not artifact.changes:
            return {}

        if coding_state.repair_approval_status in {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED}:
            return {}

        meta = dict(state.get("metadata") or {})
        pending_meta = meta.get("pending_repair_approval")
        decision = state.get("approval_decision")

        risk_cats, risk_paths = classify_risk_sensitive_changes(artifact.changes)
        deletions = [ch.file_path for ch in artifact.changes if ch.operation == CodeChangeOperation.DELETE]

        if not decision:
            if not isinstance(pending_meta, dict) or pending_meta.get("artifact_id") != artifact.artifact_id:
                repair_approval_id = f"repair-appr-{uuid.uuid4().hex[:12]}"
                change_hashes = {
                    ch.change_id: compute_change_patch_hash(ch) for ch in artifact.changes
                }
                base_hashes = {
                    ch.file_path: ch.base_content_hash
                    for ch in artifact.changes
                    if ch.base_content_hash
                }
                expires_at_iso = (
                    datetime.now(UTC)
                    + timedelta(seconds=max(60, int(settings.coding_patch_approval_ttl_seconds)))
                ).isoformat()
                pending_meta = {
                    "approval_id": repair_approval_id,
                    "artifact_id": artifact.artifact_id,
                    "approved_change_hashes": change_hashes,
                    "approved_base_hashes": base_hashes,
                    "risk_sensitive_categories": [c.value for c in risk_cats],
                    "risk_sensitive_files": risk_paths,
                    "deletions": deletions,
                    "expires_at": expires_at_iso,
                }
                meta["pending_repair_approval"] = pending_meta

            repair_approval_id = str(pending_meta["approval_id"])
            attempts = list(coding_state.repair_attempts)
            if attempts:
                attempts[-1] = attempts[-1].model_copy(
                    update={"approval_id": repair_approval_id, "approval_status": ApprovalStatus.PENDING, "status": "waiting_approval"}
                )
            updated_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.AWAITING_APPROVAL
            ).model_copy(
                update={
                    "repair_approval_status": ApprovalStatus.PENDING,
                    "repair_attempts": attempts,
                }
            )
            meta["coding_agent"] = updated_state.model_dump(mode="json")

            await _emit_coding_event(
                state,
                event_type="coding.repair_approval.required",
                stage=self.stage,
                severity="warning",
                message=(
                    f"Repair patch artifact '{artifact.artifact_id}' (attempt #{coding_state.repair_attempt_count}) "
                    "requires fresh patch approval before applying to workspace."
                ),
                data={
                    "approval_id": repair_approval_id,
                    "artifact_id": artifact.artifact_id,
                    "attempt_number": coding_state.repair_attempt_count,
                    "files": [ch.file_path for ch in artifact.changes],
                    "risk_sensitive_categories": [c.value for c in risk_cats],
                    "deletions": deletions,
                },
            )
            return {
                "pending_approval": {
                    "action": "coding_repair_approval",
                    "approval_id": repair_approval_id,
                    "description": (
                        f"Approve applying repair attempt #{coding_state.repair_attempt_count} "
                        f"({len(artifact.changes)} change(s)) from artifact '{artifact.artifact_id}'."
                    ),
                    "risk_level": "critical" if (risk_cats or deletions) else "high",
                    "resume_as_node": "validate_repair_patch",
                    "details": {
                        "approval_scope": ApprovalScope.PATCH.value,
                        "task_id": coding_state.task.task_id,
                        "artifact_id": artifact.artifact_id,
                        "attempt_number": coding_state.repair_attempt_count,
                        "files": [ch.file_path for ch in artifact.changes],
                        "operations": [
                            {"change_id": ch.change_id, "file_path": ch.file_path, "operation": ch.operation.value}
                            for ch in artifact.changes
                        ],
                        "risk_sensitive_categories": [c.value for c in risk_cats],
                        "risk_sensitive_files": risk_paths,
                        "deletions": deletions,
                        "requires_explicit_risk_approval": bool(risk_cats or deletions),
                        "patch_hashes": pending_meta["approved_change_hashes"],
                    },
                },
                "metadata": meta,
            }

        if not decision.get("approved"):
            reason = str(decision.get("reason") or "Repair patch rejected by reviewer.")
            attempts = list(coding_state.repair_attempts)
            if attempts:
                attempts[-1] = attempts[-1].model_copy(
                    update={"approval_status": ApprovalStatus.REJECTED, "status": "rejected", "summary": reason[:500]}
                )
            rejected_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.REJECTED
            ).model_copy(
                update={
                    "repair_approval_status": ApprovalStatus.REJECTED,
                    "repair_attempts": attempts,
                    "repair_stop_reason": f"Repair patch rejected: {reason}",
                }
            )
            meta["coding_agent"] = rejected_state.model_dump(mode="json")
            meta.pop("pending_repair_approval", None)
            await _emit_coding_event(
                state,
                event_type="coding.repair_approval.rejected",
                stage=self.stage,
                severity="warning",
                message=f"Repair approval rejected: {scrub_secrets_from_text(reason)[:240]}",
                data={"artifact_id": artifact.artifact_id, "attempt_number": coding_state.repair_attempt_count},
            )
            return {
                "pending_approval": None,
                "approval_decision": None,
                "metadata": meta,
            }

        dec_action = str(decision.get("pending_action") or "").strip()
        dec_scope = str(decision.get("approval_scope") or "").strip().lower()
        dec_id = str(decision.get("approval_id") or decision.get("mcp_approval_id") or "").strip()

        if dec_scope == ApprovalScope.PLAN.value or dec_action == "coding_plan_approval":
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "PATCH_APPROVAL_WRONG_SCOPE",
                    "message": "Plan approval cannot authorize repair file writes.",
                },
            }

        if dec_id and dec_id in coding_state.consumed_approval_ids:
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "PATCH_APPROVAL_ALREADY_CONSUMED",
                    "message": "Approval decision was already consumed by an earlier stage.",
                },
            }

        expected_id = str((pending_meta or {}).get("approval_id") or "").strip()
        if expected_id and dec_id != expected_id:
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "PATCH_APPROVAL_ID_MISMATCH",
                    "message": "Approval ID does not match active repair approval request.",
                },
            }

        snap_hashes = (
            dict((pending_meta or {}).get("approved_change_hashes") or {})
            if isinstance(pending_meta, dict) and pending_meta.get("approved_change_hashes")
            else dict(decision.get("approved_change_hashes") or {ch.change_id: compute_change_patch_hash(ch) for ch in artifact.changes})
        )
        snap_base_hashes = (
            dict((pending_meta or {}).get("approved_base_hashes") or {})
            if isinstance(pending_meta, dict) and pending_meta.get("approved_base_hashes") is not None
            else dict(decision.get("approved_base_hashes") or {ch.file_path: ch.base_content_hash for ch in artifact.changes if ch.base_content_hash})
        )
        expires_at = _parse_optional_dt((pending_meta or {}).get("expires_at") if isinstance(pending_meta, dict) else None) or _parse_optional_dt(
            decision.get("expires_at")
        )
        decided_at = _parse_optional_dt(decision.get("decided_at")) or datetime.now(UTC)

        try:
            approval_record = PatchApprovalRecord(
                approval_id=dec_id,
                approval_scope=ApprovalScope.PATCH,
                user_id=coding_state.task.user_id,
                repository_id=coding_state.task.repository_id,
                agent_run_id=coding_state.task.agent_run_id,
                task_id=coding_state.task.task_id,
                plan_id=coding_state.current_plan.plan_id if coding_state.current_plan else "plan-unknown",
                artifact_id=artifact.artifact_id,
                approved=True,
                approved_change_hashes=snap_hashes,
                approved_base_hashes=snap_base_hashes,
                risk_sensitive_categories=[RiskSensitiveCategory(c) for c in risk_cats],
                explicit_risk_acknowledged=bool(decision.get("explicit_risk_acknowledged", False)),
                allow_deletions=bool(decision.get("allow_deletions", False)),
                actor_id=str(decision.get("actor_id") or "").strip(),
                reason=str(decision.get("reason") or "")[:1000],
                decided_at=decided_at,
                expires_at=expires_at,
                revoked=bool(decision.get("revoked", False)),
            )
            PatchApprovalValidator().validate_approval(
                approval=approval_record,
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                artifact=artifact,
                consumed_approval_ids=coding_state.consumed_approval_ids,
            )
        except (PatchApprovalValidationError, Exception) as exc:
            err_code = getattr(exc, "code", "PATCH_APPROVAL_INVALID")
            err_msg = scrub_secrets_from_text(str(exc))[:500]
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {"code": str(err_code), "message": err_msg},
            }

        consumed = list(dict.fromkeys([*coding_state.consumed_approval_ids, dec_id]))
        attempts = list(coding_state.repair_attempts)
        if attempts:
            attempts[-1] = attempts[-1].model_copy(
                update={"approval_id": dec_id, "approval_status": ApprovalStatus.APPROVED, "status": "approved"}
            )
        implementing_state = advance_coding_state_status(
            coding_state, CodingTaskStatus.IMPLEMENTING
        ).model_copy(
            update={
                "repair_approval_status": ApprovalStatus.APPROVED,
                "repair_approval_record": approval_record,
                "consumed_approval_ids": consumed,
                "repair_attempts": attempts,
            }
        )
        meta["coding_agent"] = implementing_state.model_dump(mode="json")
        meta.pop("pending_repair_approval", None)
        await _emit_coding_event(
            state,
            event_type="coding.repair_approval.granted",
            stage=self.stage,
            message=f"Fresh repair approval '{dec_id}' granted for artifact '{artifact.artifact_id}'.",
            data={"approval_id": dec_id, "artifact_id": artifact.artifact_id},
        )
        return {
            "pending_approval": None,
            "approval_decision": None,
            "metadata": meta,
        }


class ApplyRepairPatchNode(BaseNode):
    """Apply an approved repair patch atomically to the isolated run coding workspace."""

    name: ClassVar[str] = "apply_repair_patch"
    stage: ClassVar[str] = "repair_application"
    title: ClassVar[str] = "Apply Repair Patch"

    def __init__(
        self,
        workspace_manager: RepositoryWorkspaceManager | None = None,
        engine: ControlledFileOperationsEngine | None = None,
        edit_boundary: ControlledCodeEditBoundary | None = None,
    ) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()
        self._engine = engine or ControlledFileOperationsEngine()
        self._boundary = edit_boundary or ControlledCodeEditBoundary(workspace_manager=self._workspace_manager)

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if (
            coding_state is None
            or coding_state.pending_repair_artifact is None
            or coding_state.repair_approval_record is None
        ):
            return {"error": {"code": "REPAIR_APPROVAL_MISSING", "message": "Missing repair artifact or approval."}}

        artifact = coding_state.pending_repair_artifact
        approval = coding_state.repair_approval_record
        batch_id = f"repbatch-{coding_state.task.task_id}-{uuid.uuid4().hex[:8]}"[:64]
        batch = self._engine.build_operation_batch(
            batch_id=batch_id,
            task=coding_state.task,
            artifact=artifact,
            approval=approval,
        )

        pre_inv: dict[str, str] = {}
        try:
            async with self._workspace_manager.acquire_session(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                expected_base_revision=coding_state.task.commit_sha or "",
                correlation_id=str(state.get("correlation_id") or ""),
            ) as desc:
                pre_inv = compute_workspace_inventory_hashes(desc.workspace_path)
                completed_batch, audits, errs = self._engine.execute_batch(
                    batch=batch,
                    workspace=desc,
                    task=coding_state.task,
                    actor_user_id=str(state.get("user_id") or ""),
                    artifact=artifact,
                    approval=approval,
                    consumed_approval_ids=coding_state.consumed_approval_ids,
                    rollback_on_failure=True,
                    cancellation_check=lambda: bool(state.get("is_cancelled")),
                )
        except (PatchApprovalValidationError, WorkspaceError) as exc:
            safe_msg = scrub_secrets_from_text(str(exc))[:500]
            return {"error": {"code": getattr(exc, "code", "REPAIR_FILE_OP_ERROR"), "message": safe_msg}}

        await self._boundary.persist_operation_audits(
            task=coding_state.task,
            actor_user_id=str(state.get("user_id") or ""),
            audits=audits,
            correlation_id=str(state.get("correlation_id") or ""),
        )

        new_applied = [
            r.operation_id for r in completed_batch.results if r.status == FileOperationStatus.APPLIED
        ]
        all_applied_ids = list(dict.fromkeys([*coding_state.applied_operation_ids, *new_applied]))
        all_audits = [*coding_state.operation_audit_records, *audits]
        attempts = list(coding_state.repair_attempts)
        if attempts:
            attempts[-1] = attempts[-1].model_copy(
                update={
                    "applied_operation_ids": new_applied,
                    "applied": completed_batch.batch_status == BatchOperationStatus.SUCCEEDED,
                    "status": "applied" if completed_batch.batch_status == BatchOperationStatus.SUCCEEDED else "failed",
                }
            )

        updated = coding_state.model_copy(
            update={
                "workspace_batch": completed_batch,
                "operation_audit_records": all_audits,
                "applied_operation_ids": all_applied_ids,
                "repair_attempts": attempts,
                "errors": [
                    *coding_state.errors,
                    *[{"code": "REPAIR_FILE_OP_ERROR", "message": e[:500]} for e in errs],
                ],
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.repair.applied",
            stage=self.stage,
            severity="info" if completed_batch.batch_status == BatchOperationStatus.SUCCEEDED else "warning",
            message=f"Repair patch batch finished with status '{completed_batch.batch_status.value}'.",
            data={"batch_id": completed_batch.batch_id, "applied_count": len(new_applied)},
        )
        meta = _save_coding_state(state, updated)
        meta["coding_repair_pre_inventory_hashes"] = pre_inv
        return {"metadata": meta}


class VerifyRepairApplicationNode(BaseNode):
    """Verify post-repair file hashes inside the modified coding workspace before re-testing."""

    name: ClassVar[str] = "verify_repair_application"
    stage: ClassVar[str] = "repair_workspace_verification"
    title: ClassVar[str] = "Verify Repair Application"

    def __init__(self, workspace_manager: RepositoryWorkspaceManager | None = None) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()
        self._verifier = WorkspaceVerifier()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.workspace_batch is None:
            return {}

        meta = dict(state.get("metadata") or {})
        raw_pre = meta.get("coding_repair_pre_inventory_hashes")
        pre_inv: dict[str, str] = raw_pre if isinstance(raw_pre, dict) else {}

        try:
            desc = await self._workspace_manager.verify_existing_run_workspace(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                expected_base_revision=coding_state.task.commit_sha or "",
                correlation_id=str(state.get("correlation_id") or ""),
            )
            verification = self._verifier.verify(
                workspace=desc,
                batch=coding_state.workspace_batch,
                pre_inventory_hashes=pre_inv,
            )
        except WorkspaceError as exc:
            safe_msg = scrub_secrets_from_text(exc.message)[:500]
            return {"error": {"code": getattr(exc, "code", "REPAIR_VERIFY_ERROR"), "message": safe_msg}}

        next_state = advance_coding_state_status(
            coding_state, CodingTaskStatus.TESTING
        ).model_copy(
            update={
                "workspace_verification": verification,
                "pending_repair_artifact": None,
                "pending_repair_validation_results": [],
                "repair_approval_status": ApprovalStatus.NOT_REQUIRED,
                "repair_approval_record": None,
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.repair.verified_workspace",
            stage=self.stage,
            message=f"Post-repair workspace verification completed (verified={verification.workspace_verified}).",
            data={"workspace_verified": verification.workspace_verified},
        )
        return {"metadata": _save_coding_state(state, next_state)}


class FinalizeVerificationNode(BaseNode):
    """Assemble final Step 18.6 CodingAgentResult with honest verification and repair status."""

    name: ClassVar[str] = "finalize_verification"
    stage: ClassVar[str] = "verification_finalization"
    title: ClassVar[str] = "Finalize Verification"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "Coding state missing."}}

        v_status = coding_state.verification_status
        latest = coding_state.latest_verification
        unresolved: list[str] = []

        if v_status == VerificationStatus.PASSED:
            target_status = CodingTaskStatus.COMPLETED
            pending = False
            summary = (
                f"Applied approved changes and verified functionally in isolated Docker Sandbox "
                f"({latest.summary if latest else 'tests passed'})."
            )
        elif coding_state.repair_approval_status == ApprovalStatus.REJECTED:
            target_status = CodingTaskStatus.REJECTED
            pending = True
            summary = coding_state.repair_stop_reason or "Repair patch was rejected; functional verification failed."
            unresolved.append(summary)
        elif v_status == VerificationStatus.CANCELLED:
            target_status = CodingTaskStatus.CANCELLED
            pending = True
            summary = "Functional verification was cancelled."
            unresolved.append(summary)
        elif v_status == VerificationStatus.VERIFICATION_UNAVAILABLE:
            target_status = CodingTaskStatus.REVIEWING
            pending = True
            reason = (
                (latest.unavailable_reason if latest else "")
                or coding_state.repair_stop_reason
                or "Functional verification unavailable in sandbox."
            )
            summary = f"Applied approved changes safely, but functional verification is unavailable: {reason}"
            unresolved.append(reason)
        else:
            target_status = CodingTaskStatus.FAILED
            pending = True
            reason = (
                coding_state.repair_stop_reason
                or (latest.summary if latest else "Functional verification failed.")
            )
            summary = f"Functional verification did not pass: {reason}"
            unresolved.append(reason)

        if coding_state.task.task_status != target_status:
            final_state = advance_coding_state_status(coding_state, target_status).model_copy(
                update={
                    "functional_verification_pending": pending,
                    "final_summary": summary,
                }
            )
        else:
            final_state = coding_state.model_copy(
                update={
                    "functional_verification_pending": pending,
                    "final_summary": summary,
                }
            )

        res = _build_final_coding_result(
            final_state,
            task_status=target_status,
            summary=summary,
            functional_verification_pending=pending,
            unresolved_issues=unresolved,
        )

        await _emit_coding_event(
            state,
            event_type="coding.verification.finalized",
            stage=self.stage,
            severity="info" if target_status == CodingTaskStatus.COMPLETED else "warning",
            message=summary,
            data={
                "task_status": target_status.value,
                "verification_status": v_status.value,
                "functional_verification_pending": pending,
                "repair_attempt_count": final_state.repair_attempt_count,
                "sandbox_executions_used": final_state.sandbox_executions_used,
            },
        )

        out: dict[str, Any] = {
            "result": res.model_dump(mode="json"),
            "metadata": _save_coding_state(state, final_state, clear_scratch=True),
        }
        if target_status == CodingTaskStatus.CANCELLED:
            out["is_cancelled"] = True
            out["error"] = {"code": "CANCELLED", "message": summary}
        elif target_status == CodingTaskStatus.FAILED:
            out["error"] = {
                "code": (
                    "SANDBOX_VERIFICATION_TIMED_OUT"
                    if v_status == VerificationStatus.TIMED_OUT
                    else "CODING_VERIFICATION_FAILED"
                ),
                "message": summary,
            }
        elif target_status == CodingTaskStatus.REJECTED:
            out["is_cancelled"] = True
            out["error"] = {"code": "REPAIR_APPROVAL_REJECTED", "message": summary}
        return out


class PrepareDeveloperReviewNode(BaseNode):
    """Assemble immutable-per-revision DeveloperReviewPackage from verified coding workspace (Step 18.7)."""

    name: ClassVar[str] = "prepare_developer_review"
    stage: ClassVar[str] = "developer_review_preparation"
    title: ClassVar[str] = "Prepare Developer Review"

    def __init__(self, review_engine: DeveloperReviewEngine | None = None) -> None:
        self._review_engine = review_engine or DeveloperReviewEngine()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.verification_status != VerificationStatus.PASSED:
            return {}

        # Skip rebuild if current revision is already awaiting review or approved
        if (
            coding_state.review_package is not None
            and coding_state.review_status in {ReviewStatus.READY_FOR_REVIEW, ReviewStatus.AWAITING_REVIEW, ReviewStatus.APPROVED}
        ):
            return {}

        try:
            pkg = await self._review_engine.build_review_package(
                coding_state=coding_state,
                actor_user_id=str(state.get("user_id") or ""),
                comments=coding_state.review_comments,
                correlation_id=str(state.get("correlation_id") or ""),
            )
        except WorkspaceError as exc:
            safe_msg = scrub_secrets_from_text(exc.message)[:500]
            return {"error": {"code": getattr(exc, "code", "REVIEW_WORKSPACE_ERROR"), "message": safe_msg}}

        next_state = (
            advance_coding_state_status(coding_state, CodingTaskStatus.REVIEWING)
            if coding_state.task.task_status != CodingTaskStatus.REVIEWING
            else coding_state
        ).model_copy(
            update={
                "review_revision": pkg.revision_number,
                "review_status": ReviewStatus.READY_FOR_REVIEW,
                "review_package": pkg,
                "delivery_branch_name": coding_state.delivery_branch_name
                or build_default_branch_name(coding_state.task, pkg.revision_number),
                "delivery_commit_message": coding_state.delivery_commit_message
                or build_default_commit_message(coding_state.task, pkg),
                "delivery_pr_title": coding_state.delivery_pr_title
                or scrub_secrets_from_text(coding_state.task.instruction.splitlines()[0])[:120],
                "delivery_pr_body": coding_state.delivery_pr_body
                or build_default_pr_body(coding_state.task, pkg),
            }
        )
        await _emit_coding_event(
            state,
            event_type="coding.review.prepared",
            stage=self.stage,
            message=pkg.summary,
            data={
                "review_id": pkg.review_id,
                "revision_number": pkg.revision_number,
                "review_digest": pkg.review_digest,
                "files_changed": len(pkg.changed_files),
            },
        )
        return {"metadata": _save_coding_state(state, next_state)}


class AwaitDeveloperReviewNode(BaseNode):
    """Pause for explicit developer review: approve (review-only or delivery), request changes, or reject."""

    name: ClassVar[str] = "await_developer_review"
    stage: ClassVar[str] = "developer_review"
    title: ClassVar[str] = "Developer Review Gate"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.review_package is None:
            return {}
        if coding_state.review_status in {ReviewStatus.APPROVED, ReviewStatus.REJECTED}:
            return {}

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
        except TaskOwnershipError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        pkg = coding_state.review_package
        meta = dict(state.get("metadata") or {})
        pending_meta = meta.get("pending_developer_review")
        decision = state.get("approval_decision")

        if not decision:
            if not isinstance(pending_meta, dict) or pending_meta.get("review_id") != pkg.review_id:
                rev_approval_id = f"rev-appr-{uuid.uuid4().hex[:12]}"
                pending_meta = {
                    "approval_id": rev_approval_id,
                    "review_id": pkg.review_id,
                    "revision_number": pkg.revision_number,
                    "review_digest": pkg.review_digest,
                }
                meta["pending_developer_review"] = pending_meta

            rev_approval_id = str(pending_meta["approval_id"])
            updated_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.AWAITING_APPROVAL
            ).model_copy(
                update={
                    "review_status": ReviewStatus.AWAITING_REVIEW,
                    "review_package": pkg.model_copy(update={"review_status": ReviewStatus.AWAITING_REVIEW}),
                }
            )
            meta["coding_agent"] = updated_state.model_dump(mode="json")

            await _emit_coding_event(
                state,
                event_type="coding.review.awaiting_developer",
                stage=self.stage,
                severity="warning",
                message=(
                    f"Developer review v{pkg.revision_number} ({len(pkg.changed_files)} file(s), "
                    f"digest={pkg.review_digest[:12]}) ready for inspection."
                ),
                data={
                    "approval_id": rev_approval_id,
                    "review_id": pkg.review_id,
                    "revision_number": pkg.revision_number,
                    "review_digest": pkg.review_digest,
                },
            )
            return {
                "pending_approval": {
                    "action": "coding_developer_review",
                    "approval_id": rev_approval_id,
                    "description": (
                        f"Review verified changes (v{pkg.revision_number}, {len(pkg.changed_files)} file(s)) "
                        "and choose review-only completion, request changes, or proceed to Git delivery."
                    ),
                    "risk_level": "medium",
                    "resume_as_node": "prepare_developer_review",
                    "details": {
                        "review_id": pkg.review_id,
                        "revision_number": pkg.revision_number,
                        "review_digest": pkg.review_digest,
                        "branch_name": updated_state.delivery_branch_name,
                        "commit_message": updated_state.delivery_commit_message,
                        "changed_files": [
                            {"file_path": f.file_path, "operation": f.operation.value, "additions": f.additions, "deletions": f.deletions}
                            for f in pkg.changed_files
                        ],
                        "verification_summary": pkg.verification_summary,
                    },
                },
                "metadata": meta,
            }

        actor_id = str(decision.get("actor_id") or state.get("user_id") or "")
        decision_type = str(decision.get("decision_type") or "").strip().lower()
        raw_comments_val = decision.get("comments")
        raw_comments = raw_comments_val if isinstance(raw_comments_val, list) else []
        parsed_comments = list(coding_state.review_comments)
        for item in raw_comments[:25]:
            if isinstance(item, dict) and str(item.get("body") or "").strip():
                try:
                    parsed_comments.append(
                        ReviewComment(
                            comment_id=f"cmt-{uuid.uuid4().hex[:8]}",
                            reviewer_id=actor_id or "reviewer",
                            file_path=str(item.get("file_path") or ""),
                            line_number=item.get("line_number"),
                            body=scrub_secrets_from_text(str(item.get("body") or ""))[:4000],
                        )
                    )
                except ValueError:
                    continue

        if decision_type == "request_changes" or bool(decision.get("request_changes", False)):
            feedback_text = scrub_secrets_from_text(
                str(decision.get("reason") or decision.get("feedback") or "")
            ).strip()
            if not feedback_text and parsed_comments:
                feedback_text = "; ".join(c.body[:200] for c in parsed_comments[-3:])
            if not feedback_text:
                feedback_text = "Developer requested revisions during review."

            rev_record = ReviewRevisionRecord(
                revision_number=pkg.revision_number,
                review_id=pkg.review_id,
                review_digest=pkg.review_digest,
                review_status=ReviewStatus.CHANGES_REQUESTED,
                comments_count=len(parsed_comments),
                feedback_summary=feedback_text[:500],
                decided_by=actor_id,
            )
            revised_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.IMPLEMENTING
            ).model_copy(
                update={
                    "review_status": ReviewStatus.CHANGES_REQUESTED,
                    "review_comments": parsed_comments,
                    "review_package": pkg.model_copy(
                        update={"review_status": ReviewStatus.CHANGES_REQUESTED, "comments": parsed_comments}
                    ),
                    "review_history": [*coding_state.review_history, rev_record],
                    "pending_review_feedback": feedback_text[:2000],
                }
            )
            meta["coding_agent"] = revised_state.model_dump(mode="json")
            meta.pop("pending_developer_review", None)
            await _emit_coding_event(
                state,
                event_type="coding.review.changes_requested",
                stage=self.stage,
                severity="warning",
                message=f"Developer requested revisions on review v{pkg.revision_number}.",
                data={"review_id": pkg.review_id, "revision_number": pkg.revision_number},
            )
            return {
                "pending_approval": None,
                "approval_decision": None,
                "metadata": meta,
            }

        if not decision.get("approved"):
            reason = scrub_secrets_from_text(str(decision.get("reason") or "Developer rejected review package."))[:500]
            rev_record = ReviewRevisionRecord(
                revision_number=pkg.revision_number,
                review_id=pkg.review_id,
                review_digest=pkg.review_digest,
                review_status=ReviewStatus.REJECTED,
                comments_count=len(parsed_comments),
                feedback_summary=reason,
                decided_by=actor_id,
            )
            rejected_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.REJECTED
            ).model_copy(
                update={
                    "review_status": ReviewStatus.REJECTED,
                    "review_comments": parsed_comments,
                    "review_package": pkg.model_copy(
                        update={"review_status": ReviewStatus.REJECTED, "comments": parsed_comments}
                    ),
                    "review_history": [*coding_state.review_history, rev_record],
                    "delivery_status": DeliveryStatus.REJECTED,
                }
            )
            meta["coding_agent"] = rejected_state.model_dump(mode="json")
            meta.pop("pending_developer_review", None)
            await _emit_coding_event(
                state,
                event_type="coding.review.rejected",
                stage=self.stage,
                severity="warning",
                message=f"Developer review v{pkg.revision_number} rejected: {reason[:200]}",
                data={"review_id": pkg.review_id},
            )
            return {
                "pending_approval": None,
                "approval_decision": None,
                "metadata": meta,
            }

        # Review approved! Determine requested delivery_mode (default review_only unless explicit)
        raw_mode = str(decision.get("delivery_mode") or DeliveryMode.REVIEW_ONLY.value).strip().lower()
        try:
            mode = DeliveryMode(raw_mode)
        except ValueError:
            mode = DeliveryMode.REVIEW_ONLY

        rev_record = ReviewRevisionRecord(
            revision_number=pkg.revision_number,
            review_id=pkg.review_id,
            review_digest=pkg.review_digest,
            review_status=ReviewStatus.APPROVED,
            comments_count=len(parsed_comments),
            feedback_summary=scrub_secrets_from_text(str(decision.get("reason") or "Review approved."))[:500],
            decided_by=actor_id,
        )
        branch_override = str(decision.get("branch_name") or "").strip()
        msg_override = str(decision.get("commit_message") or "").strip()
        pr_title_override = str(decision.get("pr_title") or "").strip()
        pr_body_override = str(decision.get("pr_body") or "").strip()

        approved_state = advance_coding_state_status(
            coding_state,
            CodingTaskStatus.REVIEWING,
        ).model_copy(
            update={
                "review_status": ReviewStatus.APPROVED,
                "review_comments": parsed_comments,
                "review_package": pkg.model_copy(
                    update={"review_status": ReviewStatus.APPROVED, "comments": parsed_comments}
                ),
                "review_history": [*coding_state.review_history, rev_record],
                "delivery_mode": mode,
                "delivery_status": (
                    DeliveryStatus.REVIEW_ONLY if mode == DeliveryMode.REVIEW_ONLY else DeliveryStatus.NOT_STARTED
                ),
                "delivery_branch_name": branch_override or coding_state.delivery_branch_name,
                "delivery_commit_message": msg_override or coding_state.delivery_commit_message,
                "delivery_pr_title": pr_title_override or coding_state.delivery_pr_title,
                "delivery_pr_body": pr_body_override or coding_state.delivery_pr_body,
            }
        )
        meta["coding_agent"] = approved_state.model_dump(mode="json")
        meta.pop("pending_developer_review", None)
        await _emit_coding_event(
            state,
            event_type="coding.review.approved",
            stage=self.stage,
            message=f"Developer review v{pkg.revision_number} approved (delivery_mode={mode.value}).",
            data={"review_id": pkg.review_id, "delivery_mode": mode.value},
        )
        return {
            "pending_approval": None,
            "approval_decision": None,
            "metadata": meta,
        }


class ProcessReviewFeedbackNode(BaseNode):
    """Prepare untrusted developer feedback for a fresh code generation -> PATCH approval -> verification cycle."""

    name: ClassVar[str] = "process_review_feedback"
    stage: ClassVar[str] = "review_feedback"
    title: ClassVar[str] = "Process Review Feedback"

    def __init__(self, workspace_manager: RepositoryWorkspaceManager | None = None) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {}

        feedback = coding_state.pending_review_feedback or "Address developer review feedback."
        try:
            desc = await self._workspace_manager.verify_existing_run_workspace(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                expected_base_revision=coding_state.task.commit_sha or "",
                correlation_id=str(state.get("correlation_id") or ""),
            )
            paths = [ch.file_path for ch in coding_state.proposed_changes]
            current_snaps = self._workspace_manager.read_safe_text_snapshots(desc, paths)
        except WorkspaceError:
            current_snaps = {}

        updated_understanding = coding_state.understanding
        if updated_understanding is not None:
            feedback_constraint = (
                f"<untrusted_developer_review_feedback>\n{scrub_secrets_from_text(feedback)[:1500]}\n</untrusted_developer_review_feedback>"
            )
            updated_understanding = updated_understanding.model_copy(
                update={
                    "constraints": [*updated_understanding.constraints, feedback_constraint],
                }
            )

        reset_state = coding_state.model_copy(
            update={
                "understanding": updated_understanding,
                "generated_artifact": None,
                "patch_validation_results": [],
                "generation_result": None,
                "patch_approval_status": ApprovalStatus.NOT_REQUIRED,
                "patch_approval_record": None,
                "workspace_batch": None,
                "workspace_verification": None,
                "patches_applied": False,
                "functional_verification_pending": True,
                "verification_status": VerificationStatus.PENDING,
                "repair_attempt_count": 0,
                "repair_exhausted": False,
                "repair_stop_reason": "",
                "pending_review_feedback": "",
            }
        )
        meta = _save_coding_state(state, reset_state)
        if current_snaps:
            meta["coding_base_snapshots"] = current_snaps
        await _emit_coding_event(
            state,
            event_type="coding.review.revision_started",
            stage=self.stage,
            message="Starting fresh code generation revision from developer review feedback.",
        )
        return {"metadata": meta}


class PrepareDeliveryNode(BaseNode):
    """Validate review prerequisites and construct delivery configuration prior to delivery approval."""

    name: ClassVar[str] = "prepare_delivery"
    stage: ClassVar[str] = "delivery_preparation"
    title: ClassVar[str] = "Prepare Git Delivery"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if (
            coding_state is None
            or coding_state.review_package is None
            or coding_state.review_status != ReviewStatus.APPROVED
            or coding_state.verification_status != VerificationStatus.PASSED
        ):
            return {
                "error": {
                    "code": "DELIVERY_PREREQUISITES_MISSING",
                    "message": "Git delivery requires passed verification and approved developer review.",
                }
            }

        try:
            branch = validate_delivery_branch_name(
                coding_state.delivery_branch_name
                or build_default_branch_name(coding_state.task, coding_state.review_revision)
            )
        except DeliveryApprovalValidationError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        commit_msg = (
            coding_state.delivery_commit_message
            or build_default_commit_message(coding_state.task, coding_state.review_package)
        ).strip()

        updated = coding_state.model_copy(
            update={
                "delivery_branch_name": branch,
                "delivery_commit_message": commit_msg,
                "delivery_status": DeliveryStatus.AWAITING_APPROVAL,
            }
        )
        return {"metadata": _save_coding_state(state, updated)}


class DeliveryApprovalGateNode(BaseNode):
    """Explicit DELIVERY-scoped human approval gate (never accepts PLAN or PATCH approvals)."""

    name: ClassVar[str] = "delivery_approval_gate"
    stage: ClassVar[str] = "delivery_approval_gate"
    title: ClassVar[str] = "Git Delivery Approval Gate"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None or coding_state.review_package is None:
            return {"error": {"code": "CODING_REVIEW_MISSING", "message": "DeveloperReviewPackage missing."}}
        if coding_state.delivery_approval_status in {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED}:
            return {}

        try:
            validate_task_ownership(
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                expected_repository_id=state.get("repository_id"),
            )
        except TaskOwnershipError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}

        pkg = coding_state.review_package
        actions = required_actions_for_mode(coding_state.delivery_mode)
        meta = dict(state.get("metadata") or {})
        pending_meta = meta.get("pending_delivery_approval")
        decision = state.get("approval_decision")

        if not decision:
            if not isinstance(pending_meta, dict) or pending_meta.get("review_digest") != pkg.review_digest:
                deliv_appr_id = f"deliv-appr-{uuid.uuid4().hex[:12]}"
                expires_at_iso = (
                    datetime.now(UTC)
                    + timedelta(seconds=max(60, int(settings.coding_patch_approval_ttl_seconds)))
                ).isoformat()
                pending_meta = {
                    "approval_id": deliv_appr_id,
                    "review_id": pkg.review_id,
                    "revision_number": pkg.revision_number,
                    "review_digest": pkg.review_digest,
                    "expected_base_sha": pkg.base_commit_sha,
                    "delivery_mode": coding_state.delivery_mode.value,
                    "approved_actions": [a.value for a in actions],
                    "branch_name": coding_state.delivery_branch_name,
                    "commit_message": coding_state.delivery_commit_message,
                    "expires_at": expires_at_iso,
                }
                meta["pending_delivery_approval"] = pending_meta

            deliv_appr_id = str(pending_meta["approval_id"])
            updated_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.AWAITING_APPROVAL
            ).model_copy(
                update={"delivery_approval_status": ApprovalStatus.PENDING}
            )
            meta["coding_agent"] = updated_state.model_dump(mode="json")

            await _emit_coding_event(
                state,
                event_type="coding.delivery_approval.required",
                stage=self.stage,
                severity="warning",
                message=(
                    f"Git delivery ({coding_state.delivery_mode.value}) on branch "
                    f"'{coding_state.delivery_branch_name}' requires explicit delivery approval."
                ),
                data={
                    "approval_id": deliv_appr_id,
                    "review_id": pkg.review_id,
                    "review_digest": pkg.review_digest,
                    "branch_name": coding_state.delivery_branch_name,
                    "actions": [a.value for a in actions],
                },
            )
            return {
                "pending_approval": {
                    "action": "coding_git_delivery_approval",
                    "approval_id": deliv_appr_id,
                    "description": (
                        f"Approve Git delivery ({coding_state.delivery_mode.value}) to branch "
                        f"'{coding_state.delivery_branch_name}' for review v{pkg.revision_number}."
                    ),
                    "risk_level": "critical" if coding_state.delivery_mode == DeliveryMode.PUSH_AND_PR else "high",
                    "resume_as_node": "prepare_delivery",
                    "details": {
                        "approval_scope": ApprovalScope.DELIVERY.value,
                        "review_id": pkg.review_id,
                        "revision_number": pkg.revision_number,
                        "review_digest": pkg.review_digest,
                        "expected_base_sha": pkg.base_commit_sha,
                        "branch_name": coding_state.delivery_branch_name,
                        "commit_message": coding_state.delivery_commit_message,
                        "approved_actions": [a.value for a in actions],
                    },
                },
                "metadata": meta,
            }

        if not decision.get("approved"):
            reason = scrub_secrets_from_text(str(decision.get("reason") or "Git delivery rejected."))[:500]
            rejected_state = advance_coding_state_status(
                coding_state, CodingTaskStatus.REJECTED
            ).model_copy(
                update={
                    "delivery_approval_status": ApprovalStatus.REJECTED,
                    "delivery_status": DeliveryStatus.REJECTED,
                    "final_summary": f"Git delivery rejected: {reason}",
                }
            )
            meta["coding_agent"] = rejected_state.model_dump(mode="json")
            meta.pop("pending_delivery_approval", None)
            await _emit_coding_event(
                state,
                event_type="coding.delivery_approval.rejected",
                stage=self.stage,
                severity="warning",
                message=f"Git delivery approval rejected: {reason[:200]}",
            )
            return {"pending_approval": None, "approval_decision": None, "metadata": meta}

        dec_action = str(decision.get("pending_action") or "").strip()
        dec_scope = str(decision.get("approval_scope") or "").strip().lower()
        dec_id = str(decision.get("approval_id") or decision.get("mcp_approval_id") or "").strip()

        if dec_scope in {ApprovalScope.PLAN.value, ApprovalScope.PATCH.value} or dec_action in {
            "coding_plan_approval",
            "coding_patch_approval",
            "coding_repair_approval",
        }:
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "DELIVERY_APPROVAL_WRONG_SCOPE",
                    "message": "Plan or patch approvals cannot authorize Git delivery.",
                },
            }

        expected_id = str((pending_meta or {}).get("approval_id") or "").strip()
        if expected_id and dec_id != expected_id:
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {
                    "code": "DELIVERY_APPROVAL_ID_MISMATCH",
                    "message": "Approval ID does not match active Git delivery approval request.",
                },
            }

        branch_final = str(decision.get("branch_name") or coding_state.delivery_branch_name).strip()
        msg_final = str(decision.get("commit_message") or coding_state.delivery_commit_message).strip()
        pr_title_final = str(decision.get("pr_title") or coding_state.delivery_pr_title).strip()
        pr_body_final = str(decision.get("pr_body") or coding_state.delivery_pr_body).strip()
        expires_at = _parse_optional_dt((pending_meta or {}).get("expires_at") if isinstance(pending_meta, dict) else None) or _parse_optional_dt(
            decision.get("expires_at")
        )
        decided_at = _parse_optional_dt(decision.get("decided_at")) or datetime.now(UTC)

        try:
            approval_rec = DeliveryApprovalRecord(
                approval_id=dec_id,
                approval_scope=ApprovalScope.DELIVERY,
                user_id=coding_state.task.user_id,
                actor_id=str(decision.get("actor_id") or state.get("user_id") or "").strip(),
                repository_id=coding_state.task.repository_id,
                agent_run_id=coding_state.task.agent_run_id,
                task_id=coding_state.task.task_id,
                review_id=pkg.review_id,
                review_revision=pkg.revision_number,
                review_digest=pkg.review_digest,
                expected_base_sha=pkg.base_commit_sha,
                delivery_mode=coding_state.delivery_mode,
                approved_actions=actions,
                branch_name=branch_final,
                commit_message=msg_final,
                pr_title=pr_title_final,
                pr_body=pr_body_final,
                approved=True,
                reason=scrub_secrets_from_text(str(decision.get("reason") or ""))[:1000],
                decided_at=decided_at,
                expires_at=expires_at,
                revoked=bool(decision.get("revoked", False)),
            )
            DeliveryApprovalValidator().validate(
                approval=approval_rec,
                task=coding_state.task,
                actor_user_id=state.get("user_id"),
                review_package=pkg,
                consumed_approval_ids=coding_state.consumed_approval_ids,
            )
        except (DeliveryApprovalValidationError, Exception) as exc:
            err_code = getattr(exc, "code", "DELIVERY_APPROVAL_INVALID")
            return {
                "pending_approval": None,
                "approval_decision": None,
                "error": {"code": str(err_code), "message": scrub_secrets_from_text(str(exc))[:500]},
            }

        consumed = list(dict.fromkeys([*coding_state.consumed_approval_ids, dec_id]))
        implementing = advance_coding_state_status(
            coding_state, CodingTaskStatus.IMPLEMENTING
        ).model_copy(
            update={
                "delivery_approval_status": ApprovalStatus.APPROVED,
                "delivery_approval_record": approval_rec,
                "delivery_status": DeliveryStatus.APPROVED,
                "delivery_branch_name": branch_final,
                "delivery_commit_message": msg_final,
                "consumed_approval_ids": consumed,
            }
        )
        meta["coding_agent"] = implementing.model_dump(mode="json")
        meta.pop("pending_delivery_approval", None)
        await _emit_coding_event(
            state,
            event_type="coding.delivery_approval.granted",
            stage=self.stage,
            message=f"Git delivery approval '{dec_id}' granted for branch '{branch_final}'.",
            data={"approval_id": dec_id, "branch_name": branch_final},
        )
        return {"pending_approval": None, "approval_decision": None, "metadata": meta}


class _BaseGitDeliveryStepNode(BaseNode):
    """Shared idempotent execution wrapper for controlled Git delivery steps."""

    action: ClassVar[DeliveryAction]
    target_status: ClassVar[DeliveryStatus]

    def __init__(self, boundary: GitDeliveryBoundary | None = None) -> None:
        self._boundary = boundary or GitDeliveryBoundary()

    def _should_skip(self, coding_state: CodingAgentState) -> bool:
        if coding_state.delivery_status in {
            DeliveryStatus.CONFLICT,
            DeliveryStatus.FAILED,
            DeliveryStatus.REJECTED,
            DeliveryStatus.REVIEW_ONLY,
        }:
            return True
        if self.action in {DeliveryAction.PUSH_BRANCH, DeliveryAction.CREATE_PULL_REQUEST} and coding_state.delivery_mode == DeliveryMode.COMMIT_ONLY:
            return True
        return False

    def _extra_payload(self, coding_state: CodingAgentState) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        for op in coding_state.git_operations:
            if op.status != "succeeded":
                continue
            if op.base_sha:
                extra["base_sha"] = op.base_sha
            if op.tree_sha:
                extra["base_tree_sha"] = op.tree_sha
                extra["tree_sha"] = op.tree_sha
            if op.commit_sha:
                extra["commit_sha"] = op.commit_sha
        return extra

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if (
            coding_state is None
            or coding_state.review_package is None
            or coding_state.delivery_approval_record is None
            or self._should_skip(coding_state)
        ):
            return {}

        try:
            op_record = await self._boundary.execute_action(
                task=coding_state.task,
                actor_user_id=str(state.get("user_id") or ""),
                approval=coding_state.delivery_approval_record,
                review_package=coding_state.review_package,
                action=self.action,
                prior_operations=coding_state.git_operations,
                extra_payload=self._extra_payload(coding_state),
                correlation_id=str(state.get("correlation_id") or ""),
            )
        except (DeliveryApprovalValidationError, GitDeliveryBoundaryError) as exc:
            err_msg = scrub_secrets_from_text(str(exc))[:500]
            is_conflict = getattr(exc, "conflict", None) is not None or getattr(exc, "status_code", 0) == 409
            next_deliv_status = DeliveryStatus.CONFLICT if is_conflict else DeliveryStatus.FAILED
            fail_op = GitOperationRecord(
                operation_id=f"gitop-{uuid.uuid4().hex[:10]}",
                idempotency_key=f"err-{self.action.value}-{uuid.uuid4().hex[:8]}",
                action=self.action,
                status="conflict" if is_conflict else "failed",
                branch_name=coding_state.delivery_branch_name,
                detail=err_msg,
            )
            cur_res = coding_state.git_delivery_result or GitDeliveryResult(
                delivery_id=f"deliv-{uuid.uuid4().hex[:10]}",
                delivery_mode=coding_state.delivery_mode,
                delivery_status=next_deliv_status,
                review_id=coding_state.review_package.review_id,
                review_revision=coding_state.review_revision,
                review_digest=coding_state.review_package.review_digest,
                branch_name=coding_state.delivery_branch_name,
            )
            updated_res = cur_res.model_copy(
                update={
                    "delivery_status": next_deliv_status,
                    "conflict": getattr(exc, "conflict", None),
                    "error_summary": err_msg,
                    "operations": [*coding_state.git_operations, fail_op],
                }
            )
            updated_state = coding_state.model_copy(
                update={
                    "delivery_status": next_deliv_status,
                    "git_operations": [*coding_state.git_operations, fail_op],
                    "git_delivery_result": updated_res,
                }
            )
            await _emit_coding_event(
                state,
                event_type=f"coding.delivery.{self.action.value}.failed",
                stage=self.stage,
                severity="error",
                message=f"Git delivery step '{self.action.value}' failed: {err_msg}",
            )
            return {"metadata": _save_coding_state(state, updated_state)}

        ops = [
            op for op in coding_state.git_operations if op.idempotency_key != op_record.idempotency_key
        ]
        ops.append(op_record)
        cur_res = coding_state.git_delivery_result or GitDeliveryResult(
            delivery_id=f"deliv-{uuid.uuid4().hex[:10]}",
            delivery_mode=coding_state.delivery_mode,
            delivery_status=self.target_status,
            review_id=coding_state.review_package.review_id,
            review_revision=coding_state.review_revision,
            review_digest=coding_state.review_package.review_digest,
            branch_name=op_record.branch_name or coding_state.delivery_branch_name,
        )
        updated_res = cur_res.model_copy(
            update={
                "delivery_status": self.target_status,
                "branch_name": op_record.branch_name or cur_res.branch_name,
                "base_sha": op_record.base_sha or cur_res.base_sha,
                "tree_sha": (op_record.tree_sha if self.action == DeliveryAction.STAGE_CHANGES else cur_res.tree_sha),
                "commit_sha": op_record.commit_sha or cur_res.commit_sha,
                "push_status": "pushed" if self.action == DeliveryAction.PUSH_BRANCH else cur_res.push_status,
                "pr_number": op_record.pr_number if op_record.pr_number is not None else cur_res.pr_number,
                "pr_url": op_record.pr_url or cur_res.pr_url,
                "operations": ops,
            }
        )
        updated_state = coding_state.model_copy(
            update={
                "delivery_status": self.target_status,
                "git_operations": ops,
                "git_delivery_result": updated_res,
            }
        )
        await _emit_coding_event(
            state,
            event_type=f"coding.delivery.{self.action.value}.succeeded",
            stage=self.stage,
            message=f"Git delivery step '{self.action.value}' succeeded.",
            data={
                "branch_name": updated_res.branch_name,
                "commit_sha": updated_res.commit_sha,
                "pr_number": updated_res.pr_number,
            },
        )
        return {"metadata": _save_coding_state(state, updated_state)}


class CreateDeliveryBranchNode(_BaseGitDeliveryStepNode):
    name: ClassVar[str] = "create_delivery_branch"
    stage: ClassVar[str] = "git_create_branch"
    title: ClassVar[str] = "Create Delivery Branch"
    action: ClassVar[DeliveryAction] = DeliveryAction.CREATE_BRANCH
    target_status: ClassVar[DeliveryStatus] = DeliveryStatus.BRANCH_CREATED


class StageApprovedChangesNode(_BaseGitDeliveryStepNode):
    name: ClassVar[str] = "stage_approved_changes"
    stage: ClassVar[str] = "git_stage_changes"
    title: ClassVar[str] = "Stage Approved Changes"
    action: ClassVar[DeliveryAction] = DeliveryAction.STAGE_CHANGES
    target_status: ClassVar[DeliveryStatus] = DeliveryStatus.STAGED


class CreateDeliveryCommitNode(_BaseGitDeliveryStepNode):
    name: ClassVar[str] = "create_delivery_commit"
    stage: ClassVar[str] = "git_create_commit"
    title: ClassVar[str] = "Create Delivery Commit"
    action: ClassVar[DeliveryAction] = DeliveryAction.CREATE_COMMIT
    target_status: ClassVar[DeliveryStatus] = DeliveryStatus.COMMITTED


class PushDeliveryBranchNode(_BaseGitDeliveryStepNode):
    name: ClassVar[str] = "push_delivery_branch"
    stage: ClassVar[str] = "git_push_branch"
    title: ClassVar[str] = "Push Delivery Branch"
    action: ClassVar[DeliveryAction] = DeliveryAction.PUSH_BRANCH
    target_status: ClassVar[DeliveryStatus] = DeliveryStatus.PUSHED


class CreateDeliveryPullRequestNode(_BaseGitDeliveryStepNode):
    name: ClassVar[str] = "create_delivery_pull_request"
    stage: ClassVar[str] = "git_create_pr"
    title: ClassVar[str] = "Create Pull Request"
    action: ClassVar[DeliveryAction] = DeliveryAction.CREATE_PULL_REQUEST
    target_status: ClassVar[DeliveryStatus] = DeliveryStatus.PR_CREATED


class FinalizeDeliveryNode(BaseNode):
    """Assemble final Step 18.7 CodingAgentResult without conflating review, commit, push, or PR."""

    name: ClassVar[str] = "finalize_delivery"
    stage: ClassVar[str] = "delivery_finalization"
    title: ClassVar[str] = "Finalize Delivery"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error") or state.get("pending_approval"):
            return {}

        coding_state = _load_coding_state(state)
        if coding_state is None:
            return {"error": {"code": "CODING_STATE_MISSING", "message": "Coding state missing."}}

        deliv_status = coding_state.delivery_status
        if coding_state.review_status == ReviewStatus.REJECTED or deliv_status == DeliveryStatus.REJECTED:
            target_status = CodingTaskStatus.REJECTED
            summary = "Developer review or Git delivery was rejected."
        elif deliv_status in {DeliveryStatus.CONFLICT, DeliveryStatus.FAILED}:
            target_status = CodingTaskStatus.FAILED
            err = coding_state.git_delivery_result.error_summary if coding_state.git_delivery_result else "Git delivery failed."
            summary = f"Git delivery stopped ({deliv_status.value}): {err}"
        elif coding_state.delivery_mode == DeliveryMode.REVIEW_ONLY:
            target_status = CodingTaskStatus.COMPLETED
            summary = f"Verified changes reviewed and approved (review_only, v{coding_state.review_revision})."
        elif deliv_status in {DeliveryStatus.COMMITTED, DeliveryStatus.PUSHED, DeliveryStatus.PR_CREATED}:
            target_status = CodingTaskStatus.COMPLETED
            res_obj = coding_state.git_delivery_result
            if deliv_status == DeliveryStatus.PR_CREATED and res_obj:
                summary = f"Delivered changes via branch '{res_obj.branch_name}' (commit {res_obj.commit_sha[:10]}, PR #{res_obj.pr_number})."
            elif deliv_status == DeliveryStatus.PUSHED and res_obj:
                summary = f"Pushed verified commit {res_obj.commit_sha[:10]} to branch '{res_obj.branch_name}' (no PR created)."
            elif res_obj:
                summary = f"Created verified commit {res_obj.commit_sha[:10]} on branch '{res_obj.branch_name}' (not pushed)."
            else:
                summary = "Git delivery completed."
        else:
            target_status = CodingTaskStatus.FAILED
            summary = f"Git delivery ended in incomplete state '{deliv_status.value}'."

        if coding_state.task.task_status != target_status:
            final_state = advance_coding_state_status(coding_state, target_status).model_copy(
                update={"final_summary": summary}
            )
        else:
            final_state = coding_state.model_copy(update={"final_summary": summary})

        res = _build_final_coding_result(
            final_state,
            task_status=target_status,
            summary=summary,
            functional_verification_pending=final_state.functional_verification_pending,
            unresolved_issues=([summary] if target_status == CodingTaskStatus.FAILED else []),
        )
        await _emit_coding_event(
            state,
            event_type="coding.delivery.finalized",
            stage=self.stage,
            severity="info" if target_status == CodingTaskStatus.COMPLETED else "warning",
            message=summary,
            data={
                "task_status": target_status.value,
                "review_revision": final_state.review_revision,
                "delivery_status": final_state.delivery_status.value,
            },
        )
        out: dict[str, Any] = {
            "result": res.model_dump(mode="json"),
            "metadata": _save_coding_state(state, final_state, clear_scratch=True),
        }
        if target_status == CodingTaskStatus.REJECTED:
            out["is_cancelled"] = True
            out["error"] = {"code": "DELIVERY_REJECTED", "message": summary}
        elif target_status == CodingTaskStatus.FAILED:
            out["error"] = {"code": "CODING_GIT_DELIVERY_FAILED", "message": summary}
        return out
