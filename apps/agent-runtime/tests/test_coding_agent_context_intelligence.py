"""Step 18.3 — Repository Context Intelligence, File Selection, Dependencies & Context Assembly Tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from app.agents.coding import (
    CodingAgentWorkflow,
    CodingPlan,
    CodingPlanStep,
    CodingTask,
    FileRelevanceCategory,
    FileSelectionStatus,
    RelationshipConfidence,
    RepositoryAnalysis,
    RepositoryContextAssembler,
    RepositoryDependencyAnalyzer,
    RepositoryFileSelector,
    RepositoryStructureAnalyzer,
    RepositoryStructureSummary,
    TaskUnderstanding,
    validate_context_package,
)
from app.agents.coding.generation import CodeGenerationLLMOutput, GeneratedChangeLLMItem
from app.agents.coding.planner import CodingPlanLLMOutput, CodingPlanStepLLMOutput
from app.agents.coding.understanding import TaskUnderstandingLLMOutput
from app.agents.repo_intelligence.retriever import (
    RetrievalBundle,
    RetrievedEvidenceItem,
)
from app.workflows.context import WorkflowContext
from langgraph.checkpoint.memory import MemorySaver


def _sample_task(target_path: str = "") -> CodingTask:
    return CodingTask(
        task_id="task-183",
        agent_run_id="run-183",
        repository_id="11111111-1111-4111-8111-111111111111",
        user_id="user-183",
        instruction="Update SandboxExecutionSerializer and tests",
        target_path=target_path,
    )


def _sample_understanding() -> TaskUnderstanding:
    return TaskUnderstanding(
        original_instruction="Update SandboxExecutionSerializer and tests",
        normalized_description="Update SandboxExecutionSerializer and tests",
        primary_objective="Update SandboxExecutionSerializer",
        relevant_keywords=["SandboxExecutionSerializer", "sandbox", "serializers"],
        acceptance_criteria=["Serializer and tests pass"],
    )


# ---------------------------------------------------------------------------
# Phase 2 — Repository Structure Analyzer Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_structure_analyzer_handles_monorepo_and_missing_metadata() -> None:
    task = _sample_task()
    analysis = RepositoryAnalysis(
        repository_id=task.repository_id,
        confirmed_files=[
            "apps/backend/apps/sandbox/models.py",
            "apps/backend/apps/sandbox/serializers.py",
            "apps/backend/apps/sandbox/views.py",
            "apps/backend/apps/sandbox/tests/test_sandbox_api_and_security.py",
            "frontend/src/pages/RunDetailPage.jsx",
            "frontend/src/store/uiSlice.js",
            "pyproject.toml",
            "docs/DOCKER_SANDBOX.md",
        ],
    )
    analyzer = RepositoryStructureAnalyzer()

    # 1. Monorepo with indexed overview metadata
    overview = {
        "index": {"status": "ready", "indexed_files_count": 42},
        "languages": ["Python", "JavaScript"],
        "frameworks": ["Django", "React"],
        "entry_points": ["apps/backend/manage.py", "frontend/src/main.jsx"],
    }
    struct = await analyzer.analyze(task=task, analysis=analysis, overview_data=overview)
    assert struct.indexed is True
    assert "apps/backend" in struct.app_boundaries
    assert "frontend" in struct.app_boundaries
    assert "apps/backend/apps/sandbox/models.py" in struct.models
    assert "apps/backend/apps/sandbox/serializers.py" in struct.serializers_and_schemas
    assert "apps/backend/apps/sandbox/views.py" in struct.api_routes
    assert "frontend/src/pages/RunDetailPage.jsx" in struct.ui_components
    assert "frontend/src/store/uiSlice.js" in struct.state_management
    assert "pyproject.toml" in struct.manifests
    assert "docs/DOCKER_SANDBOX.md" in struct.documentation

    # 2. Missing overview & empty evidence reports unavailable_reasons explicitly
    empty_analysis = RepositoryAnalysis(repository_id=task.repository_id, degraded=True)
    missing_struct = await analyzer.analyze(task=task, analysis=empty_analysis, overview_data={})
    assert missing_struct.indexed is False
    assert len(missing_struct.unavailable_reasons) >= 1


# ---------------------------------------------------------------------------
# Phase 3 & 4 — File Selection & Symbol Retrieval Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_file_selector_ranks_deduplicates_categorizes_and_excludes_low_signal() -> None:
    task = _sample_task()
    understanding = _sample_understanding()
    plan = CodingPlan(
        plan_id="plan-183",
        task_id=task.task_id,
        summary="Update serializer and tests",
        primary_objective="Update SandboxExecutionSerializer",
        implementation_steps=[
            CodingPlanStep(
                step_id="step-1",
                title="Edit serializer",
                description="Update serializer fields",
                target_files=["apps/backend/apps/sandbox/serializers.py"],
            )
        ],
        affected_files=["apps/backend/apps/sandbox/serializers.py"],
        uncertain_files=["apps/backend/apps/sandbox/maybe_helper.py"],
        verification_strategy="Run pytest",
        acceptance_criteria=["Pass"],
    )
    structure = RepositoryStructureSummary(
        repository_id=task.repository_id,
        indexed=True,
        tests=["apps/backend/apps/sandbox/tests/test_sandbox_api_and_security.py"],
        config_files=["pyproject.toml"],
    )
    items = [
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/serializers.py",
            qualified_name="SandboxExecutionSerializer",
            kind="class",
            start_line=10,
            end_line=60,
            score=0.95,
            dependencies={"imports": ["apps/backend/apps/sandbox/models.py"]},
        ),
        # Duplicate file hit (different method/chunk) must deduplicate cleanly
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/serializers.py",
            qualified_name="SandboxExecutionSerializer.get_repository_full_name",
            kind="method",
            start_line=58,
            end_line=62,
            score=0.80,
        ),
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/models.py",
            qualified_name="SandboxExecution",
            kind="class",
            start_line=30,
            end_line=110,
            score=0.65,
        ),
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/tests/test_sandbox_api_and_security.py",
            qualified_name="test_structured_test_report",
            kind="function",
            start_line=260,
            end_line=310,
            score=0.70,
        ),
        # Low-signal unrelated file should be excluded
        RetrievedEvidenceItem(
            file_path="scripts/unrelated_banner.txt",
            start_line=1,
            end_line=5,
            score=0.05,
        ),
    ]
    analysis = RepositoryAnalysis(
        repository_id=task.repository_id,
        confirmed_files=[it.file_path for it in items],
    )

    selector = RepositoryFileSelector()
    selection, _ = await selector.select_files(
        task=task,
        understanding=understanding,
        plan=plan,
        analysis=analysis,
        structure=structure,
        evidence_items=items,
        allow_secondary_rag=False,
    )

    selected_paths = [c.file_path for c in selection.selected_files]
    assert selected_paths.count("apps/backend/apps/sandbox/serializers.py") == 1
    assert selected_paths[0] == "apps/backend/apps/sandbox/serializers.py"

    by_path = {c.file_path: c for c in selection.selected_files}
    assert by_path["apps/backend/apps/sandbox/serializers.py"].relevance_category == FileRelevanceCategory.PRIMARY
    assert by_path["apps/backend/apps/sandbox/models.py"].relevance_category == FileRelevanceCategory.DEPENDENCY
    assert by_path["apps/backend/apps/sandbox/tests/test_sandbox_api_and_security.py"].relevance_category == FileRelevanceCategory.TEST
    assert by_path["apps/backend/apps/sandbox/maybe_helper.py"].selection_status == FileSelectionStatus.UNCERTAIN

    excluded_paths = [c.file_path for c in selection.excluded_files]
    assert "scripts/unrelated_banner.txt" in excluded_paths


# ---------------------------------------------------------------------------
# Phase 5 — Dependency & Impact Analysis Tests
# ---------------------------------------------------------------------------


def test_dependency_analyzer_distinguishes_confirmed_inferred_and_detects_cycles() -> None:
    task = _sample_task()
    items = [
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/views.py",
            qualified_name="SandboxView",
            dependencies={"imports": ["apps/backend/apps/sandbox/a.py"]},
        ),
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/a.py",
            qualified_name="func_a",
            dependencies={"imports": ["apps/backend/apps/sandbox/b.py"]},
        ),
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/b.py",
            qualified_name="func_b",
            dependencies={"imports": ["apps/backend/apps/sandbox/a.py"]},
        ),
    ]
    from app.agents.coding.contracts import (
        RepositoryFileCandidate,
        RepositoryFileSelection,
    )

    selection = RepositoryFileSelection(
        repository_id=task.repository_id,
        agent_run_id=task.agent_run_id,
        selected_files=[
            RepositoryFileCandidate(
                file_path="apps/backend/apps/sandbox/views.py",
                relevance_category=FileRelevanceCategory.PRIMARY,
                relevance_score=0.9,
                selection_reason="primary",
            ),
            RepositoryFileCandidate(
                file_path="apps/backend/apps/sandbox/serializers.py",
                relevance_category=FileRelevanceCategory.DEPENDENCY,
                relevance_score=0.7,
                selection_reason="dep",
            ),
            RepositoryFileCandidate(
                file_path="apps/backend/apps/sandbox/a.py",
                relevance_category=FileRelevanceCategory.DEPENDENCY,
                relevance_score=0.6,
                selection_reason="dep",
            ),
            RepositoryFileCandidate(
                file_path="apps/backend/apps/sandbox/b.py",
                relevance_category=FileRelevanceCategory.DEPENDENCY,
                relevance_score=0.5,
                selection_reason="dep",
            ),
        ],
    )

    deps, impact = RepositoryDependencyAnalyzer().analyze(selection=selection, evidence_items=items)
    confirmed = [d for d in deps if d.confidence == RelationshipConfidence.CONFIRMED]
    inferred = [d for d in deps if d.confidence == RelationshipConfidence.INFERRED]
    assert len(confirmed) == 3
    assert any(d.relationship_type == "view_to_serializer" for d in inferred)
    assert len(impact.circular_dependencies) == 1


# ---------------------------------------------------------------------------
# Phase 6 — Context Assembly, Budget & Secret Redaction Tests
# ---------------------------------------------------------------------------


def test_context_assembler_enforces_budget_deduplicates_tracks_truncation_and_redacts() -> None:
    task = _sample_task()
    understanding = _sample_understanding()
    plan = CodingPlan(
        plan_id="plan-asm",
        task_id=task.task_id,
        summary="Assemble context",
        implementation_steps=[
            CodingPlanStep(step_id="step-1", title="Step 1", description="Desc")
        ],
    )
    structure = RepositoryStructureSummary(repository_id=task.repository_id, indexed=True)
    from app.agents.coding.contracts import (
        ImpactSummary,
        RepositoryFileCandidate,
        RepositoryFileSelection,
    )

    selection = RepositoryFileSelection(
        repository_id=task.repository_id,
        agent_run_id=task.agent_run_id,
        selected_files=[
            RepositoryFileCandidate(
                file_path="apps/backend/apps/sandbox/serializers.py",
                relevance_category=FileRelevanceCategory.PRIMARY,
                relevance_score=0.95,
                selection_reason="primary",
            ),
            RepositoryFileCandidate(
                file_path="apps/backend/apps/sandbox/models.py",
                relevance_category=FileRelevanceCategory.DEPENDENCY,
                relevance_score=0.6,
                selection_reason="dep",
            ),
        ],
    )
    items = [
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/serializers.py",
            qualified_name="SandboxExecutionSerializer",
            kind="class",
            start_line=1,
            end_line=20,
            snippet="token=sk-SecretShouldRedact1234567890\n" + ("A" * 350),
            score=0.95,
        ),
        # Exact duplicate span must be dropped
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/serializers.py",
            qualified_name="SandboxExecutionSerializer",
            kind="class",
            start_line=1,
            end_line=20,
            snippet="duplicate",
            score=0.90,
        ),
        RetrievedEvidenceItem(
            file_path="apps/backend/apps/sandbox/models.py",
            qualified_name="SandboxExecution",
            kind="class",
            start_line=1,
            end_line=30,
            snippet="B" * 400,
            score=0.60,
        ),
    ]

    pkg = RepositoryContextAssembler().assemble(
        task=task,
        understanding=understanding,
        plan=plan,
        structure=structure,
        selection=selection,
        dependencies=[],
        impact_summary=ImpactSummary(),
        evidence_items=items,
        max_context_chars=500,
    )
    assert validate_context_package(pkg) == []
    assert pkg.used_chars <= 500
    assert pkg.truncated is True
    assert "apps/backend/apps/sandbox/models.py" in pkg.omitted_files
    assert len(pkg.snippets) == 1
    assert "sk-SecretShouldRedact" not in pkg.snippets[0].content
    assert "[REDACTED]" in pkg.snippets[0].content
    assert len(pkg.symbol_references) == 2


# ---------------------------------------------------------------------------
# Phase 8 — End-to-End CodingAgentWorkflow Integration (Step 18.3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workflow_runs_step18_3_pipeline_and_preserves_context_package_across_approval() -> None:
    wf = CodingAgentWorkflow(checkpointer=MemorySaver())
    understanding_out = TaskUnderstandingLLMOutput(
        normalized_description="Update SandboxExecutionSerializer",
        primary_objective="Update SandboxExecutionSerializer",
        relevant_keywords=["SandboxExecutionSerializer", "sandbox"],
        acceptance_criteria=["Tests pass"],
        confidence_score=0.9,
    )
    plan_out = CodingPlanLLMOutput(
        summary="Update SandboxExecutionSerializer",
        primary_objective="Update SandboxExecutionSerializer",
        implementation_steps=[
            CodingPlanStepLLMOutput(
                step_id="step-1",
                title="Edit serializer",
                description="Add field",
                target_files=["apps/backend/apps/sandbox/serializers.py"],
            )
        ],
        affected_files=["apps/backend/apps/sandbox/serializers.py"],
        verification_strategy="Run pytest",
        acceptance_criteria=["Pass"],
    )
    bundle = RetrievalBundle(
        repository_id="11111111-1111-4111-8111-111111111111",
        query="Update SandboxExecutionSerializer",
        items=[
            RetrievedEvidenceItem(
                file_path="apps/backend/apps/sandbox/serializers.py",
                qualified_name="SandboxExecutionSerializer",
                kind="class",
                start_line=10,
                end_line=50,
                snippet="class SandboxExecutionSerializer:",
                score=0.93,
            )
        ],
    )
    ctx = WorkflowContext(
        run_id="run-step183-e2e",
        command="coding",
        task_description="Update SandboxExecutionSerializer",
        repository_id="11111111-1111-4111-8111-111111111111",
        user_id="user-183",
    )

    with (
        patch("app.agents.execution.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.graph_factory.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.nodes.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.understanding.invoke_structured_llm", AsyncMock(return_value=understanding_out)),
        patch("app.agents.coding.planner.invoke_structured_llm", AsyncMock(return_value=plan_out)),
        patch(
            "app.agents.coding.generation.invoke_structured_llm",
            AsyncMock(
                return_value=CodeGenerationLLMOutput(
                    generation_summary="Created helper",
                    changes=[
                        GeneratedChangeLLMItem(
                            file_path="apps/backend/apps/sandbox/helper.py",
                            operation="create",
                            change_summary="Add helper",
                            generated_content="def ok():\n    return True\n",
                            related_plan_steps=["step-1"],
                        )
                    ],
                )
            ),
        ),
        patch("app.agents.coding.analyzer.retrieve_repository_evidence", AsyncMock(return_value=bundle)),
        patch(
            "app.agents.coding.structure.RepositoryStructureAnalyzer.fetch_overview_metadata",
            AsyncMock(return_value=({"index": {"status": "ready", "indexed_files_count": 10}}, [])),
        ),
    ):
        paused = await wf.execute(ctx)
        assert paused.status == "waiting_approval"

        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {"approved": True, "actor_id": "user-183", "reason": "Go"},
                "pending_approval": None,
            },
            as_node="validate_context_package",
        )
        paused_patch = await wf.execute(
            WorkflowContext(
                run_id=ctx.run_id,
                command="coding",
                user_id="user-183",
                repository_id=ctx.repository_id,
                resume=True,
            )
        )
        snap_review = await wf.graph.aget_state({"configurable": {"thread_id": ctx.run_id}})

    assert paused_patch.status == "waiting_approval"
    assert paused_patch.result["pending_approval"]["action"] == "coding_patch_approval"
    assert snap_review.values["result"]["file_selection"]["selected_files"][0]["file_path"] == "apps/backend/apps/sandbox/serializers.py"
    assert snap_review.values["result"]["context_package"]["snippets"][0]["symbol_name"] == "SandboxExecutionSerializer"
