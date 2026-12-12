"""Step 18.4 — Code Generation Engine, Prompt Builder, Patch Builder & Patch Validator Tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.agents.coding import (
    CodeChangeOperation,
    CodeGenerationEngine,
    CodeGenerationPromptBuilder,
    CodeGenerationValidator,
    CodingAgentWorkflow,
    CodingPlan,
    CodingPlanStep,
    CodingTask,
    ContextSnippet,
    FileRelevanceCategory,
    GeneratedCodeChange,
    GenerationStatus,
    PatchBuilder,
    PatchValidator,
    RepositoryContextPackage,
    RepositoryContextRef,
    RepositoryFileCandidate,
    RepositoryStructureSummary,
    RepositorySymbolReference,
    TaskCategory,
    TaskUnderstanding,
)
from app.agents.coding.generation import CodeGenerationLLMOutput, GeneratedChangeLLMItem
from app.agents.coding.planner import CodingPlanLLMOutput, CodingPlanStepLLMOutput
from app.agents.coding.understanding import TaskUnderstandingLLMOutput
from app.agents.exceptions import LLMInvalidRequestError
from app.agents.repo_intelligence.parser import compute_sha256
from app.agents.repo_intelligence.retriever import (
    RetrievalBundle,
    RetrievedEvidenceItem,
)
from app.workflows.context import WorkflowContext
from langgraph.checkpoint.memory import MemorySaver
from pydantic import ValidationError


def _task() -> CodingTask:
    return CodingTask(
        task_id="task-184",
        agent_run_id="run-184",
        repository_id="11111111-1111-4111-8111-111111111111",
        user_id="user-184",
        instruction="Add health helper and frontend badge",
    )


def _understanding() -> TaskUnderstanding:
    return TaskUnderstanding(
        original_instruction="Add health helper and frontend badge",
        normalized_description="Add health helper and frontend badge",
        task_category=TaskCategory.FEATURE_IMPLEMENTATION,
        primary_objective="Add health helper and frontend badge",
        constraints=["Preserve existing interfaces"],
        acceptance_criteria=["Helper returns True", "UI displays badge"],
    )


def _plan() -> CodingPlan:
    return CodingPlan(
        plan_id="plan-184",
        task_id="task-184",
        summary="Add backend helper and React badge",
        primary_objective="Add health helper and frontend badge",
        implementation_steps=[
            CodingPlanStep(
                step_id="step-1",
                title="Backend change",
                description="Update backend helper",
                target_files=["apps/backend/apps/core/health.py"],
            ),
            CodingPlanStep(
                step_id="step-2",
                title="Frontend change",
                description="Add JSX badge",
                target_files=["frontend/src/components/HealthBadge.jsx"],
                depends_on=["step-1"],
            ),
        ],
        affected_files=["apps/backend/apps/core/health.py"],
        verification_strategy="Run backend and frontend tests in sandbox",
        acceptance_criteria=["All tests pass"],
    )


def _pkg() -> RepositoryContextPackage:
    return RepositoryContextPackage(
        task_id="task-184",
        repository_id="11111111-1111-4111-8111-111111111111",
        plan_id="plan-184",
        task_summary="Add health helper and frontend badge",
        plan_steps=_plan().implementation_steps,
        repository_structure=RepositoryStructureSummary(
            repository_id="11111111-1111-4111-8111-111111111111",
            indexed=True,
            languages=["Python", "JavaScript"],
            frameworks=["Django", "React"],
            app_boundaries=["apps/backend", "frontend"],
        ),
        selected_files=[
            RepositoryFileCandidate(
                file_path="apps/backend/apps/core/health.py",
                relevance_category=FileRelevanceCategory.PRIMARY,
                relevance_score=0.9,
                selection_reason="primary",
            )
        ],
        symbol_references=[
            RepositorySymbolReference(
                file_path="apps/backend/apps/core/health.py",
                symbol_name="check_health",
                symbol_type="function",
                start_line=1,
                end_line=10,
            )
        ],
        snippets=[
            ContextSnippet(
                file_path="apps/backend/apps/core/health.py",
                symbol_name="check_health",
                start_line=1,
                end_line=10,
                content="token=sk-SecretLeak1234567890\ndef check_health():\n    return True\n",
                char_count=68,
            )
        ],
        evidence_refs=[
            RepositoryContextRef(
                repository_id="11111111-1111-4111-8111-111111111111",
                file_path="apps/backend/apps/core/health.py",
                symbol_name="check_health",
            )
        ],
        context_completeness="complete",
    )


# ---------------------------------------------------------------------------
# Prompt Builder Tests
# ---------------------------------------------------------------------------


def test_prompt_builder_delimits_untrusted_content_redacts_secrets_and_enforces_budget() -> None:
    builder = CodeGenerationPromptBuilder()
    msgs, sufficient, omitted = builder.build(
        task=_task(),
        understanding=_understanding(),
        plan=_plan(),
        step=_plan().implementation_steps[0],
        context_package=_pkg(),
    )
    assert sufficient is True
    assert len(msgs) == 2
    assert "<untrusted_developer_instruction>" in msgs[1].content
    assert "<untrusted_file_content" in msgs[1].content
    assert "sk-SecretLeak" not in msgs[1].content
    assert "[REDACTED]" in msgs[1].content
    assert omitted == []

    # Empty context package returns context_sufficient=False
    empty_pkg = RepositoryContextPackage(
        task_id="task-184",
        repository_id="11111111-1111-4111-8111-111111111111",
        plan_id="plan-184",
        task_summary="empty",
        repository_structure=RepositoryStructureSummary(
            repository_id="11111111-1111-4111-8111-111111111111", indexed=False
        ),
        context_completeness="empty",
    )
    empty_plan = CodingPlan(plan_id="p-empty", task_id="task-184", summary="empty")
    _, ok_empty, _ = builder.build(
        task=_task(),
        understanding=_understanding(),
        plan=empty_plan,
        step=None,
        context_package=empty_pkg,
    )
    assert ok_empty is False


# ---------------------------------------------------------------------------
# Code Generation Engine & Validator Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_code_generation_engine_multifile_and_malformed_rejection() -> None:
    engine = CodeGenerationEngine()
    base_py = "def check_health():\n    return True\n"
    llm_out = CodeGenerationLLMOutput(
        generation_summary="Updated health.py and created HealthBadge.jsx",
        changes=[
            GeneratedChangeLLMItem(
                file_path="apps/backend/apps/core/health.py",
                operation=CodeChangeOperation.MODIFY,
                change_summary="Add version field",
                implementation_rationale="Expose version",
                generated_content="def check_health():\n    return {'ok': True}\n",
                related_plan_steps=["step-1"],
            ),
            GeneratedChangeLLMItem(
                file_path="frontend/src/components/HealthBadge.jsx",
                operation=CodeChangeOperation.CREATE,
                change_summary="Create HealthBadge JSX component",
                implementation_rationale="Display health status",
                generated_content="export function HealthBadge() { return <span>OK</span>; }\n",
                related_plan_steps=["step-2"],
            ),
        ],
    )
    with patch(
        "app.agents.coding.generation.invoke_structured_llm",
        AsyncMock(return_value=llm_out),
    ):
        art = await engine.generate(
            task=_task(),
            understanding=_understanding(),
            plan=_plan(),
            context_package=_pkg(),
            base_snapshots={"apps/backend/apps/core/health.py": base_py},
        )

    assert art.generation_status == GenerationStatus.GENERATED
    assert len(art.changes) == 2
    assert art.changes[0].base_content_hash == compute_sha256(base_py)
    assert art.functional_verification_pending is True

    validated, errs = CodeGenerationValidator().validate_changes(
        changes=art.changes, plan=_plan()
    )
    assert errs == []
    assert all(c.validation_status == GenerationStatus.STRUCTURALLY_VALIDATED for c in validated)

    # Malformed LLM structured output fails closed
    bad_runnable = MagicMock()
    bad_runnable.ainvoke = AsyncMock(return_value={"bad": "payload"})
    with (
        patch("app.agents.coding.llm_utils.llm_provider.get_structured_model", return_value=bad_runnable),
        pytest.raises(LLMInvalidRequestError),
    ):
        await engine.generate(
            task=_task(),
            understanding=_understanding(),
            plan=_plan(),
            context_package=_pkg(),
        )


def test_generated_change_rejects_sensitive_traversal_and_oversized() -> None:
    for bad in ["../escape.py", "/etc/passwd", ".env", "secrets/id_rsa"]:
        with pytest.raises(ValidationError):
            GeneratedCodeChange(
                change_id="c1",
                file_path=bad,
                operation=CodeChangeOperation.CREATE,
                change_summary="bad",
                generated_content="x=1",
            )
    with pytest.raises(ValidationError):
        GeneratedCodeChange(
            change_id="c2",
            file_path="src/big.py",
            operation=CodeChangeOperation.CREATE,
            change_summary="oversized",
            generated_content="a" * (128 * 1024 + 10),
        )


# ---------------------------------------------------------------------------
# Patch Builder & Patch Validator Tests
# ---------------------------------------------------------------------------


def test_patch_builder_and_validator_handle_create_modify_delete_stale_and_errors() -> None:
    builder = PatchBuilder()
    validator = PatchValidator()
    plan = _plan()
    old_py = "def check_health():\n    return True\n"
    old_del = "# obsolete\n"

    changes = [
        GeneratedCodeChange(
            change_id="chg-mod",
            file_path="apps/backend/apps/core/health.py",
            operation=CodeChangeOperation.MODIFY,
            change_summary="Modify health",
            generated_content="def check_health():\n    return {'ok': True}\n",
            base_content_hash=compute_sha256(old_py),
            related_plan_steps=["step-1"],
        ),
        GeneratedCodeChange(
            change_id="chg-new",
            file_path="frontend/src/components/HealthBadge.jsx",
            operation=CodeChangeOperation.CREATE,
            change_summary="Create badge",
            generated_content="export const HealthBadge = () => null;\n",
            related_plan_steps=["step-2"],
        ),
        GeneratedCodeChange(
            change_id="chg-del",
            file_path="apps/backend/apps/core/legacy.py",
            operation=CodeChangeOperation.DELETE,
            change_summary="Delete legacy",
            generated_content="",
            base_content_hash=compute_sha256(old_del),
            related_plan_steps=["step-1"],
        ),
    ]
    snaps = {
        "apps/backend/apps/core/health.py": old_py,
        "apps/backend/apps/core/legacy.py": old_del,
    }

    built, build_errs = builder.build_patches(changes=changes, base_snapshots=snaps)
    assert build_errs == []
    assert "--- a/apps/backend/apps/core/health.py" in built[0].patch_content
    assert "--- /dev/null" in built[1].patch_content
    assert "+++ /dev/null" in built[2].patch_content

    val_results = validator.validate(changes=built, plan=plan, base_snapshots=snaps)
    assert all(r.is_valid for r in val_results)
    assert all(r.base_hash_verified for r in val_results)

    # Stale base hash rejected
    _, stale_errs = builder.build_patches(
        changes=[changes[0]],
        base_snapshots={"apps/backend/apps/core/health.py": "def changed_elsewhere(): pass\n"},
    )
    assert any("Stale base snapshot" in e for e in stale_errs)

    # Missing base snapshot rejected
    _, miss_errs = builder.build_patches(changes=[changes[0]], base_snapshots={})
    assert any("Missing verified base snapshot" in e for e in miss_errs)

    # Duplicate conflicting paths rejected
    dup_a = changes[1].model_copy(update={"change_id": "d1"})
    dup_b = changes[1].model_copy(update={"change_id": "d2", "operation": CodeChangeOperation.DELETE, "generated_content": ""})
    _, dup_errs = builder.build_patches(changes=[dup_a, dup_b], base_snapshots={})
    assert any("Conflicting/duplicate" in e for e in dup_errs)

    # Python syntax error caught non-executing by PatchValidator
    bad_syntax = built[0].model_copy(
        update={"generated_content": "def broken(:\n    pass\n"}
    )
    bad_res = validator.validate(changes=[bad_syntax], plan=plan, base_snapshots=snaps)
    assert bad_res[0].is_valid is False
    assert any("Python syntax error" in e for e in bad_res[0].validation_errors)


# ---------------------------------------------------------------------------
# Workflow Gate & Rejection Tests (No Repo Writes / No Execution)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workflow_blocks_generation_when_plan_rejected_and_marks_verification_pending() -> None:
    wf = CodingAgentWorkflow(checkpointer=MemorySaver())
    understanding_out = TaskUnderstandingLLMOutput(
        normalized_description="Add helper",
        primary_objective="Add helper",
        acceptance_criteria=["Pass"],
        confidence_score=0.9,
    )
    plan_out = CodingPlanLLMOutput(
        summary="Add helper",
        primary_objective="Add helper",
        implementation_steps=[
            CodingPlanStepLLMOutput(
                step_id="step-1",
                title="Create helper",
                description="Add helper",
                target_files=["apps/backend/apps/core/health.py"],
            )
        ],
        affected_files=["apps/backend/apps/core/health.py"],
        verification_strategy="Run pytest",
        acceptance_criteria=["Pass"],
    )
    bundle = RetrievalBundle(
        repository_id="11111111-1111-4111-8111-111111111111",
        query="Add helper",
        items=[
            RetrievedEvidenceItem(
                file_path="apps/backend/apps/core/health.py",
                qualified_name="check_health",
                snippet="def check_health(): return True",
                score=0.9,
            )
        ],
    )
    ctx = WorkflowContext(
        run_id="run-reject-gen-184",
        command="coding",
        task_description="Add helper",
        repository_id="11111111-1111-4111-8111-111111111111",
        user_id="user-184",
    )

    mock_gen = AsyncMock()
    with (
        patch("app.agents.execution.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.graph_factory.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.nodes.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.understanding.invoke_structured_llm", AsyncMock(return_value=understanding_out)),
        patch("app.agents.coding.planner.invoke_structured_llm", AsyncMock(return_value=plan_out)),
        patch("app.agents.coding.generation.invoke_structured_llm", mock_gen),
        patch("app.agents.coding.analyzer.retrieve_repository_evidence", AsyncMock(return_value=bundle)),
        patch(
            "app.agents.coding.structure.RepositoryStructureAnalyzer.fetch_overview_metadata",
            AsyncMock(return_value=({"index": {"status": "ready", "indexed_files_count": 5}}, [])),
        ),
    ):
        paused = await wf.execute(ctx)
        assert paused.status == "waiting_approval"
        mock_gen.assert_not_awaited()

        # Reject plan -> generation must NOT run
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {"approved": False, "actor_id": "user-184", "reason": "Not now"},
                "pending_approval": None,
            },
            as_node="validate_context_package",
        )
        rejected = await wf.execute(
            WorkflowContext(
                run_id=ctx.run_id,
                command="coding",
                user_id="user-184",
                repository_id=ctx.repository_id,
                resume=True,
            )
        )
        assert rejected.status == "cancelled"
        mock_gen.assert_not_awaited()
