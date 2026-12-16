"""Step 18.1 — Coding Agent Architecture, Contracts, Lifecycle & Graph Foundation Tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from app.agents.coding import (
    ApprovalStatus,
    ChangeValidationStatus,
    CodeChange,
    CodeChangeOperation,
    CodingAgentResult,
    CodingAgentState,
    CodingAgentWorkflow,
    CodingPlan,
    CodingPlanStep,
    CodingTask,
    CodingTaskStatus,
    ControlledCodeEditBoundary,
    InvalidTaskTransitionError,
    IterationLimitExceededError,
    TaskOwnershipError,
    advance_coding_state_status,
    transition_task_status,
    validate_task_ownership,
)
from app.agents.coding.nodes import CodingApprovalGateNode, UnderstandTaskNode
from app.agents.state import make_initial_state, validate_state_safety
from app.main import _register_workflows
from app.workflows.context import WorkflowContext
from app.workflows.registry import workflow_registry
from langgraph.checkpoint.memory import MemorySaver
from pydantic import ValidationError


def _sample_task(
    *,
    user_id: str = "user-auth-1",
    repository_id: str = "11111111-1111-4111-8111-111111111111",
    instruction: str = "Fix null check in auth token parser",
    target_path: str = "apps/backend/apps/accounts",
) -> CodingTask:
    return CodingTask(
        task_id="task-001",
        agent_run_id="run-001",
        repository_id=repository_id,
        user_id=user_id,
        instruction=instruction,
        target_path=target_path,
    )


def test_core_contracts_validate_and_reject_invalid_inputs() -> None:
    task = _sample_task()
    assert task.task_status == CodingTaskStatus.SUBMITTED
    assert task.repository_id == "11111111-1111-4111-8111-111111111111"

    plan = CodingPlan(
        plan_id="plan-1",
        task_id=task.task_id,
        summary="Add null guard in token parser",
        objectives=["Prevent AttributeError on empty header"],
        implementation_steps=[
            CodingPlanStep(
                step_id="step-1",
                title="Guard empty header",
                description="Return None when Authorization header is blank",
                target_files=["apps/backend/apps/accounts/authentication.py"],
                verification_command="pytest",
            )
        ],
        affected_files=["apps/backend/apps/accounts/authentication.py"],
    )
    change = CodeChange(
        file_path="apps/backend/apps/accounts/authentication.py",
        operation=CodeChangeOperation.MODIFY,
        change_summary="Handle blank header safely",
    )
    boundary = ControlledCodeEditBoundary()
    validated_change = boundary.validate_change(change)
    assert validated_change.validation_status == ChangeValidationStatus.VALIDATED

    result = CodingAgentResult(
        task_id=task.task_id,
        agent_run_id=task.agent_run_id,
        repository_id=task.repository_id,
        task_status=CodingTaskStatus.IMPLEMENTING,
        implementation_summary="Plan approved",
        plan=plan,
        changed_files=[validated_change],
        approval_status=ApprovalStatus.APPROVED,
    )
    assert result.changed_files[0].operation == CodeChangeOperation.MODIFY

    # Invalid repository UUID
    with pytest.raises(ValidationError):
        _sample_task(repository_id="not-a-uuid")

    # Empty / NUL instruction
    with pytest.raises(ValidationError):
        _sample_task(instruction="   ")
    with pytest.raises(ValidationError):
        _sample_task(instruction="fix\x00now")

    # Traversal / absolute / sensitive paths rejected
    for bad_path in ["/etc/passwd", "../secret.py", "a/../b.py", ".env", "secrets/key.pem", ".git/config"]:
        with pytest.raises(ValidationError):
            _sample_task(target_path=bad_path)
        with pytest.raises(ValidationError):
            CodeChange(
                file_path=bad_path,
                operation=CodeChangeOperation.MODIFY,
                change_summary="bad",
            )


def test_task_lifecycle_transitions_and_iteration_limits() -> None:
    task = _sample_task()
    for next_status in (
        CodingTaskStatus.UNDERSTANDING,
        CodingTaskStatus.PLANNING,
        CodingTaskStatus.AWAITING_APPROVAL,
        CodingTaskStatus.IMPLEMENTING,
        CodingTaskStatus.TESTING,
        CodingTaskStatus.REVIEWING,
        CodingTaskStatus.COMPLETED,
    ):
        task = transition_task_status(task, next_status)
        assert task.task_status == next_status

    # Terminal state rejects further transitions
    with pytest.raises(InvalidTaskTransitionError):
        transition_task_status(task, CodingTaskStatus.IMPLEMENTING)

    # Illegal skip submitted -> completed rejected
    fresh = _sample_task()
    with pytest.raises(InvalidTaskTransitionError):
        transition_task_status(fresh, CodingTaskStatus.COMPLETED)

    # Bounded retry loop enforcing max_iterations
    state = CodingAgentState(task=fresh, max_iterations=2)
    state = advance_coding_state_status(state, CodingTaskStatus.UNDERSTANDING)
    state = advance_coding_state_status(state, CodingTaskStatus.PLANNING)
    state = advance_coding_state_status(state, CodingTaskStatus.IMPLEMENTING)
    state = advance_coding_state_status(state, CodingTaskStatus.TESTING)
    state = advance_coding_state_status(state, CodingTaskStatus.IMPLEMENTING, increment_iteration=True)
    state = advance_coding_state_status(state, CodingTaskStatus.TESTING)
    state = advance_coding_state_status(state, CodingTaskStatus.IMPLEMENTING, increment_iteration=True)
    state = advance_coding_state_status(state, CodingTaskStatus.TESTING)
    with pytest.raises(IterationLimitExceededError):
        advance_coding_state_status(state, CodingTaskStatus.IMPLEMENTING, increment_iteration=True)


@pytest.mark.asyncio
async def test_user_and_repository_ownership_boundaries() -> None:
    task = _sample_task(user_id="owner-1", repository_id="11111111-1111-4111-8111-111111111111")
    validate_task_ownership(
        task=task,
        actor_user_id="owner-1",
        expected_repository_id="11111111-1111-4111-8111-111111111111",
    )

    with pytest.raises(TaskOwnershipError):
        validate_task_ownership(task=task, actor_user_id=None)

    with pytest.raises(TaskOwnershipError):
        validate_task_ownership(task=task, actor_user_id="attacker-2")

    with pytest.raises(TaskOwnershipError):
        validate_task_ownership(
            task=task,
            actor_user_id="owner-1",
            expected_repository_id="22222222-2222-4222-8222-222222222222",
        )

    # UnderstandTaskNode fails closed without user_id or repository_id
    no_user = make_initial_state(
        run_id="run-1",
        command="coding",
        task_description="Update README",
        repository_id="11111111-1111-4111-8111-111111111111",
        user_id=None,
    )
    out = await UnderstandTaskNode()(no_user)
    assert out["error"]["code"] == "CODING_USER_REQUIRED"


@pytest.mark.asyncio
async def test_coding_workflow_checkpoint_approval_pause_and_resume() -> None:
    checkpointer = MemorySaver()
    wf = CodingAgentWorkflow(checkpointer=checkpointer)

    from app.agents.coding.contracts import CodeChangeOperation
    from app.agents.coding.generation import (
        CodeGenerationLLMOutput,
        GeneratedChangeLLMItem,
    )
    from app.agents.coding.planner import CodingPlanLLMOutput, CodingPlanStepLLMOutput
    from app.agents.coding.understanding import TaskUnderstandingLLMOutput
    from app.agents.repo_intelligence.retriever import (
        RetrievalBundle,
        RetrievedEvidenceItem,
    )

    fake_understanding = TaskUnderstandingLLMOutput(
        normalized_description="Add defensive null check in FirebaseAuthentication",
        primary_objective="Prevent null dereference in FirebaseAuthentication",
        acceptance_criteria=["Handles missing/null token safely"],
        confidence_score=0.9,
    )
    fake_plan = CodingPlanLLMOutput(
        summary="Add null guard in FirebaseAuthentication",
        primary_objective="Prevent null dereference in FirebaseAuthentication",
        implementation_steps=[
            CodingPlanStepLLMOutput(
                step_id="step-1",
                title="Add null guard",
                description="Guard token payload before decoding",
                target_files=["apps/backend/apps/accounts/authentication.py"],
                verification_command="pytest",
            )
        ],
        affected_files=["apps/backend/apps/accounts/authentication.py"],
        verification_strategy="Run accounts auth tests in sandbox",
        acceptance_criteria=["Auth tests pass"],
    )
    fake_gen = CodeGenerationLLMOutput(
        generation_summary="Added null guard in FirebaseAuthentication",
        changes=[
            GeneratedChangeLLMItem(
                file_path="apps/backend/apps/accounts/new_guard.py",
                operation=CodeChangeOperation.CREATE,
                change_summary="Add null token guard helper",
                generated_content="def guard_token(tok):\n    return tok or None\n",
                related_plan_steps=["step-1"],
            )
        ],
    )
    fake_bundle = RetrievalBundle(
        repository_id="11111111-1111-4111-8111-111111111111",
        query="Add defensive null check in FirebaseAuthentication",
        items=[
            RetrievedEvidenceItem(
                file_path="apps/backend/apps/accounts/authentication.py",
                qualified_name="FirebaseAuthentication",
                start_line=10,
                end_line=45,
                retrieval_source="hybrid",
                score=0.92,
            )
        ],
    )

    ctx = WorkflowContext(
        run_id="run-coding-e2e-1",
        command="coding",
        task_description="Add defensive null check in FirebaseAuthentication",
        target_path="apps/backend/apps/accounts",
        repository_id="11111111-1111-4111-8111-111111111111",
        user_id="user-auth-1",
        config={"_nex_user_id": "ignored", "user_id": "spoofed-attacker"},
        correlation_id="corr-coding-1",
    )

    initial = wf._make_initial_state(ctx)
    assert initial["user_id"] == "user-auth-1"
    assert "user_id" not in initial["metadata"]["config"]

    with (
        patch("app.agents.execution.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.graph_factory.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.nodes.runtime_event_publisher.emit", AsyncMock()),
        patch(
            "app.agents.coding.understanding.invoke_structured_llm",
            AsyncMock(return_value=fake_understanding),
        ),
        patch(
            "app.agents.coding.planner.invoke_structured_llm",
            AsyncMock(return_value=fake_plan),
        ),
        patch(
            "app.agents.coding.generation.invoke_structured_llm",
            AsyncMock(return_value=fake_gen),
        ),
        patch(
            "app.agents.coding.analyzer.retrieve_repository_evidence",
            AsyncMock(return_value=fake_bundle),
        ),
    ):
        paused = await wf.execute(ctx)
        assert paused.status == "waiting_approval"
        assert paused.result is not None
        pending = paused.result["pending_approval"]
        assert pending["action"] == "coding_plan_approval"
        assert pending["resume_as_node"] == "validate_context_package"

        # Verify checkpoint persisted cleanly and passes safety scanner
        snap = await wf.graph.aget_state({"configurable": {"thread_id": ctx.run_id}})
        validate_state_safety(snap.values)
        saved_coding = snap.values["metadata"]["coding_agent"]
        assert saved_coding["task"]["task_status"] == "awaiting_approval"
        assert "apps/backend/apps/accounts/authentication.py" in saved_coding["current_plan"]["affected_files"]

        # Simulate ExecutionCoordinator approval decision resume
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {"approved": True, "actor_id": "user-auth-1", "reason": "Approved"},
                "pending_approval": None,
            },
            as_node="validate_context_package",
        )
        resumed_ctx = WorkflowContext(
            run_id=ctx.run_id,
            command="coding",
            user_id="user-auth-1",
            repository_id="11111111-1111-4111-8111-111111111111",
            correlation_id="corr-coding-1",
            resume=True,
        )
        paused_patch = await wf.execute(resumed_ctx)
        assert paused_patch.status == "waiting_approval"
        assert paused_patch.result is not None
        assert paused_patch.result["pending_approval"]["action"] == "coding_patch_approval"
        assert paused_patch.result["pending_approval"]["resume_as_node"] == "prepare_review_result"

        snap_review = await wf.graph.aget_state({"configurable": {"thread_id": ctx.run_id}})
        validate_state_safety(snap_review.values)
        assert snap_review.values["result"]["task_status"] == "reviewing"
        assert snap_review.values["result"]["approval_status"] == "approved"
        assert snap_review.values["result"]["functional_verification_pending"] is True
        assert snap_review.values["result"]["patches_applied"] is False


@pytest.mark.asyncio
async def test_approval_gate_rejection_transitions_to_rejected() -> None:
    gate = CodingApprovalGateNode()
    task = transition_task_status(_sample_task(), CodingTaskStatus.UNDERSTANDING)
    task = transition_task_status(task, CodingTaskStatus.PLANNING)
    task = transition_task_status(task, CodingTaskStatus.AWAITING_APPROVAL)
    plan = CodingPlan(plan_id="plan-rej-1", task_id=task.task_id, summary="Edit auth")
    coding_state = CodingAgentState(
        task=task,
        current_plan=plan,
        current_stage=CodingTaskStatus.AWAITING_APPROVAL,
        approval_status=ApprovalStatus.PENDING,
    )
    state = make_initial_state(
        run_id="run-rej-1",
        command="coding",
        repository_id=task.repository_id,
        user_id=task.user_id,
        metadata={"coding_agent": coding_state.model_dump(mode="json")},
    )
    state["approval_decision"] = {"approved": False, "actor_id": task.user_id, "reason": "Too risky"}

    out = await gate(state)
    assert out["is_cancelled"] is True
    assert out["error"]["code"] == "APPROVAL_REJECTED"
    assert out["result"]["task_status"] == "rejected"
    assert out["result"]["approval_status"] == "rejected"


@pytest.mark.asyncio
async def test_workflow_registry_startup_preserves_existing_workflows() -> None:
    from app.agents.checkpointer import checkpointer_manager

    await checkpointer_manager.setup(dsn=None, checkpoint_enabled=False)
    workflow_registry.clear()
    _register_workflows()
    assert workflow_registry.has("inspect")
    assert workflow_registry.has("test")
    assert workflow_registry.has("coding")
    assert workflow_registry.has("review")
    assert workflow_registry.has("fix")
    assert workflow_registry.has("security")
    assert isinstance(workflow_registry.get("coding"), CodingAgentWorkflow)
