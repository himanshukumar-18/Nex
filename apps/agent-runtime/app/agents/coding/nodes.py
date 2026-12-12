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

import logging
import uuid
from typing import Any, ClassVar

from app.agents.coding.analyzer import RepositoryTaskAnalyzer
from app.agents.coding.assembler import (
    RepositoryContextAssembler,
    validate_context_package,
)
from app.agents.coding.contracts import (
    ApprovalStatus,
    ChangeValidationStatus,
    ClarificationStatus,
    CodeChange,
    CodeGenerationResult,
    CodingAgentResult,
    CodingAgentState,
    CodingTask,
    CodingTaskStatus,
    GenerationStatus,
    ImpactSummary,
    RepositoryAnalysis,
    RepositoryDependency,
)
from app.agents.coding.dependencies import RepositoryDependencyAnalyzer
from app.agents.coding.generation import CodeGenerationEngine, CodeGenerationValidator
from app.agents.coding.lifecycle import (
    TaskOwnershipError,
    advance_coding_state_status,
    validate_task_ownership,
)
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
from app.agents.events import runtime_event_publisher
from app.agents.nodes import BaseNode, check_cancelled
from app.agents.repo_intelligence.retriever import RetrievedEvidenceItem
from app.agents.state import AgentState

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
            CodingTaskStatus.COMPLETED,
        }:
            return {}

        approved_state = advance_coding_state_status(
            coding_state, CodingTaskStatus.IMPLEMENTING
        ).model_copy(
            update={
                "approval_status": ApprovalStatus.APPROVED,
                "final_summary": (
                    f"Implementation plan '{plan.plan_id}' approved; proceeding to code generation."
                ),
            }
        )
        return {
            "pending_approval": None,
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
        if coding_state.task.task_status in {CodingTaskStatus.REVIEWING, CodingTaskStatus.COMPLETED}:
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
        if coding_state.task.task_status in {CodingTaskStatus.REVIEWING, CodingTaskStatus.COMPLETED}:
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
        if coding_state.task.task_status in {CodingTaskStatus.REVIEWING, CodingTaskStatus.COMPLETED}:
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
        if coding_state.task.task_status in {CodingTaskStatus.REVIEWING, CodingTaskStatus.COMPLETED}:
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
