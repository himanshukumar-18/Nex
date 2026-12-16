"""Step 18.7 — Developer Review & Controlled Git Delivery Tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.agents.coding import (
    ApprovalScope,
    CodeChangeOperation,
    CodingAgentState,
    CodingAgentWorkflow,
    CodingTask,
    ControlledCodeEditBoundary,
    DeliveryAction,
    DeliveryApprovalRecord,
    DeliveryApprovalValidationError,
    DeliveryApprovalValidator,
    DeliveryMode,
    DeveloperReviewEngine,
    FileOperationStatus,
    GitDeliveryBoundary,
    GitDeliveryBoundaryError,
    RepositoryWorkspaceManager,
    ReviewStatus,
    TaskCategory,
    VerificationStatus,
    WorkspaceOperationAudit,
    validate_delivery_branch_name,
)
from app.agents.coding.failure_analysis import _LLMFailureDiagnosis
from app.agents.coding.generation import CodeGenerationLLMOutput, GeneratedChangeLLMItem
from app.agents.coding.planner import CodingPlanLLMOutput, CodingPlanStepLLMOutput
from app.agents.coding.understanding import TaskUnderstandingLLMOutput
from app.agents.repo_intelligence.parser import compute_sha256
from app.agents.repo_intelligence.retriever import RetrievalBundle, RetrievedEvidenceItem
from app.core.config import Settings
from app.sandbox.contracts import (
    SandboxOutcome,
    StructuredTestReport,
)
from app.workflows.context import WorkflowContext
from langgraph.checkpoint.memory import MemorySaver

REPO_ID = "11111111-1111-4111-8111-111111111111"


def _make_cfg(tmp_path: Path) -> tuple[Settings, Path, Path]:
    ro_root = tmp_path / "workspaces"
    rw_root = tmp_path / "coding-workspaces"
    ro_root.mkdir(parents=True, exist_ok=True)
    rw_root.mkdir(parents=True, exist_ok=True)
    cfg = Settings(
        app_env="test",
        llm_provider="mock",
        nex_workspace_root=str(ro_root),
        nex_coding_workspace_root=str(rw_root),
    )
    return cfg, ro_root, rw_root


def _ok_authorizer(user_id: str = "user-187", repo_id: str = REPO_ID):
    async def _auth(payload: dict) -> dict:
        return {
            "allowed": payload.get("user_id") == user_id
            and str(payload.get("repository_id", "")).lower() == repo_id.lower(),
            "reason": "Authorized.",
        }

    return _auth


def _seed_repo(ro_root: Path, *, revision: str = "base1234deadbeef") -> Path:
    repo_dir = ro_root / REPO_ID
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / ".nex-revision").write_text(revision, encoding="utf-8")
    (repo_dir / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
    (repo_dir / "src" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo_dir / "tests" / "test_calc.py").write_text("from src.calc import add\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    return repo_dir


def _make_task(*, user_id: str = "user-187", run_id: str = "run-187-test") -> CodingTask:
    return CodingTask(
        task_id="task-187-1",
        agent_run_id=run_id,
        repository_id=REPO_ID,
        user_id=user_id,
        instruction="Add sub helper to src/calc.py",
        commit_sha="base1234deadbeef",
    )


def _passed_outcome(run_id: str, user_id: str = "user-187") -> SandboxOutcome:
    return SandboxOutcome(
        execution_id=f"sbx-{uuid.uuid4().hex[:10]}",
        run_id=run_id,
        user_id=user_id,
        repository_id=REPO_ID,
        runtime_profile="python",
        command_profile="pytest",
        argv=["python3", "-m", "pytest"],
        image_ref="nex-sandbox-python:dev",
        workspace_mode="read_only",
        status="succeeded",
        cleanup_status="cleaned",
        exit_code=0,
        stdout_excerpt="2 passed",
        duration_ms=90.0,
        test_report=StructuredTestReport(
            report_status="parsed",
            report_format="junit_xml",
            framework="pytest",
            total_tests=2,
            passed_tests=2,
            failed_tests=0,
            skipped_tests=0,
            error_count=0,
        ),
    )


@pytest.mark.asyncio
async def test_developer_review_engine_builds_diffs_handles_binary_and_scrubs_secrets(tmp_path: Path) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    _seed_repo(ro_root)
    task = _make_task()
    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    desc = await ws_mgr.prepare_workspace(task=task, actor_user_id=task.user_id, expected_base_revision="base1234deadbeef")

    new_calc = "def add(a: int, b: int) -> int:\n    return a + b\n\n# token=ghp_SecretReviewToken1234567890\ndef sub(a: int, b: int) -> int:\n    return a - b\n"
    (desc.workspace_path / "src" / "calc.py").write_text(new_calc, encoding="utf-8")
    (desc.workspace_path / "assets.bin").write_bytes(b"\x00\x01\x02binary")

    cs = CodingAgentState(
        task=task,
        verification_status=VerificationStatus.PASSED,
        operation_audit_records=[
            WorkspaceOperationAudit(
                operation_id="op-1",
                user_id=task.user_id,
                repository_id=REPO_ID,
                agent_run_id=task.agent_run_id,
                task_id=task.task_id,
                file_path="src/calc.py",
                operation=CodeChangeOperation.MODIFY,
                approval_status="approved",
                resulting_hash=compute_sha256(new_calc),
                status=FileOperationStatus.APPLIED,
            ),
            WorkspaceOperationAudit(
                operation_id="op-2",
                user_id=task.user_id,
                repository_id=REPO_ID,
                agent_run_id=task.agent_run_id,
                task_id=task.task_id,
                file_path="assets.bin",
                operation=CodeChangeOperation.CREATE,
                approval_status="approved",
                status=FileOperationStatus.APPLIED,
            ),
        ],
    )

    pkg = await DeveloperReviewEngine(workspace_manager=ws_mgr).build_review_package(
        coding_state=cs,
        actor_user_id=task.user_id,
    )
    assert pkg.revision_number == 1
    assert pkg.modified_count == 1
    assert pkg.added_count == 1
    assert len(pkg.review_digest) == 64
    calc_diff = next(f for f in pkg.changed_files if f.file_path == "src/calc.py")
    assert "ghp_SecretReviewToken" not in calc_diff.unified_diff
    assert "[REDACTED]" in calc_diff.unified_diff
    bin_diff = next(f for f in pkg.changed_files if f.file_path == "assets.bin")
    assert bin_diff.is_binary is True


@pytest.mark.asyncio
async def test_delivery_approval_validator_enforces_scope_digest_and_protected_branches(tmp_path: Path) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    _seed_repo(ro_root)
    task = _make_task()
    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    await ws_mgr.prepare_workspace(task=task, actor_user_id=task.user_id)
    cs = CodingAgentState(task=task, verification_status=VerificationStatus.PASSED)
    pkg = await DeveloperReviewEngine(workspace_manager=ws_mgr).build_review_package(
        coding_state=cs,
        actor_user_id=task.user_id,
    )

    with pytest.raises(DeliveryApprovalValidationError):
        validate_delivery_branch_name("main")
    with pytest.raises(DeliveryApprovalValidationError):
        validate_delivery_branch_name("release/v1")

    valid_rec = DeliveryApprovalRecord(
        approval_id="deliv-1",
        approval_scope=ApprovalScope.DELIVERY,
        user_id=task.user_id,
        actor_id=task.user_id,
        repository_id=REPO_ID,
        agent_run_id=task.agent_run_id,
        task_id=task.task_id,
        review_id=pkg.review_id,
        review_revision=pkg.revision_number,
        review_digest=pkg.review_digest,
        expected_base_sha="base1234deadbeef",
        delivery_mode=DeliveryMode.PUSH_AND_PR,
        approved_actions=[DeliveryAction.CREATE_BRANCH, DeliveryAction.CREATE_COMMIT],
        branch_name="nex/add-sub-run187",
        commit_message="Add sub helper",
        approved=True,
    )
    validator = DeliveryApprovalValidator()
    validator.validate(approval=valid_rec, task=task, actor_user_id=task.user_id, review_package=pkg)

    # Wrong scope (PATCH cannot authorize DELIVERY)
    with pytest.raises(DeliveryApprovalValidationError) as exc_scope:
        validator.validate(
            approval=valid_rec.model_copy(update={"approval_scope": ApprovalScope.PATCH}),
            task=task,
            actor_user_id=task.user_id,
            review_package=pkg,
        )
    assert exc_scope.value.code == "DELIVERY_APPROVAL_WRONG_SCOPE"

    # Changed diff digest rejected
    with pytest.raises(DeliveryApprovalValidationError) as exc_dig:
        validator.validate(
            approval=valid_rec.model_copy(update={"review_digest": "0" * 64}),
            task=task,
            actor_user_id=task.user_id,
            review_package=pkg,
        )
    assert exc_dig.value.code == "DELIVERY_REVIEW_DIGEST_MISMATCH"

    # Expired approval rejected
    with pytest.raises(DeliveryApprovalValidationError) as exc_exp:
        validator.validate(
            approval=valid_rec.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(minutes=5)}),
            task=task,
            actor_user_id=task.user_id,
            review_package=pkg,
        )
    assert exc_exp.value.code == "DELIVERY_APPROVAL_EXPIRED"


@pytest.mark.asyncio
async def test_git_delivery_boundary_detects_post_review_workspace_drift(tmp_path: Path) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    _seed_repo(ro_root)
    task = _make_task()
    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    desc = await ws_mgr.prepare_workspace(task=task, actor_user_id=task.user_id)
    (desc.workspace_path / "src" / "calc.py").write_text("def sub(a, b): return a - b\n", encoding="utf-8")

    cs = CodingAgentState(
        task=task,
        verification_status=VerificationStatus.PASSED,
        operation_audit_records=[
            WorkspaceOperationAudit(
                operation_id="op-1",
                user_id=task.user_id,
                repository_id=REPO_ID,
                agent_run_id=task.agent_run_id,
                task_id=task.task_id,
                file_path="src/calc.py",
                operation=CodeChangeOperation.MODIFY,
                approval_status="approved",
                resulting_hash=compute_sha256("def sub(a, b): return a - b\n"),
                status=FileOperationStatus.APPLIED,
            )
        ],
    )
    pkg = await DeveloperReviewEngine(workspace_manager=ws_mgr).build_review_package(
        coding_state=cs,
        actor_user_id=task.user_id,
    )
    # Tamper with file after review package was generated
    (desc.workspace_path / "src" / "calc.py").write_text("tampered\n", encoding="utf-8")

    approval = DeliveryApprovalRecord(
        approval_id="deliv-drift",
        approval_scope=ApprovalScope.DELIVERY,
        user_id=task.user_id,
        actor_id=task.user_id,
        repository_id=REPO_ID,
        agent_run_id=task.agent_run_id,
        task_id=task.task_id,
        review_id=pkg.review_id,
        review_revision=pkg.revision_number,
        review_digest=pkg.review_digest,
        delivery_mode=DeliveryMode.COMMIT_ONLY,
        approved_actions=[DeliveryAction.STAGE_CHANGES],
        branch_name="nex/add-sub-run187",
        commit_message="Add sub",
        approved=True,
    )
    boundary = GitDeliveryBoundary(cfg=cfg, workspace_manager=ws_mgr, executor=AsyncMock())
    with pytest.raises(GitDeliveryBoundaryError) as exc:
        await boundary.execute_action(
            task=task,
            actor_user_id=task.user_id,
            approval=approval,
            review_package=pkg,
            action=DeliveryAction.STAGE_CHANGES,
        )
    assert exc.value.code == "STAGED_HASH_MISMATCH"


@pytest.mark.asyncio
async def test_coding_workflow_review_feedback_revision_and_controlled_git_delivery(tmp_path: Path) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    src_dir = _seed_repo(ro_root)
    old_calc = (src_dir / "src" / "calc.py").read_text(encoding="utf-8")
    v1_calc = old_calc + "\ndef sub(a: int, b: int) -> int:\n    return a - b\n"
    v2_calc = old_calc + "\ndef sub(a: int, b: int) -> int:\n    \"\"\"Subtract b from a.\"\"\"\n    return a - b\n"

    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    boundary = ControlledCodeEditBoundary(workspace_manager=ws_mgr, cfg=cfg)
    mock_sbx = AsyncMock()
    mock_sbx.run = AsyncMock(side_effect=[_passed_outcome("run-187-e2e"), _passed_outcome("run-187-e2e")])

    git_calls: list[str] = []

    async def _fake_git_exec(payload: dict) -> dict:
        act = payload["action"]
        git_calls.append(act)
        if act == "create_branch":
            return {"status": "succeeded", "branch_name": payload["branch_name"], "base_sha": "base1234deadbeef", "base_tree_sha": "tree000"}
        if act == "stage_changes":
            return {"status": "succeeded", "tree_sha": "tree111", "staged_files": len(payload["files"])}
        if act == "create_commit":
            return {"status": "succeeded", "commit_sha": "commit999abc", "parent_sha": "base1234deadbeef"}
        if act == "push_branch":
            return {"status": "succeeded", "branch_name": payload["branch_name"], "commit_sha": "commit999abc", "push_status": "pushed"}
        if act == "create_pull_request":
            return {"status": "succeeded", "pr_number": 42, "pr_url": "https://github.com/octo/repo/pull/42"}
        raise AssertionError(f"Unexpected action {act}")

    git_boundary = GitDeliveryBoundary(cfg=cfg, workspace_manager=ws_mgr, executor=_fake_git_exec)
    wf = CodingAgentWorkflow(
        checkpointer=MemorySaver(),
        workspace_manager=ws_mgr,
        edit_boundary=boundary,
        sandbox_manager=mock_sbx,
        git_delivery_boundary=git_boundary,
    )

    understanding_out = TaskUnderstandingLLMOutput(
        normalized_description="Add sub helper",
        task_category=TaskCategory.FEATURE_IMPLEMENTATION,
        primary_objective="Add sub",
        relevant_keywords=["calc"],
        acceptance_criteria=["sub works"],
        confidence_score=0.95,
    )
    plan_out = CodingPlanLLMOutput(
        summary="Add sub",
        primary_objective="Add sub",
        implementation_steps=[CodingPlanStepLLMOutput(step_id="step-1", title="Add sub", description="Add sub", target_files=["src/calc.py"])],
        affected_files=["src/calc.py"],
        verification_strategy="pytest",
        acceptance_criteria=["passes"],
    )
    gen_v1 = CodeGenerationLLMOutput(
        generation_summary="Initial sub",
        changes=[GeneratedChangeLLMItem(file_path="src/calc.py", operation=CodeChangeOperation.MODIFY, change_summary="Add sub", generated_content=v1_calc, related_plan_steps=["step-1"])],
    )
    gen_v2 = CodeGenerationLLMOutput(
        generation_summary="Added docstring per review feedback",
        changes=[GeneratedChangeLLMItem(file_path="src/calc.py", operation=CodeChangeOperation.MODIFY, change_summary="Add docstring to sub", generated_content=v2_calc, related_plan_steps=["step-1"])],
    )
    bundle = RetrievalBundle(
        repository_id=REPO_ID,
        query="Add sub",
        items=[RetrievedEvidenceItem(file_path="src/calc.py", qualified_name="add", kind="function", start_line=1, end_line=2, snippet=old_calc, score=0.95)],
    )

    ctx = WorkflowContext(
        run_id="run-187-e2e",
        command="coding",
        task_description="Add sub helper",
        repository_id=REPO_ID,
        commit_sha="base1234deadbeef",
        user_id="user-187",
    )
    initial_state = wf._make_initial_state(ctx)
    initial_state["metadata"]["coding_base_snapshots"] = {"src/calc.py": old_calc}

    with (
        patch("app.agents.execution.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.graph_factory.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.nodes.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.understanding.invoke_structured_llm", AsyncMock(return_value=understanding_out)),
        patch("app.agents.coding.planner.invoke_structured_llm", AsyncMock(return_value=plan_out)),
        patch("app.agents.coding.generation.invoke_structured_llm", AsyncMock(side_effect=[gen_v1, gen_v2])),
        patch("app.agents.coding.failure_analysis.invoke_structured_llm", AsyncMock(return_value=_LLMFailureDiagnosis())),
        patch("app.agents.coding.analyzer.retrieve_repository_evidence", AsyncMock(return_value=bundle)),
        patch("app.agents.coding.structure.RepositoryStructureAnalyzer.fetch_overview_metadata", AsyncMock(return_value=({"index": {"status": "ready"}}, []))),
        patch.object(boundary, "persist_operation_audits", AsyncMock(return_value=True)),
    ):
        # 1. Plan approval
        await wf.graph.ainvoke(initial_state, config=wf._make_graph_config(ctx))
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {"approval_decision": {"approved": True, "actor_id": "user-187"}, "pending_approval": None},
            as_node="validate_context_package",
        )
        p2 = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-187", repository_id=REPO_ID, resume=True))
        assert p2.result["pending_approval"]["action"] == "coding_patch_approval"

        # 2. Patch v1 approval -> verify passes -> pauses at Developer Review v1
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {"approval_decision": {"approved": True, "actor_id": "user-187", "approval_id": p2.result["pending_approval"]["approval_id"]}, "pending_approval": None},
            as_node="prepare_review_result",
        )
        rev1_pause = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-187", repository_id=REPO_ID, resume=True))
        assert rev1_pause.result["pending_approval"]["action"] == "coding_developer_review"
        assert rev1_pause.result["pending_approval"]["details"]["revision_number"] == 1

        # 3. Request changes on v1 -> requires FRESH patch approval -> re-verification -> Review v2
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {
                    "approved": True,
                    "actor_id": "user-187",
                    "decision_type": "request_changes",
                    "reason": "Please add a docstring to sub()",
                    "comments": [{"file_path": "src/calc.py", "line_number": 4, "body": "Add docstring"}],
                },
                "pending_approval": None,
            },
            as_node="prepare_developer_review",
        )
        p_rev2_patch = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-187", repository_id=REPO_ID, resume=True))
        assert p_rev2_patch.result["pending_approval"]["action"] == "coding_patch_approval"

        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {"approval_decision": {"approved": True, "actor_id": "user-187", "approval_id": p_rev2_patch.result["pending_approval"]["approval_id"]}, "pending_approval": None},
            as_node="prepare_review_result",
        )
        rev2_pause = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-187", repository_id=REPO_ID, resume=True))
        assert rev2_pause.result["pending_approval"]["action"] == "coding_developer_review"
        assert rev2_pause.result["pending_approval"]["details"]["revision_number"] == 2

        # 4. Approve Review v2 with push_and_pr -> pauses at explicit DELIVERY APPROVAL GATE
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {
                    "approved": True,
                    "actor_id": "user-187",
                    "decision_type": "approve",
                    "delivery_mode": "push_and_pr",
                },
                "pending_approval": None,
            },
            as_node="prepare_developer_review",
        )
        deliv_pause = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-187", repository_id=REPO_ID, resume=True))
        assert deliv_pause.result["pending_approval"]["action"] == "coding_git_delivery_approval"

        # 5. Approve Git Delivery -> creates branch, stages, commits, pushes, opens PR
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {
                    "approved": True,
                    "actor_id": "user-187",
                    "approval_id": deliv_pause.result["pending_approval"]["approval_id"],
                },
                "pending_approval": None,
            },
            as_node="prepare_delivery",
        )
        done = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-187", repository_id=REPO_ID, resume=True))
        assert done.status == "completed"
        res = done.result
        assert res["review_revision"] == 2
        assert res["review_status"] == ReviewStatus.APPROVED.value
        assert len(res["review_history"]) == 2
        assert res["delivery_status"] == "pr_created"
        assert res["git_delivery_result"]["commit_sha"] == "commit999abc"
        assert res["git_delivery_result"]["push_status"] == "pushed"
        assert res["git_delivery_result"]["pr_number"] == 42
        assert git_calls == ["create_branch", "stage_changes", "create_commit", "push_branch", "create_pull_request"]
