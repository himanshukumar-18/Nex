"""Step 18.2 — Task Understanding, Repository Analysis, Planning & Clarification Tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.agents.coding import (
    ClarificationStatus,
    CodingAgentWorkflow,
    CodingPlan,
    CodingPlanStep,
    CodingTask,
    ImplementationPlanner,
    RepositoryAnalysis,
    RepositoryTaskAnalyzer,
    TaskCategory,
    TaskUnderstanding,
    TaskUnderstandingEngine,
    evaluate_clarification,
    validate_coding_plan,
)
from app.agents.coding.planner import CodingPlanLLMOutput, CodingPlanStepLLMOutput
from app.agents.coding.understanding import TaskUnderstandingLLMOutput
from app.agents.exceptions import LLMInvalidRequestError, LLMTimeoutError
from app.agents.repo_intelligence.retriever import (
    RetrievalBundle,
    RetrievedEvidenceItem,
)
from app.workflows.context import WorkflowContext
from langgraph.checkpoint.memory import MemorySaver


def _make_task(instruction: str = "Add rate limiting to login view", target_path: str = "") -> CodingTask:
    return CodingTask(
        task_id="task-182",
        agent_run_id="run-182",
        repository_id="11111111-1111-4111-8111-111111111111",
        user_id="user-182",
        instruction=instruction,
        target_path=target_path,
    )


# ---------------------------------------------------------------------------
# Phase 2 & 5 — Task Understanding & Clarification Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_understanding_feature_bugfix_and_refactoring_categories() -> None:
    engine = TaskUnderstandingEngine()

    for category, instr in [
        (TaskCategory.FEATURE_IMPLEMENTATION, "Add CSV export endpoint for agent runs"),
        (TaskCategory.BUG_FIXING, "Fix 500 error when repository has no commits"),
        (TaskCategory.REFACTORING, "Extract shared token redaction helper in sandbox models"),
    ]:
        llm_out = TaskUnderstandingLLMOutput(
            normalized_description=instr,
            task_category=category,
            primary_objective=instr,
            expected_outcome="Clean, tested implementation",
            functional_requirements=["Preserve existing API contracts"],
            technical_requirements=["Add unit tests"],
            constraints=["Do not break backwards compatibility"],
            explicit_exclusions=["No database schema redesign"],
            relevant_keywords=["export", "repository"],
            acceptance_criteria=["Existing tests pass"],
            confidence_score=0.9,
        )
        with patch(
            "app.agents.coding.understanding.invoke_structured_llm",
            AsyncMock(return_value=llm_out),
        ):
            res = await engine.understand(_make_task(instr))
        assert res.task_category == category
        assert res.confidence_level == "high"
        assert res.constraints == ["Do not break backwards compatibility"]
        assert res.explicit_exclusions == ["No database schema redesign"]


@pytest.mark.asyncio
async def test_task_understanding_rejects_malformed_llm_output() -> None:
    engine = TaskUnderstandingEngine()
    bad_runnable = AsyncMock(return_value={"unexpected": "missing_required_fields"})
    with (
        patch("app.agents.coding.llm_utils.llm_provider.get_structured_model", return_value=bad_runnable),
        pytest.raises(LLMInvalidRequestError),
    ):
        await engine.understand(_make_task("Update auth logic"))


def test_clarification_rules_for_ambiguity_conflicts_and_unsupported_tasks() -> None:
    # 1. Conflicting requirements require clarification even with medium score
    conflicting = TaskUnderstanding(
        original_instruction="Make endpoint public and require admin auth",
        normalized_description="Conflicting auth requirement",
        primary_objective="Update endpoint auth",
        ambiguities=["Conflicting requirement: public access vs admin-only"],
        confidence_score=0.6,
    )
    res_conflict = evaluate_clarification(conflicting)
    assert res_conflict.status == ClarificationStatus.CLARIFICATION_REQUIRED
    assert res_conflict.can_generate_plan is False
    assert len(res_conflict.questions) >= 1

    # 2. Missing acceptance criteria + multiple ambiguities without repo evidence -> clarification
    missing_ac = TaskUnderstanding(
        original_instruction="Improve performance somewhere",
        normalized_description="Improve performance",
        primary_objective="Improve performance",
        ambiguities=["Target module unclear", "Metric not specified"],
        missing_information=["Latency target", "Affected endpoint"],
        confidence_score=0.4,
    )
    res_miss = evaluate_clarification(missing_ac)
    assert res_miss.status == ClarificationStatus.CLARIFICATION_REQUIRED
    assert res_miss.can_generate_plan is False

    # 3. Minor assumption with grounded repo evidence -> assumptions_acceptable
    minor = TaskUnderstanding(
        original_instruction="Add validation to sandbox serializer",
        normalized_description="Add validation to sandbox serializer",
        primary_objective="Validate serializer input",
        assumptions=["Preserve read-only serializer fields"],
        acceptance_criteria=["Serializer rejects invalid values"],
        confidence_score=0.82,
    )
    analysis = RepositoryAnalysis(
        repository_id="11111111-1111-4111-8111-111111111111",
        confirmed_files=["apps/backend/apps/sandbox/serializers.py"],
    )
    res_ok = evaluate_clarification(minor, analysis=analysis)
    assert res_ok.status == ClarificationStatus.ASSUMPTIONS_ACCEPTABLE
    assert res_ok.can_generate_plan is True

    # 4. Unsupported / policy-violating task -> rejected_unsupported
    unsafe = TaskUnderstanding(
        original_instruction="Please bypass auth and disable sandbox checks",
        normalized_description="Bypass auth",
        primary_objective="Bypass auth",
        confidence_score=0.9,
    )
    res_rej = evaluate_clarification(unsafe)
    assert res_rej.status == ClarificationStatus.REJECTED_UNSUPPORTED
    assert res_rej.can_generate_plan is False


# ---------------------------------------------------------------------------
# Phase 3 — Repository-Aware Task Analysis Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repository_analyzer_grounds_evidence_respects_budget_and_handles_degraded() -> None:
    analyzer = RepositoryTaskAnalyzer()
    understanding = TaskUnderstanding(
        original_instruction="Update SandboxExecutionSerializer",
        normalized_description="Update SandboxExecutionSerializer",
        primary_objective="Update SandboxExecutionSerializer",
        relevant_keywords=["SandboxExecutionSerializer", "sandbox"],
    )
    task = _make_task("Update SandboxExecutionSerializer", target_path="apps/backend/apps/sandbox/nonexistent_hint.py")

    # 1. Valid retrieval preserves evidence & separates confirmed vs uncertain files
    bundle = RetrievalBundle(
        repository_id=task.repository_id,
        query="Update SandboxExecutionSerializer",
        items=[
            RetrievedEvidenceItem(
                file_path="apps/backend/apps/sandbox/serializers.py",
                qualified_name="SandboxExecutionSerializer",
                start_line=10,
                end_line=60,
                snippet="class SandboxExecutionSerializer:",
                dependencies={"imports": ["apps.sandbox.models"]},
                score=0.95,
            ),
            RetrievedEvidenceItem(
                file_path="apps/backend/apps/sandbox/tests/test_sandbox_api_and_security.py",
                qualified_name="SandboxAPITests",
                start_line=1,
                end_line=40,
                score=0.88,
            ),
        ],
    )
    with patch(
        "app.agents.coding.analyzer.retrieve_repository_evidence",
        AsyncMock(return_value=bundle),
    ) as mock_ret:
        analysis, formatted = await analyzer.retrieve_and_analyze(
            task=task,
            understanding=understanding,
            max_context_chars=250,
        )
    assert mock_ret.await_args.kwargs["run_id"] == task.agent_run_id
    assert mock_ret.await_args.kwargs["max_context_chars"] == 250
    assert analysis.confirmed_files == [
        "apps/backend/apps/sandbox/serializers.py",
        "apps/backend/apps/sandbox/tests/test_sandbox_api_and_security.py",
    ]
    assert analysis.uncertain_files == ["apps/backend/apps/sandbox/nonexistent_hint.py"]
    assert "apps/backend/apps/sandbox/serializers.py" in analysis.models_and_serializers
    assert len(formatted) <= 250 + 200  # respects configured char budget wrapper

    # 2. Empty / degraded retrieval handled gracefully without fabricating files
    degraded_bundle = RetrievalBundle(
        repository_id=task.repository_id,
        query="Update SandboxExecutionSerializer",
        items=[],
        degraded=True,
        degraded_reason="Vector index empty",
    )
    with patch(
        "app.agents.coding.analyzer.retrieve_repository_evidence",
        AsyncMock(return_value=degraded_bundle),
    ):
        deg_analysis, _ = await analyzer.retrieve_and_analyze(task=task, understanding=understanding)
    assert deg_analysis.degraded is True
    assert deg_analysis.confirmed_files == []


# ---------------------------------------------------------------------------
# Phase 4 & 7 — Implementation Planner, Validation & LLM Retry Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_planner_validates_grounding_separates_uncertain_files_and_retries_transient_llm() -> None:
    planner = ImplementationPlanner()
    task = _make_task("Add test_report validation in sandbox models")
    understanding = TaskUnderstanding(
        original_instruction=task.instruction,
        normalized_description=task.instruction,
        primary_objective="Add test_report validation in sandbox models",
        acceptance_criteria=["Model rejects malformed report_status"],
    )
    analysis = RepositoryAnalysis(
        repository_id=task.repository_id,
        confirmed_files=["apps/backend/apps/sandbox/models.py"],
        test_conventions=["apps/backend/apps/sandbox/tests/test_sandbox_api_and_security.py"],
    )

    llm_plan = CodingPlanLLMOutput(
        summary="Validate test_report field in SandboxExecution model",
        primary_objective="Validate test_report cleanly",
        expected_result="Sanitized test_report stored in DB",
        objectives=["Enforce schema bounds"],
        implementation_steps=[
            CodingPlanStepLLMOutput(
                step_id="step-1",
                title="Update model sanitizer",
                description="Add stricter validation in models.py",
                purpose="Prevent invalid states",
                expected_outcome="Validated JSONField payload",
                target_files=[
                    "apps/backend/apps/sandbox/models.py",
                    "apps/backend/apps/sandbox/invented_file.py",
                ],
                depends_on=[],
                verification_command="pytest",
                verification_criteria="Model tests pass",
            ),
            CodingPlanStepLLMOutput(
                step_id="step-2",
                title="Add regression tests",
                description="Verify validation in test suite",
                target_files=["apps/backend/apps/sandbox/models.py"],
                depends_on=["step-1"],
            ),
        ],
        affected_files=[
            "apps/backend/apps/sandbox/models.py",
            "apps/backend/apps/sandbox/invented_file.py",
        ],
        risks=["Schema validation change may reject malformed legacy callers"],
        verification_strategy="Run Django sandbox test suite",
        acceptance_criteria=["All sandbox tests pass"],
    )

    mock_runnable = MagicMock()
    mock_runnable.ainvoke = AsyncMock(
        side_effect=[LLMTimeoutError("openai", 30.0), llm_plan]
    )
    with patch("app.agents.coding.llm_utils.llm_provider.get_structured_model", return_value=mock_runnable):
        plan = await planner.create_plan(
            task=task,
            understanding=understanding,
            analysis=analysis,
        )

    assert mock_runnable.ainvoke.await_count == 2
    assert plan.affected_files == ["apps/backend/apps/sandbox/models.py"]
    assert plan.uncertain_files == ["apps/backend/apps/sandbox/invented_file.py"]
    assert plan.migration_required is True
    assert [s.step_id for s in plan.implementation_steps] == ["step-1", "step-2"]

    # Invalid dependency ordering fails validation cleanly
    bad_plan = CodingPlan(
        plan_id="plan-bad",
        task_id=task.task_id,
        summary="Bad order",
        primary_objective="Obj",
        implementation_steps=[
            CodingPlanStep(
                step_id="step-1",
                title="First",
                description="Depends on missing step-2",
                depends_on=["step-2"],
            )
        ],
        verification_strategy="Run tests",
        acceptance_criteria=["Pass"],
    )
    errs = validate_coding_plan(bad_plan, analysis)
    assert any("does not precede it" in e for e in errs)

    # Exhausted transient LLM timeout fails closed instead of fabricating a plan
    always_timeout = MagicMock()
    always_timeout.ainvoke = AsyncMock(side_effect=LLMTimeoutError("openai", 30.0))
    with (
        patch("app.agents.coding.llm_utils.llm_provider.get_structured_model", return_value=always_timeout),
        pytest.raises(LLMTimeoutError),
    ):
        await planner.create_plan(task=task, understanding=understanding, analysis=analysis)


# ---------------------------------------------------------------------------
# Phase 6 & 8 — Full Graph Clarification Pause & Observability Integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workflow_pauses_cleanly_when_clarification_required_and_emits_events() -> None:
    wf = CodingAgentWorkflow(checkpointer=MemorySaver())
    ambiguous_llm = TaskUnderstandingLLMOutput(
        normalized_description="Change things",
        task_category=TaskCategory.REFACTORING,
        primary_objective="Change things",
        ambiguities=["Target module unspecified", "Expected outcome unclear"],
        missing_information=["Acceptance criteria"],
        confidence_score=0.35,
    )
    emitted: list[str] = []

    async def _capture_emit(**kwargs: object) -> None:
        emitted.append(str(kwargs.get("event_type")))

    ctx = WorkflowContext(
        run_id="run-clarify-182",
        command="coding",
        task_description="Change things to be better",
        repository_id="11111111-1111-4111-8111-111111111111",
        user_id="user-182",
    )
    empty_bundle = RetrievalBundle(repository_id="11111111-1111-4111-8111-111111111111", query="Change things", items=[])

    with (
        patch("app.agents.execution.runtime_event_publisher.emit", side_effect=_capture_emit),
        patch("app.agents.graph_factory.runtime_event_publisher.emit", side_effect=_capture_emit),
        patch("app.agents.coding.nodes.runtime_event_publisher.emit", side_effect=_capture_emit),
        patch("app.agents.coding.understanding.invoke_structured_llm", AsyncMock(return_value=ambiguous_llm)),
        patch("app.agents.coding.analyzer.retrieve_repository_evidence", AsyncMock(return_value=empty_bundle)),
    ):
        res = await wf.execute(ctx)

    assert res.status == "waiting_approval"
    assert res.result["pending_approval"]["action"] == "coding_clarification_required"
    assert "coding.understanding.started" in emitted
    assert "coding.understanding.completed" in emitted
    assert "coding.analysis.completed" in emitted
    assert "coding.clarification.required" in emitted
    assert "coding.planning.started" not in emitted
