"""Step 18.6 — Functional Verification & Autonomous Repair Loop Tests."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.agents.coding import (
    CodeChangeOperation,
    CodingAgentWorkflow,
    CodingPlan,
    CodingPlanStep,
    CodingTask,
    ControlledCodeEditBoundary,
    FailureAnalysisEngine,
    FailureCategory,
    FunctionalVerificationEngine,
    FunctionalVerificationResult,
    RepositoryWorkspaceManager,
    TaskCategory,
    VerificationStatus,
    detect_verification_profiles,
)
from app.agents.coding.failure_analysis import _LLMFailureDiagnosis
from app.agents.coding.generation import CodeGenerationLLMOutput, GeneratedChangeLLMItem
from app.agents.coding.planner import CodingPlanLLMOutput, CodingPlanStepLLMOutput
from app.agents.coding.understanding import TaskUnderstandingLLMOutput
from app.agents.repo_intelligence.retriever import RetrievalBundle, RetrievedEvidenceItem
from app.core.config import Settings
from app.sandbox.contracts import (
    CommandProfile,
    RuntimeProfile,
    SandboxOutcome,
    StructuredTestFailure,
    StructuredTestReport,
    WorkspaceSource,
)
from app.sandbox.exceptions import SandboxControllerUnavailableError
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


def _ok_authorizer(user_id: str = "user-186", repo_id: str = REPO_ID):
    async def _auth(payload: dict) -> dict:
        return {
            "allowed": payload.get("user_id") == user_id
            and str(payload.get("repository_id", "")).lower() == repo_id.lower(),
            "reason": "Authorized.",
        }

    return _auth


def _seed_python_repo(ro_root: Path, *, repo_id: str = REPO_ID, revision: str = "abc1234deadbeef") -> Path:
    repo_dir = ro_root / repo_id
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / ".nex-revision").write_text(revision, encoding="utf-8")
    (repo_dir / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n", encoding="utf-8")
    (repo_dir / "src" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_calc.py").write_text(
        "from src.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    return repo_dir


def _make_task(*, user_id: str = "user-186", run_id: str = "run-186-test") -> CodingTask:
    return CodingTask(
        task_id="task-186-1",
        agent_run_id=run_id,
        repository_id=REPO_ID,
        user_id=user_id,
        instruction="Implement subtract helper in src/calc.py",
        commit_sha="abc1234deadbeef",
    )


def _sandbox_outcome(
    *,
    run_id: str,
    user_id: str = "user-186",
    repo_id: str = REPO_ID,
    status: str = "succeeded",
    exit_code: int = 0,
    timed_out: bool = False,
    total_tests: int | None = 2,
    passed_tests: int | None = 2,
    failed_tests: int | None = 0,
    failures: list[StructuredTestFailure] | None = None,
    report_status: str = "parsed",
    stdout_excerpt: str = "2 passed",
    stderr_excerpt: str = "",
) -> SandboxOutcome:
    report = (
        StructuredTestReport(
            report_status=report_status,
            report_format="junit_xml" if report_status == "parsed" else "none",
            framework="pytest",
            total_tests=total_tests,
            passed_tests=passed_tests,
            failed_tests=failed_tests,
            skipped_tests=0,
            error_count=0,
            duration_seconds=0.12,
            failures=failures or [],
        )
        if report_status != "none"
        else None
    )
    return SandboxOutcome(
        execution_id=f"sbx-{uuid.uuid4().hex[:10]}",
        run_id=run_id,
        user_id=user_id,
        repository_id=repo_id,
        runtime_profile="python",
        command_profile="pytest",
        argv=["python3", "-m", "pytest", "-q", "--tb=short"],
        image_ref="nex-sandbox-python:dev",
        workspace_mode="read_only",
        status=status,
        cleanup_status="cleaned",
        exit_code=exit_code,
        timed_out=timed_out,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        duration_ms=120.0,
        test_report=report,
    )


def test_detect_verification_profiles_python_node_multi_and_unavailable(tmp_path: Path) -> None:
    py_dir = tmp_path / "py"
    (py_dir / "tests").mkdir(parents=True)
    (py_dir / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (py_dir / "tests" / "test_one.py").write_text("def test_x(): assert True\n", encoding="utf-8")
    profs, reason = detect_verification_profiles(py_dir)
    assert profs == [(RuntimeProfile.PYTHON, CommandProfile.PYTEST)]
    assert reason == ""

    full_dir = tmp_path / "fullstack"
    (full_dir / "tests").mkdir(parents=True)
    (full_dir / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    (full_dir / "tests" / "test_api.py").write_text("def test_api(): assert True\n", encoding="utf-8")
    (full_dir / "package.json").write_text(
        json.dumps({"devDependencies": {"vitest": "^2.0.0"}, "scripts": {"test": "vitest run"}}),
        encoding="utf-8",
    )
    (full_dir / "app.test.jsx").write_text("test('ok', () => {})", encoding="utf-8")
    profs_multi, _ = detect_verification_profiles(full_dir)
    assert (RuntimeProfile.PYTHON, CommandProfile.PYTEST) in profs_multi
    assert (RuntimeProfile.NODE, CommandProfile.VITEST) in profs_multi

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    (empty_dir / "README.md").write_text("# docs only", encoding="utf-8")
    profs_none, reason_none = detect_verification_profiles(empty_dir)
    assert profs_none == []
    assert "No supported" in reason_none


@pytest.mark.asyncio
async def test_functional_verification_engine_uses_coding_workspace_and_preserves_files(
    tmp_path: Path,
) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    _seed_python_repo(ro_root)
    task = _make_task()
    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    desc = await ws_mgr.prepare_workspace(
        task=task,
        actor_user_id=task.user_id,
        expected_base_revision="abc1234deadbeef",
    )
    # Modify coding workspace file directly to simulate Step 18.5 approved edit
    (desc.workspace_path / "src" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\ndef sub(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )

    mock_sbx = AsyncMock()
    mock_sbx.run = AsyncMock(
        return_value=_sandbox_outcome(
            run_id=task.agent_run_id,
            status="succeeded",
            exit_code=0,
            total_tests=3,
            passed_tests=3,
            failed_tests=0,
        )
    )

    engine = FunctionalVerificationEngine(workspace_manager=ws_mgr, sandbox_manager=mock_sbx)
    res = await engine.verify_workspace(
        task=task,
        actor_user_id=task.user_id,
        attempt_number=0,
        applied_patch_hashes={"src/calc.py": "sha-1"},
    )

    assert res.verification_status == VerificationStatus.PASSED
    assert res.total_tests == 3
    assert res.passed_tests == 3
    call_kwargs = mock_sbx.run.call_args.kwargs
    assert call_kwargs["workspace_source"] == WorkspaceSource.CODING_WORKSPACE
    assert call_kwargs["coding_run_id"] == task.agent_run_id
    assert "sub(" in (desc.workspace_path / "src" / "calc.py").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_verification_engine_handles_zero_tests_malformed_report_and_sandbox_outage(
    tmp_path: Path,
) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    _seed_python_repo(ro_root)
    task = _make_task(run_id="run-186-edge")
    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    await ws_mgr.prepare_workspace(task=task, actor_user_id=task.user_id)

    # 1. Zero tests collected -> VERIFICATION_UNAVAILABLE (never falsely PASSED!)
    mock_sbx_zero = AsyncMock()
    mock_sbx_zero.run = AsyncMock(
        return_value=_sandbox_outcome(
            run_id=task.agent_run_id,
            status="failed",
            exit_code=5,
            total_tests=0,
            passed_tests=0,
            failed_tests=0,
        )
    )
    engine_zero = FunctionalVerificationEngine(workspace_manager=ws_mgr, sandbox_manager=mock_sbx_zero)
    res_zero = await engine_zero.verify_workspace(task=task, actor_user_id=task.user_id, attempt_number=0)
    assert res_zero.verification_status == VerificationStatus.VERIFICATION_UNAVAILABLE

    # 2. Malformed report on failed run -> FAILED with None counts (no fabricated counts)
    mock_sbx_mal = AsyncMock()
    mock_sbx_mal.run = AsyncMock(
        return_value=_sandbox_outcome(
            run_id=task.agent_run_id,
            status="failed",
            exit_code=1,
            total_tests=None,
            passed_tests=None,
            failed_tests=None,
            report_status="malformed",
            stderr_excerpt="AssertionError: boom token=ghp_1234567890abcdef12345678",
        )
    )
    engine_mal = FunctionalVerificationEngine(workspace_manager=ws_mgr, sandbox_manager=mock_sbx_mal)
    res_mal = await engine_mal.verify_workspace(task=task, actor_user_id=task.user_id, attempt_number=0)
    assert res_mal.verification_status == VerificationStatus.FAILED
    assert res_mal.total_tests is None
    assert "ghp_" not in res_mal.executions[0].stderr_excerpt
    assert "[REDACTED]" in res_mal.executions[0].stderr_excerpt

    # 3. Sandbox unavailable -> VERIFICATION_UNAVAILABLE
    mock_sbx_down = AsyncMock()
    mock_sbx_down.run = AsyncMock(side_effect=SandboxControllerUnavailableError("controller offline"))
    engine_down = FunctionalVerificationEngine(workspace_manager=ws_mgr, sandbox_manager=mock_sbx_down)
    res_down = await engine_down.verify_workspace(task=task, actor_user_id=task.user_id, attempt_number=0)
    assert res_down.verification_status == VerificationStatus.VERIFICATION_UNAVAILABLE


@pytest.mark.asyncio
async def test_failure_analysis_engine_rejects_non_repairable_and_filters_unsafe_paths() -> None:
    task = _make_task()
    analyzer = FailureAnalysisEngine()

    timed_out_ver = FunctionalVerificationResult(
        verification_id="ver-to",
        task_id=task.task_id,
        agent_run_id=task.agent_run_id,
        repository_id=task.repository_id,
        attempt_number=0,
        verification_status=VerificationStatus.TIMED_OUT,
        summary="Timed out",
    )
    rep_to = await analyzer.analyze(task=task, verification=timed_out_ver)
    assert rep_to.category == FailureCategory.TIMEOUT
    assert rep_to.repair_appropriate is False

    failed_ver = FunctionalVerificationResult(
        verification_id="ver-fail",
        task_id=task.task_id,
        agent_run_id=task.agent_run_id,
        repository_id=task.repository_id,
        attempt_number=0,
        verification_status=VerificationStatus.FAILED,
        summary="1 failed",
    )
    llm_diag = _LLMFailureDiagnosis(
        category=FailureCategory.IMPLEMENTATION_BUG,
        repair_appropriate=True,
        confirmed_root_cause="sub() adds instead of subtracts",
        affected_files=["src/calc.py", "../../etc/passwd", ".env"],
        failed_tests=["tests/test_calc.py::test_sub"],
        recommended_repair_strategy="Fix operator in sub()",
        confidence=0.92,
    )
    with patch("app.agents.coding.failure_analysis.invoke_structured_llm", AsyncMock(return_value=llm_diag)):
        rep_bug = await analyzer.analyze(
            task=task,
            verification=failed_ver,
            plan=CodingPlan(
                plan_id="p1",
                task_id=task.task_id,
                summary="Add sub",
                primary_objective="Add sub",
                expected_result="Works",
                implementation_steps=[
                    CodingPlanStep(
                        step_id="step-1",
                        title="Add sub",
                        description="Add sub",
                        purpose="Add sub",
                        expected_outcome="Passes",
                    )
                ],
            ),
            applied_files=["src/calc.py"],
        )
    assert rep_bug.repair_appropriate is True
    assert rep_bug.affected_files == ["src/calc.py"]


@pytest.mark.asyncio
async def test_coding_workflow_autonomous_repair_loop_with_fresh_approval(tmp_path: Path) -> None:
    cfg, ro_root, rw_root = _make_cfg(tmp_path)
    src_dir = _seed_python_repo(ro_root)
    old_calc = (src_dir / "src" / "calc.py").read_text(encoding="utf-8")
    buggy_calc = old_calc + "\ndef sub(a: int, b: int) -> int:\n    return a + b\n"
    fixed_calc = old_calc + "\ndef sub(a: int, b: int) -> int:\n    return a - b\n"

    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    boundary = ControlledCodeEditBoundary(workspace_manager=ws_mgr, cfg=cfg)
    mock_sbx = AsyncMock()
    mock_sbx.run = AsyncMock(
        side_effect=[
            # Initial verification fails on buggy sub()
            _sandbox_outcome(
                run_id="run-186-repair",
                status="failed",
                exit_code=1,
                total_tests=2,
                passed_tests=1,
                failed_tests=1,
                failures=[
                    StructuredTestFailure(
                        test_name="test_sub",
                        test_file="tests/test_calc.py",
                        error_type="AssertionError",
                        message="assert 5 == 1",
                    )
                ],
                stderr_excerpt="AssertionError: assert 5 == 1",
            ),
            # Post-repair verification passes
            _sandbox_outcome(
                run_id="run-186-repair",
                status="succeeded",
                exit_code=0,
                total_tests=2,
                passed_tests=2,
                failed_tests=0,
            ),
        ]
    )

    wf = CodingAgentWorkflow(
        checkpointer=MemorySaver(),
        workspace_manager=ws_mgr,
        edit_boundary=boundary,
        sandbox_manager=mock_sbx,
    )

    understanding_out = TaskUnderstandingLLMOutput(
        normalized_description="Add sub to calc",
        task_category=TaskCategory.FEATURE_IMPLEMENTATION,
        primary_objective="Add sub helper",
        relevant_keywords=["calc", "sub"],
        acceptance_criteria=["sub(3,2)==1"],
        confidence_score=0.95,
    )
    plan_out = CodingPlanLLMOutput(
        summary="Add sub to src/calc.py",
        primary_objective="Add sub",
        implementation_steps=[
            CodingPlanStepLLMOutput(
                step_id="step-1",
                title="Add sub",
                description="Add sub",
                target_files=["src/calc.py"],
            )
        ],
        affected_files=["src/calc.py"],
        verification_strategy="Run pytest",
        acceptance_criteria=["pytest passes"],
    )
    initial_gen = CodeGenerationLLMOutput(
        generation_summary="Added sub helper",
        changes=[
            GeneratedChangeLLMItem(
                file_path="src/calc.py",
                operation=CodeChangeOperation.MODIFY,
                change_summary="Add sub",
                generated_content=buggy_calc,
                related_plan_steps=["step-1"],
            )
        ],
    )
    repair_gen = CodeGenerationLLMOutput(
        generation_summary="Fixed subtraction operator in sub()",
        changes=[
            GeneratedChangeLLMItem(
                file_path="src/calc.py",
                operation=CodeChangeOperation.MODIFY,
                change_summary="Use subtraction operator",
                generated_content=fixed_calc,
                related_plan_steps=["step-1"],
            )
        ],
    )
    diag_out = _LLMFailureDiagnosis(
        category=FailureCategory.IMPLEMENTATION_BUG,
        repair_appropriate=True,
        confirmed_root_cause="sub() used + instead of -",
        affected_files=["src/calc.py"],
        failed_tests=["tests/test_calc.py::test_sub"],
        recommended_repair_strategy="Replace a + b with a - b",
        confidence=0.95,
    )
    bundle = RetrievalBundle(
        repository_id=REPO_ID,
        query="Add sub",
        items=[
            RetrievedEvidenceItem(
                file_path="src/calc.py",
                qualified_name="add",
                kind="function",
                start_line=1,
                end_line=2,
                snippet=old_calc,
                score=0.95,
            )
        ],
    )

    ctx = WorkflowContext(
        run_id="run-186-repair",
        command="coding",
        task_description="Add sub helper to src/calc.py",
        repository_id=REPO_ID,
        commit_sha="abc1234deadbeef",
        user_id="user-186",
        correlation_id="corr-186",
    )
    initial_state = wf._make_initial_state(ctx)
    initial_state["metadata"]["coding_base_snapshots"] = {"src/calc.py": old_calc}

    with (
        patch("app.agents.execution.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.graph_factory.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.nodes.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.understanding.invoke_structured_llm", AsyncMock(return_value=understanding_out)),
        patch("app.agents.coding.planner.invoke_structured_llm", AsyncMock(return_value=plan_out)),
        patch("app.agents.coding.generation.invoke_structured_llm", AsyncMock(side_effect=[initial_gen, repair_gen])),
        patch("app.agents.coding.failure_analysis.invoke_structured_llm", AsyncMock(return_value=diag_out)),
        patch("app.agents.coding.analyzer.retrieve_repository_evidence", AsyncMock(return_value=bundle)),
        patch(
            "app.agents.coding.structure.RepositoryStructureAnalyzer.fetch_overview_metadata",
            AsyncMock(return_value=({"index": {"status": "ready", "indexed_files_count": 3}}, [])),
        ),
        patch.object(boundary, "persist_operation_audits", AsyncMock(return_value=True)),
    ):
        # 1. Plan approval
        p1 = await wf.graph.ainvoke(initial_state, config=wf._make_graph_config(ctx))
        assert p1["pending_approval"]["action"] == "coding_plan_approval"

        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {"approval_decision": {"approved": True, "actor_id": "user-186"}, "pending_approval": None},
            as_node="validate_context_package",
        )
        p2 = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-186", repository_id=REPO_ID, resume=True))
        assert p2.status == "waiting_approval"
        patch_appr = p2.result["pending_approval"]
        assert patch_appr["action"] == "coding_patch_approval"

        # 2. Initial patch approval -> applies buggy_calc -> runs sandbox -> fails -> proposes repair -> pauses for FRESH repair approval!
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {"approved": True, "actor_id": "user-186", "approval_id": patch_appr["approval_id"]},
                "pending_approval": None,
            },
            as_node="prepare_review_result",
        )
        p3 = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-186", repository_id=REPO_ID, resume=True))
        assert p3.status == "waiting_approval"
        repair_appr = p3.result["pending_approval"]
        assert repair_appr["action"] == "coding_repair_approval"
        assert repair_appr["approval_id"] != patch_appr["approval_id"]
        assert repair_appr["resume_as_node"] == "validate_repair_patch"

        # 3. Fresh repair approval -> applies fixed_calc -> re-runs sandbox -> passes -> COMPLETED!
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {"approved": True, "actor_id": "user-186", "approval_id": repair_appr["approval_id"]},
                "pending_approval": None,
            },
            as_node="validate_repair_patch",
        )
        review_pause = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-186", repository_id=REPO_ID, resume=True))
        assert review_pause.status == "waiting_approval"
        assert review_pause.result["pending_approval"]["action"] == "coding_developer_review"

        # 4. Approve review (review_only) -> COMPLETED!
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {"approved": True, "actor_id": "user-186", "decision_type": "approve", "delivery_mode": "review_only"},
                "pending_approval": None,
            },
            as_node="prepare_developer_review",
        )
        done = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-186", repository_id=REPO_ID, resume=True))
        assert done.status == "completed"
        res = done.result
        assert res["task_status"] == "completed"
        assert res["verification_status"] == "passed"
        assert res["functional_verification_pending"] is False
        assert res["repair_attempt_count"] == 1
        assert len(res["verification_results_history"]) == 2
        assert len(res["repair_attempts"]) == 1
        assert res["repair_attempts"][0]["reverification_status"] == "passed"
        assert mock_sbx.run.await_count == 2
        assert "return a - b" in (rw_root / REPO_ID / ctx.run_id / "src" / "calc.py").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_coding_workflow_enforces_repair_budget_and_stops_on_repeated_signature(tmp_path: Path) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    src_dir = _seed_python_repo(ro_root)
    old_calc = (src_dir / "src" / "calc.py").read_text(encoding="utf-8")
    buggy_calc = old_calc + "\ndef sub(a: int, b: int) -> int:\n    return a + b\n"

    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    boundary = ControlledCodeEditBoundary(workspace_manager=ws_mgr, cfg=cfg)
    identical_fail = _sandbox_outcome(
        run_id="run-186-repeat",
        status="failed",
        exit_code=1,
        total_tests=2,
        passed_tests=1,
        failed_tests=1,
        failures=[StructuredTestFailure(test_name="test_sub", test_file="tests/test_calc.py", error_type="AssertionError")],
        stderr_excerpt="AssertionError: identical failure",
    )
    mock_sbx = AsyncMock()
    mock_sbx.run = AsyncMock(side_effect=[identical_fail, identical_fail])

    wf = CodingAgentWorkflow(
        checkpointer=MemorySaver(),
        workspace_manager=ws_mgr,
        edit_boundary=boundary,
        sandbox_manager=mock_sbx,
    )
    ctx = WorkflowContext(
        run_id="run-186-repeat",
        command="coding",
        task_description="Add sub",
        repository_id=REPO_ID,
        commit_sha="abc1234deadbeef",
        user_id="user-186",
    )
    initial_state = wf._make_initial_state(ctx)
    initial_state["metadata"]["coding_base_snapshots"] = {"src/calc.py": old_calc}

    understanding_out = TaskUnderstandingLLMOutput(
        normalized_description="Add sub",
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
    gen1 = CodeGenerationLLMOutput(
        generation_summary="Initial",
        changes=[GeneratedChangeLLMItem(file_path="src/calc.py", operation=CodeChangeOperation.MODIFY, change_summary="Add sub", generated_content=buggy_calc, related_plan_steps=["step-1"])],
    )
    gen2 = CodeGenerationLLMOutput(
        generation_summary="Retry 1",
        changes=[GeneratedChangeLLMItem(file_path="src/calc.py", operation=CodeChangeOperation.MODIFY, change_summary="Retry 1", generated_content=buggy_calc + "\n# comment\n", related_plan_steps=["step-1"])],
    )
    diag_out = _LLMFailureDiagnosis(
        category=FailureCategory.IMPLEMENTATION_BUG,
        repair_appropriate=True,
        confirmed_root_cause="Wrong operator",
        affected_files=["src/calc.py"],
        failed_tests=["tests/test_calc.py::test_sub"],
        recommended_repair_strategy="Fix sub",
        confidence=0.9,
    )
    bundle = RetrievalBundle(
        repository_id=REPO_ID,
        query="Add sub",
        items=[RetrievedEvidenceItem(file_path="src/calc.py", qualified_name="add", kind="function", start_line=1, end_line=2, snippet=old_calc, score=0.9)],
    )

    with (
        patch("app.agents.execution.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.graph_factory.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.nodes.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.understanding.invoke_structured_llm", AsyncMock(return_value=understanding_out)),
        patch("app.agents.coding.planner.invoke_structured_llm", AsyncMock(return_value=plan_out)),
        patch("app.agents.coding.generation.invoke_structured_llm", AsyncMock(side_effect=[gen1, gen2])),
        patch("app.agents.coding.failure_analysis.invoke_structured_llm", AsyncMock(return_value=diag_out)),
        patch("app.agents.coding.analyzer.retrieve_repository_evidence", AsyncMock(return_value=bundle)),
        patch("app.agents.coding.structure.RepositoryStructureAnalyzer.fetch_overview_metadata", AsyncMock(return_value=({"index": {"status": "ready"}}, []))),
        patch.object(boundary, "persist_operation_audits", AsyncMock(return_value=True)),
    ):
        await wf.graph.ainvoke(initial_state, config=wf._make_graph_config(ctx))
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {"approval_decision": {"approved": True, "actor_id": "user-186"}, "pending_approval": None},
            as_node="validate_context_package",
        )
        p2 = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-186", repository_id=REPO_ID, resume=True))
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {"approval_decision": {"approved": True, "actor_id": "user-186", "approval_id": p2.result["pending_approval"]["approval_id"]}, "pending_approval": None},
            as_node="prepare_review_result",
        )
        p3 = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-186", repository_id=REPO_ID, resume=True))
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {"approval_decision": {"approved": True, "actor_id": "user-186", "approval_id": p3.result["pending_approval"]["approval_id"]}, "pending_approval": None},
            as_node="validate_repair_patch",
        )
        final_res = await wf.execute(WorkflowContext(run_id=ctx.run_id, command="coding", user_id="user-186", repository_id=REPO_ID, resume=True))
        assert final_res.status == "failed"
        snap_final = await wf.graph.aget_state({"configurable": {"thread_id": ctx.run_id}})
        persisted = snap_final.values["result"]
        assert persisted["task_status"] == "failed"
        assert persisted["repair_exhausted"] is True
        assert "Repeated identical failure signature" in persisted["repair_stop_reason"]
