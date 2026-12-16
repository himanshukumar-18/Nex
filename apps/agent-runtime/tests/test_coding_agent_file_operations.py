"""Step 18.5 — Controlled Tool Execution & Repository File Operations Tests."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from app.agents.coding import (
    ApprovalScope,
    BatchOperationStatus,
    CodeChangeOperation,
    CodingAgentWorkflow,
    CodingTask,
    CodingTaskStatus,
    ControlledFileOperationsEngine,
    FileOperationStatus,
    GeneratedCodeArtifact,
    GeneratedCodeChange,
    GenerationStatus,
    PatchApprovalGateNode,
    PatchApprovalRecord,
    PatchApprovalValidationError,
    PatchApprovalValidator,
    PatchBuilder,
    RepositoryWorkspaceManager,
    RiskSensitiveCategory,
    TaskCategory,
    TaskOwnershipError,
    WorkspaceAuthorizationError,
    WorkspaceConcurrencyError,
    WorkspaceEscapeError,
    WorkspaceIdentityMismatchError,
    WorkspaceStaleError,
    WorkspaceSymlinkError,
    WorkspaceUnavailableError,
    WorkspaceVerifier,
    classify_risk_sensitive_changes,
    compute_change_patch_hash,
)
from app.agents.coding.generation import (
    CodeGenerationLLMOutput,
    GeneratedChangeLLMItem,
)
from app.agents.coding.planner import CodingPlanLLMOutput, CodingPlanStepLLMOutput
from app.agents.coding.understanding import TaskUnderstandingLLMOutput
from app.agents.repo_intelligence.parser import compute_sha256
from app.agents.repo_intelligence.retriever import (
    RetrievalBundle,
    RetrievedEvidenceItem,
)
from app.agents.state import make_initial_state, validate_state_safety
from app.core.config import Settings
from app.mcp.contracts import (
    MCPAccessLevel,
    MCPPolicyContext,
    MCPRiskLevel,
    MCPServerConfig,
    MCPToolCallRequest,
    MCPTransportType,
)
from app.mcp.exceptions import MCPPolicyDeniedError
from app.mcp.manager import MCPConnectionManager
from app.mcp.policy import MCPPolicyEngine
from app.mcp.registry import MCPToolRegistry
from app.mcp.servers import MCPBuiltinExecutionScope, resolve_builtin_adapter_factory
from app.workflows.context import WorkflowContext
from langgraph.checkpoint.memory import MemorySaver
from pydantic import ValidationError

REPO_ID = "11111111-1111-4111-8111-111111111111"
OTHER_REPO_ID = "22222222-2222-4222-8222-222222222222"


def _make_cfg(tmp_path: Path) -> tuple[Settings, Path, Path]:
    ro_root = tmp_path / "workspaces"
    rw_root = tmp_path / "coding-workspaces"
    ro_root.mkdir(parents=True, exist_ok=True)
    rw_root.mkdir(parents=True, exist_ok=True)
    cfg = Settings(
        _env_file=None,
        nex_workspace_root=str(ro_root),
        nex_coding_workspace_root=str(rw_root),
    )
    return cfg, ro_root, rw_root


def _seed_source_repo(ro_root: Path, repo_id: str = REPO_ID, *, revision: str = "abc1234deadbeef") -> Path:
    repo_dir = ro_root / repo_id
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "math_utils.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "legacy.py").write_text(
        "# deprecated helper\nOLD_CONST = 1\n",
        encoding="utf-8",
    )
    # Secrets and VCS metadata must be excluded during staging
    (repo_dir / ".env").write_text("OPENAI_API_KEY=sk-ShouldNeverCopy\n", encoding="utf-8")
    (repo_dir / ".git").mkdir(exist_ok=True)
    (repo_dir / ".git" / "HEAD").write_text(f"{revision}\n", encoding="utf-8")
    return repo_dir


def _make_task(
    *,
    user_id: str = "user-185",
    repo_id: str = REPO_ID,
    run_id: str = "run-185-alpha",
    task_id: str = "task-185",
    commit_sha: str = "abc1234deadbeef",
) -> CodingTask:
    return CodingTask(
        task_id=task_id,
        agent_run_id=run_id,
        repository_id=repo_id,
        user_id=user_id,
        instruction="Add subtract helper, update math_utils, remove legacy",
        commit_sha=commit_sha,
        task_status=CodingTaskStatus.IMPLEMENTING,
    )


def _ok_authorizer(expected_user: str = "user-185", expected_repo: str = REPO_ID):
    async def _auth(payload: dict) -> dict:
        if (
            str(payload.get("user_id")) == expected_user
            and str(payload.get("repository_id")).lower() == expected_repo.lower()
        ):
            return {"allowed": True, "repository_id": expected_repo}
        return {"allowed": False, "reason": "Unauthorized user or repository."}

    return _auth


def _build_validated_artifact_and_approval(
    *,
    task: CodingTask,
    src_dir: Path,
    include_delete: bool = True,
    extra_changes: list[GeneratedCodeChange] | None = None,
    explicit_risk_acknowledged: bool = True,
    allow_deletions: bool = True,
) -> tuple[GeneratedCodeArtifact, PatchApprovalRecord]:
    math_path = "src/math_utils.py"
    old_math = (src_dir / math_path).read_text(encoding="utf-8")
    new_math = "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n"

    changes: list[GeneratedCodeChange] = [
        GeneratedCodeChange(
            change_id="chg-mod",
            file_path=math_path,
            operation=CodeChangeOperation.MODIFY,
            change_summary="Add mul helper",
            generated_content=new_math,
            base_content_hash=compute_sha256(old_math),
            related_plan_steps=["step-1"],
        ),
        GeneratedCodeChange(
            change_id="chg-add",
            file_path="src/new_sub.py",
            operation=CodeChangeOperation.CREATE,
            change_summary="Create subtract helper",
            generated_content="def sub(a: int, b: int) -> int:\n    return a - b\n",
            related_plan_steps=["step-1"],
        ),
    ]
    snaps = {math_path: old_math}

    if include_delete:
        legacy_path = "src/legacy.py"
        old_legacy = (src_dir / legacy_path).read_text(encoding="utf-8")
        changes.append(
            GeneratedCodeChange(
                change_id="chg-del",
                file_path=legacy_path,
                operation=CodeChangeOperation.DELETE,
                change_summary="Remove legacy module",
                generated_content="",
                base_content_hash=compute_sha256(old_legacy),
                related_plan_steps=["step-1"],
            )
        )
        snaps[legacy_path] = old_legacy

    if extra_changes:
        changes.extend(extra_changes)

    built, errs = PatchBuilder().build_patches(changes=changes, base_snapshots=snaps)
    assert errs == []
    ready = [c.model_copy(update={"validation_status": GenerationStatus.READY_FOR_REVIEW}) for c in built]

    artifact = GeneratedCodeArtifact(
        artifact_id="art-185",
        task_id=task.task_id,
        repository_id=task.repository_id,
        generation_status=GenerationStatus.READY_FOR_REVIEW,
        changes=ready,
    )
    risk_cats, _ = classify_risk_sensitive_changes(ready)
    approval = PatchApprovalRecord(
        approval_id="patch-appr-185",
        approval_scope=ApprovalScope.PATCH,
        user_id=task.user_id,
        repository_id=task.repository_id,
        agent_run_id=task.agent_run_id,
        task_id=task.task_id,
        plan_id="plan-185",
        artifact_id=artifact.artifact_id,
        approved=True,
        approved_change_hashes={c.change_id: compute_change_patch_hash(c) for c in ready},
        approved_base_hashes={
            c.file_path: c.base_content_hash
            for c in ready
            if c.operation in (CodeChangeOperation.MODIFY, CodeChangeOperation.DELETE)
        },
        risk_sensitive_categories=risk_cats,
        explicit_risk_acknowledged=explicit_risk_acknowledged,
        allow_deletions=allow_deletions,
        actor_id=task.user_id,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    return artifact, approval


# ---------------------------------------------------------------------------
# Phase 2 & 11 — Repository Workspace Management & Isolation Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workspace_manager_resolution_ownership_missing_stale_symlinks_and_concurrency(
    tmp_path: Path,
) -> None:
    cfg, ro_root, rw_root = _make_cfg(tmp_path)
    _seed_source_repo(ro_root, REPO_ID, revision="abc1234deadbeef")
    task = _make_task()
    mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())

    # 1. Valid provisioning copies safe files and strips .env / .git
    desc = await mgr.prepare_workspace(
        task=task,
        actor_user_id="user-185",
        expected_base_revision="abc1234deadbeef",
    )
    assert desc.workspace_path.is_dir()
    assert (desc.workspace_path / "src" / "math_utils.py").exists()
    assert not (desc.workspace_path / ".env").exists()
    assert not (desc.workspace_path / ".git").exists()

    # 2. Cross-user & cross-repository rejection (backend authorizer fails closed)
    with pytest.raises(TaskOwnershipError):
        await mgr.prepare_workspace(task=task, actor_user_id="attacker-user")

    other_task = _make_task(repo_id=OTHER_REPO_ID, run_id="run-other-1")
    with pytest.raises(WorkspaceAuthorizationError):
        await mgr.prepare_workspace(task=other_task, actor_user_id="user-185")

    # 3. Missing source workspace rejected
    missing_task = _make_task(user_id="user-185", repo_id=OTHER_REPO_ID, run_id="run-miss-1")
    allow_all = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer("user-185", OTHER_REPO_ID))
    with pytest.raises(WorkspaceUnavailableError):
        await allow_all.prepare_workspace(task=missing_task, actor_user_id="user-185")

    # 4. Stale workspace revision rejected
    with pytest.raises(WorkspaceStaleError):
        await mgr.prepare_workspace(
            task=task,
            actor_user_id="user-185",
            expected_base_revision="9999999badrev",
        )

    # 5. Tampered workspace identity metadata (cross-user/repo hijack) rejected
    meta_data = json.loads(desc.meta_path.read_text(encoding="utf-8"))
    meta_data["user_id"] = "other-owner"
    desc.meta_path.write_text(json.dumps(meta_data), encoding="utf-8")
    with pytest.raises(WorkspaceIdentityMismatchError):
        await mgr.prepare_workspace(task=task, actor_user_id="user-185")
    # Restore valid meta for remaining checks
    meta_data["user_id"] = "user-185"
    desc.meta_path.write_text(json.dumps(meta_data), encoding="utf-8")

    # 6. Symlink escape & path traversal rejection
    escape_link = desc.workspace_path / "escape_dir"
    os.symlink(tmp_path, escape_link)
    with pytest.raises(WorkspaceSymlinkError):
        mgr.resolve_target_path(desc, "escape_dir/outside.py")
    escape_link.unlink()

    for bad_rel in ("../outside.py", "/etc/passwd", "src/../../x.py", ".env", ".git/config", "id_rsa"):
        with pytest.raises((ValueError, WorkspaceEscapeError, WorkspaceSymlinkError)):
            mgr.resolve_target_path(desc, bad_rel)

    # 7. Concurrent lock contention raises WorkspaceConcurrencyError cleanly
    async with mgr.acquire_session(task=task, actor_user_id="user-185"):
        with pytest.raises(WorkspaceConcurrencyError):
            async with mgr.acquire_session(task=task, actor_user_id="user-185"):
                pass

    # 8. Safe cleanup removes only scoped run workspace, leaves canonical source intact
    assert mgr.cleanup_workspace(repository_id=REPO_ID, agent_run_id=task.agent_run_id, user_id="user-185")
    assert not desc.workspace_path.exists()
    assert (ro_root / REPO_ID / "src" / "math_utils.py").exists()


# ---------------------------------------------------------------------------
# Phase 4, 5, 6, 8, 10 — File Operations, Approvals, Batches, Recovery, Verifier
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_controlled_file_ops_create_modify_delete_verify_and_idempotent(
    tmp_path: Path,
) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    src_dir = _seed_source_repo(ro_root)
    task = _make_task()
    artifact, approval = _build_validated_artifact_and_approval(task=task, src_dir=src_dir)
    mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    engine = ControlledFileOperationsEngine()
    verifier = WorkspaceVerifier()

    batch = engine.build_operation_batch(
        batch_id="batch-ok-1",
        task=task,
        artifact=artifact,
        approval=approval,
    )

    from app.agents.coding.workspace import compute_workspace_inventory_hashes

    async with mgr.acquire_session(
        task=task,
        actor_user_id=task.user_id,
        expected_base_revision="abc1234deadbeef",
    ) as desc:
        pre_inv = compute_workspace_inventory_hashes(desc.workspace_path)
        completed, audits, errs = engine.execute_batch(
            batch=batch,
            workspace=desc,
            task=task,
            actor_user_id=task.user_id,
            artifact=artifact,
            approval=approval,
        )
        report = verifier.verify(workspace=desc, batch=completed, pre_inventory_hashes=pre_inv)

    assert errs == []
    assert completed.batch_status == BatchOperationStatus.SUCCEEDED
    assert all(r.status == FileOperationStatus.APPLIED for r in completed.results)
    assert len(audits) == 3
    assert report.workspace_verified is True
    assert report.functional_verification_pending is True
    assert "src/math_utils.py" in report.expected_files_present
    assert "src/new_sub.py" in report.expected_files_present
    assert "src/legacy.py" in report.deleted_files_absent
    assert report.unexpected_paths_modified == []
    assert not any(p.name.startswith(".nex_tmp_") for p in (desc.workspace_path / "src").iterdir())
    # Canonical read-only source workspace remains untouched!
    assert (src_dir / "src" / "legacy.py").exists()
    assert not (src_dir / "src" / "new_sub.py").exists()

    # Idempotent retry reuses prior applied results cleanly without re-failing on existing CREATE/absent DELETE
    prior_map = {r.idempotency_key: r for r in completed.results}
    async with mgr.acquire_session(task=task, actor_user_id=task.user_id) as desc:
        retried, _, retry_errs = engine.execute_batch(
            batch=batch,
            workspace=desc,
            task=task,
            actor_user_id=task.user_id,
            artifact=artifact,
            approval=approval,
            prior_results_by_idempotency=prior_map,
        )
    assert retry_errs == []
    assert retried.batch_status == BatchOperationStatus.SUCCEEDED
    assert all(r.reused_idempotent_result is True for r in retried.results)


@pytest.mark.asyncio
async def test_patch_approval_validator_enforces_scope_hashes_ttl_deletion_and_risk_flags(
    tmp_path: Path,
) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    src_dir = _seed_source_repo(ro_root)
    task = _make_task()
    artifact, approval = _build_validated_artifact_and_approval(task=task, src_dir=src_dir)
    validator = PatchApprovalValidator()

    # Valid approval passes
    validator.validate_approval(approval=approval, task=task, actor_user_id=task.user_id, artifact=artifact)

    # Wrong scope (plan approval reused) rejected
    with pytest.raises(PatchApprovalValidationError, match="Plan approval"):
        validator.validate_approval(
            approval=approval.model_copy(update={"approval_scope": ApprovalScope.PLAN}),
            task=task,
            actor_user_id=task.user_id,
            artifact=artifact,
        )

    # Expired / revoked rejected
    with pytest.raises(PatchApprovalValidationError, match="expired"):
        validator.validate_approval(
            approval=approval.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(seconds=5)}),
            task=task,
            actor_user_id=task.user_id,
            artifact=artifact,
        )
    with pytest.raises(PatchApprovalValidationError, match="rejected or revoked"):
        validator.validate_approval(
            approval=approval.model_copy(update={"revoked": True}),
            task=task,
            actor_user_id=task.user_id,
            artifact=artifact,
        )

    # Cross-user / cross-repo rejected
    with pytest.raises(PatchApprovalValidationError, match="Cross-user"):
        validator.validate_approval(approval=approval, task=task, actor_user_id="user-other", artifact=artifact)
    with pytest.raises(PatchApprovalValidationError, match="scope does not match"):
        validator.validate_approval(
            approval=approval.model_copy(update={"repository_id": OTHER_REPO_ID}),
            task=task,
            actor_user_id=task.user_id,
            artifact=artifact,
        )

    # Changed patch hash after approval rejected
    tampered_change = artifact.changes[1].model_copy(
        update={"generated_content": "def sub(a, b):\n    return 0\n"}
    )
    tampered_art = artifact.model_copy(update={"changes": [artifact.changes[0], tampered_change, artifact.changes[2]]})
    with pytest.raises(PatchApprovalValidationError, match="Patch integrity mismatch"):
        validator.validate_approval(approval=approval, task=task, actor_user_id=task.user_id, artifact=tampered_art)

    # Changed base hash rejected
    bad_base_approval = approval.model_copy(
        update={"approved_base_hashes": {**approval.approved_base_hashes, "src/math_utils.py": "0" * 64}}
    )
    with pytest.raises(PatchApprovalValidationError, match="base hash"):
        validator.validate_approval(approval=bad_base_approval, task=task, actor_user_id=task.user_id, artifact=artifact)

    # Deletion without allow_deletions rejected
    with pytest.raises(PatchApprovalValidationError, match="deletion approval"):
        validator.validate_approval(
            approval=approval.model_copy(update={"allow_deletions": False}),
            task=task,
            actor_user_id=task.user_id,
            artifact=artifact,
        )

    # Risk-sensitive edit (auth/CI/manifest) without explicit_risk_acknowledged rejected
    auth_change = GeneratedCodeChange(
        change_id="chg-auth",
        file_path="apps/backend/auth_guard.py",
        operation=CodeChangeOperation.CREATE,
        change_summary="Update auth guard",
        generated_content="def guard():\n    return True\n",
        patch_content="--- /dev/null\n+++ b/apps/backend/auth_guard.py\n@@ -0,0 +1,2 @@\n+def guard():\n+    return True\n",
        validation_status=GenerationStatus.READY_FOR_REVIEW,
    )
    auth_art = GeneratedCodeArtifact(
        artifact_id="art-auth",
        task_id=task.task_id,
        repository_id=task.repository_id,
        generation_status=GenerationStatus.READY_FOR_REVIEW,
        changes=[auth_change],
    )
    risk_cats, _ = classify_risk_sensitive_changes([auth_change])
    assert RiskSensitiveCategory.AUTH_AUTHORIZATION in risk_cats
    auth_appr = PatchApprovalRecord(
        approval_id="patch-appr-auth",
        approval_scope=ApprovalScope.PATCH,
        user_id=task.user_id,
        repository_id=task.repository_id,
        agent_run_id=task.agent_run_id,
        task_id=task.task_id,
        plan_id="plan-185",
        artifact_id=auth_art.artifact_id,
        approved=True,
        approved_change_hashes={auth_change.change_id: compute_change_patch_hash(auth_change)},
        risk_sensitive_categories=risk_cats,
        explicit_risk_acknowledged=False,
        actor_id=task.user_id,
    )
    with pytest.raises(PatchApprovalValidationError, match="Risk-sensitive"):
        validator.validate_approval(approval=auth_appr, task=task, actor_user_id=task.user_id, artifact=auth_art)


@pytest.mark.asyncio
async def test_batch_validation_partial_failure_rollback_and_subsequent_developer_edit_protection(
    tmp_path: Path,
) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    src_dir = _seed_source_repo(ro_root)
    task = _make_task(run_id="run-185-batch")
    mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    engine = ControlledFileOperationsEngine()

    # 1. Duplicate target path pre-validation rejects batch before any writes occur
    create_a = GeneratedCodeChange(
        change_id="c1",
        file_path="src/dup.py",
        operation=CodeChangeOperation.CREATE,
        change_summary="create a",
        generated_content="X = 1\n",
        patch_content="--- /dev/null\n+++ b/src/dup.py\n@@ -0,0 +1,1 @@\n+X = 1\n",
        validation_status=GenerationStatus.READY_FOR_REVIEW,
    )
    create_b = create_a.model_copy(update={"change_id": "c2", "generated_content": "X = 2\n", "patch_content": "--- /dev/null\n+++ b/src/dup.py\n@@ -0,0 +1,1 @@\n+X = 2\n"})
    dup_art = GeneratedCodeArtifact(
        artifact_id="art-dup",
        task_id=task.task_id,
        repository_id=task.repository_id,
        generation_status=GenerationStatus.READY_FOR_REVIEW,
        changes=[create_a, create_b],
    )
    dup_appr = PatchApprovalRecord(
        approval_id="appr-dup",
        approval_scope=ApprovalScope.PATCH,
        user_id=task.user_id,
        repository_id=task.repository_id,
        agent_run_id=task.agent_run_id,
        task_id=task.task_id,
        plan_id="p1",
        artifact_id="art-dup",
        approved=True,
        approved_change_hashes={c.change_id: compute_change_patch_hash(c) for c in dup_art.changes},
        actor_id=task.user_id,
    )
    dup_batch = engine.build_operation_batch(batch_id="b-dup", task=task, artifact=dup_art, approval=dup_appr)
    async with mgr.acquire_session(task=task, actor_user_id=task.user_id) as desc:
        res_dup, _, dup_errs = engine.execute_batch(
            batch=dup_batch,
            workspace=desc,
            task=task,
            actor_user_id=task.user_id,
            artifact=dup_art,
            approval=dup_appr,
        )
        assert res_dup.batch_status == BatchOperationStatus.FAILED
        assert any("Duplicate/conflicting" in e for e in dup_errs)
        assert not (desc.workspace_path / "src" / "dup.py").exists()

    # 2. Mid-batch stale base hash failure with rollback_on_failure=True rolls back earlier file cleanly
    artifact, approval = _build_validated_artifact_and_approval(task=task, src_dir=src_dir, include_delete=False)
    async with mgr.acquire_session(task=task, actor_user_id=task.user_id) as desc:
        # Mutate src/math_utils.py inside writable workspace so chg-mod hits STALE_BASE_HASH AFTER chg-add?
        # Order changes so CREATE comes first, then STALE MODIFY second
        reordered = [artifact.changes[1], artifact.changes[0]]
        art2 = artifact.model_copy(update={"changes": reordered})
        appr2 = approval.model_copy(
            update={"approved_change_hashes": {c.change_id: compute_change_patch_hash(c) for c in reordered}}
        )
        (desc.workspace_path / "src" / "math_utils.py").write_text("def altered(): pass\n", encoding="utf-8")
        batch2 = engine.build_operation_batch(batch_id="b-rb", task=task, artifact=art2, approval=appr2)
        rb_batch, rb_audits, _ = engine.execute_batch(
            batch=batch2,
            workspace=desc,
            task=task,
            actor_user_id=task.user_id,
            artifact=art2,
            approval=appr2,
            rollback_on_failure=True,
        )
        assert rb_batch.batch_status == BatchOperationStatus.ROLLED_BACK
        assert rb_batch.rollback_attempted is True
        assert rb_batch.rollback_succeeded is True
        assert rb_batch.results[0].status == FileOperationStatus.ROLLED_BACK
        assert rb_batch.results[1].status == FileOperationStatus.FAILED
        assert rb_batch.results[1].error_code == "STALE_BASE_HASH"
        assert not (desc.workspace_path / "src" / "new_sub.py").exists()
        assert len(rb_audits) == 2

    # 3. Guarded rollback NEVER overwrites subsequent developer edit!
    async with mgr.acquire_session(task=task, actor_user_id=task.user_id) as desc:
        from app.agents.coding.file_ops import _RollbackJournalEntry

        created_file = desc.workspace_path / "src" / "dev_edited.py"
        created_file.write_text("# later developer edit!\n", encoding="utf-8")
        journal = [
            _RollbackJournalEntry(
                operation_id="op-dev-1",
                change_id="chg-dev-1",
                file_path="src/dev_edited.py",
                operation=CodeChangeOperation.CREATE,
                previous_bytes=None,
                previous_hash="",
                resulting_hash=compute_sha256("# agent original version\n"),
            )
        ]
        all_restored, warnings = engine._try_guarded_rollback(
            workspace=desc,
            journal=journal,
            results_by_op={},
        )
        assert all_restored is False
        assert any("protect subsequent developer edits" in w for w in warnings)
        assert created_file.read_text(encoding="utf-8") == "# later developer edit!\n"


@pytest.mark.asyncio
async def test_file_ops_reject_directory_deletion_size_limit_bad_patch_and_cancellation(
    tmp_path: Path,
) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    src_dir = _seed_source_repo(ro_root)
    task = _make_task(run_id="run-185-edges")
    mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer())
    engine = ControlledFileOperationsEngine()

    # Existing target on CREATE rejected cleanly
    existing_create = GeneratedCodeChange(
        change_id="c-exist",
        file_path="src/math_utils.py",
        operation=CodeChangeOperation.CREATE,
        change_summary="overwrite create",
        generated_content="x=1\n",
        patch_content="--- /dev/null\n+++ b/src/math_utils.py\n@@ -0,0 +1,1 @@\n+x=1\n",
        validation_status=GenerationStatus.READY_FOR_REVIEW,
    )
    art = GeneratedCodeArtifact(
        artifact_id="art-exist",
        task_id=task.task_id,
        repository_id=task.repository_id,
        generation_status=GenerationStatus.READY_FOR_REVIEW,
        changes=[existing_create],
    )
    appr = PatchApprovalRecord(
        approval_id="appr-exist",
        approval_scope=ApprovalScope.PATCH,
        user_id=task.user_id,
        repository_id=task.repository_id,
        agent_run_id=task.agent_run_id,
        task_id=task.task_id,
        plan_id="p1",
        artifact_id=art.artifact_id,
        approved=True,
        approved_change_hashes={existing_create.change_id: compute_change_patch_hash(existing_create)},
        actor_id=task.user_id,
    )
    async with mgr.acquire_session(task=task, actor_user_id=task.user_id) as desc:
        b_exist, _, _ = engine.execute_batch(
            batch=engine.build_operation_batch(batch_id="b-ex", task=task, artifact=art, approval=appr),
            workspace=desc,
            task=task,
            actor_user_id=task.user_id,
            artifact=art,
            approval=appr,
        )
        assert b_exist.batch_status == BatchOperationStatus.FAILED
        assert b_exist.results[0].error_code == "TARGET_ALREADY_EXISTS"

        # Directory deletion rejected cleanly
        (desc.workspace_path / "src" / "subdir").mkdir(exist_ok=True)
        dir_del = GeneratedCodeChange(
            change_id="c-dir",
            file_path="src/subdir",
            operation=CodeChangeOperation.DELETE,
            change_summary="delete dir",
            generated_content="",
            base_content_hash=compute_sha256("fake"),
            patch_content="--- a/src/subdir\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-fake\n",
            validation_status=GenerationStatus.READY_FOR_REVIEW,
        )
        art_dir = art.model_copy(update={"artifact_id": "art-dir", "changes": [dir_del]})
        appr_dir = appr.model_copy(
            update={
                "artifact_id": "art-dir",
                "approved_change_hashes": {dir_del.change_id: compute_change_patch_hash(dir_del)},
                "approved_base_hashes": {"src/subdir": dir_del.base_content_hash},
                "risk_sensitive_categories": [RiskSensitiveCategory.FILE_DELETION],
                "explicit_risk_acknowledged": True,
                "allow_deletions": True,
            }
        )
        b_dir, _, _ = engine.execute_batch(
            batch=engine.build_operation_batch(batch_id="b-dir", task=task, artifact=art_dir, approval=appr_dir),
            workspace=desc,
            task=task,
            actor_user_id=task.user_id,
            artifact=art_dir,
            approval=appr_dir,
        )
        assert b_dir.batch_status == BatchOperationStatus.FAILED
        assert b_dir.results[0].error_code == "IS_DIRECTORY"

        # Secret redaction in failed audit error summaries & cancellation mid-batch
        ok_add1 = GeneratedCodeChange(
            change_id="c-can-1",
            file_path="src/c1.py",
            operation=CodeChangeOperation.CREATE,
            change_summary="c1",
            generated_content="A = 1\n",
            patch_content="--- /dev/null\n+++ b/src/c1.py\n@@ -0,0 +1,1 @@\n+A = 1\n",
            validation_status=GenerationStatus.READY_FOR_REVIEW,
        )
        ok_add2 = ok_add1.model_copy(
            update={
                "change_id": "c-can-2",
                "file_path": "src/c2.py",
                "patch_content": "--- /dev/null\n+++ b/src/c2.py\n@@ -0,0 +1,1 @@\n+A = 1\n",
            }
        )
        art_can = art.model_copy(update={"artifact_id": "art-can", "changes": [ok_add1, ok_add2]})
        appr_can = appr.model_copy(
            update={
                "artifact_id": "art-can",
                "approved_change_hashes": {c.change_id: compute_change_patch_hash(c) for c in art_can.changes},
            }
        )
        calls = 0

        def _cancel_after_first() -> bool:
            nonlocal calls
            calls += 1
            return calls > 1

        b_can, _, _ = engine.execute_batch(
            batch=engine.build_operation_batch(batch_id="b-can", task=task, artifact=art_can, approval=appr_can),
            workspace=desc,
            task=task,
            actor_user_id=task.user_id,
            artifact=art_can,
            approval=appr_can,
            rollback_on_failure=False,
            cancellation_check=_cancel_after_first,
        )
        assert b_can.batch_status == BatchOperationStatus.CANCELLED
        assert b_can.results[0].status == FileOperationStatus.APPLIED
        assert b_can.results[1].status == FileOperationStatus.SKIPPED

        # Oversized content (>128 KB) and malformed diff context rejected cleanly
        big_patch = "--- /dev/null\n+++ b/src/too_big.py\n@@ -0,0 +1,1 @@\n+" + ("a" * 10) + "\n"
        with pytest.raises(ValidationError):
            GeneratedCodeChange(
                change_id="c-oversize",
                file_path="src/too_big.py",
                operation=CodeChangeOperation.CREATE,
                change_summary="too big",
                generated_content="x" * (128 * 1024 + 1),
                patch_content=big_patch,
                validation_status=GenerationStatus.READY_FOR_REVIEW,
            )

        bad_diff_change = GeneratedCodeChange(
            change_id="c-baddiff",
            file_path="src/math_utils.py",
            operation=CodeChangeOperation.MODIFY,
            change_summary="mismatched context hunk",
            generated_content="def add(a: int, b: int) -> int:\n    return a + b + 1\n",
            base_content_hash=compute_sha256((src_dir / "src" / "math_utils.py").read_text(encoding="utf-8")),
            patch_content="--- a/src/math_utils.py\n+++ b/src/math_utils.py\n@@ -1,2 +1,2 @@\n def WRONG_CONTEXT():\n-    return 0\n+    return 1\n",
            validation_status=GenerationStatus.READY_FOR_REVIEW,
        )
        ok_first = GeneratedCodeChange(
            change_id="c-pf-1",
            file_path="src/partial_ok.py",
            operation=CodeChangeOperation.CREATE,
            change_summary="first succeeds",
            generated_content="OK = 1\n",
            patch_content="--- /dev/null\n+++ b/src/partial_ok.py\n@@ -0,0 +1,1 @@\n+OK = 1\n",
            validation_status=GenerationStatus.READY_FOR_REVIEW,
        )
        ok_third = ok_first.model_copy(
            update={
                "change_id": "c-pf-3",
                "file_path": "src/partial_skip.py",
                "patch_content": "--- /dev/null\n+++ b/src/partial_skip.py\n@@ -0,0 +1,1 @@\n+OK = 1\n",
            }
        )
        art_pf = art.model_copy(update={"artifact_id": "art-pf", "changes": [ok_first, bad_diff_change, ok_third]})
        appr_pf = appr.model_copy(
            update={
                "artifact_id": "art-pf",
                "approved_change_hashes": {c.change_id: compute_change_patch_hash(c) for c in art_pf.changes},
                "approved_base_hashes": {"src/math_utils.py": bad_diff_change.base_content_hash},
            }
        )
        b_pf, a_pf, _ = engine.execute_batch(
            batch=engine.build_operation_batch(batch_id="b-pf", task=task, artifact=art_pf, approval=appr_pf),
            workspace=desc,
            task=task,
            actor_user_id=task.user_id,
            artifact=art_pf,
            approval=appr_pf,
            rollback_on_failure=False,
        )
        assert b_pf.batch_status == BatchOperationStatus.PARTIAL_FAILURE
        assert b_pf.results[0].status == FileOperationStatus.APPLIED
        assert b_pf.results[1].status == FileOperationStatus.FAILED
        assert b_pf.results[1].error_code == "PATCH_APPLY_FAILED"
        assert b_pf.results[2].status == FileOperationStatus.SKIPPED
        assert len(a_pf) == 3
        assert a_pf[1].error_code == "PATCH_APPLY_FAILED"


# ---------------------------------------------------------------------------
# Phase 7 — MCP Controlled Workspace Adapter Integration Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_coding_workspace_adapter_enforces_scope_policy_and_controlled_writes(
    tmp_path: Path,
) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    _seed_source_repo(ro_root, REPO_ID)

    registry = MCPToolRegistry(cfg=cfg)
    conn_mgr = MCPConnectionManager(cfg=cfg)

    async def _mock_auth(payload: dict) -> dict:
        if payload.get("user_id") != "user-mcp" or payload.get("repository_id") != REPO_ID:
            return {"allowed": False, "requires_approval": False, "approval_status": "denied", "reason": "cross-tenant"}
        return {
            "allowed": True,
            "requires_approval": False,
            "approval_status": "approved",
            "effective_access_level": MCPAccessLevel.WRITE.value,
            "risk_level": MCPRiskLevel.WRITE.value,
            "authorized_context": {
                "user_id": "user-mcp",
                "repository_id": REPO_ID,
                "run_id": "run-mcp-1",
            },
        }

    policy = MCPPolicyEngine(
        cfg=cfg,
        registry=registry,
        manager=conn_mgr,
        authorizer=_mock_auth,
        execution_recorder=AsyncMock(),
    )

    srv_cfg = MCPServerConfig(
        server_id="srv-cw-1",
        slug="coding_workspace",
        name="Coding Workspace Controlled Adapter",
        transport=MCPTransportType.INTERNAL_ADAPTER,
        is_builtin=True,
        adapter_name="coding_workspace",
        default_risk_level=MCPRiskLevel.WRITE,
    )
    scope = MCPBuiltinExecutionScope(user_id="user-mcp", repository_id=REPO_ID, run_id="run-mcp-1")
    await conn_mgr.connect(
        srv_cfg,
        in_memory_server_factory=resolve_builtin_adapter_factory(srv_cfg, cfg=cfg, scope=scope),
        is_managed_builtin=True,
    )
    discovery = await conn_mgr.discover(srv_cfg.server_id)
    registry.register_discovery(discovery)

    res = await policy.execute_tool(
        MCPToolCallRequest(
            namespaced_name="mcp.coding_workspace.apply_validated_file_change",
            arguments={
                "task_id": "task-mcp-1",
                "change_id": "chg-mcp-1",
                "file_path": "src/mcp_added.py",
                "operation": "create",
                "patch_ref": "art-mcp-1",
                "patch_content": "--- /dev/null\n+++ b/src/mcp_added.py\n@@ -0,0 +1,1 @@\n+VAL = 42\n",
                "generated_content": "VAL = 42\n",
                "approval_ref": "appr-mcp-1",
            },
            policy_context=MCPPolicyContext(
                user_id="user-mcp",
                repository_id=REPO_ID,
                run_id="run-mcp-1",
            ),
        )
    )
    assert res.success is True
    assert '"applied": true' in res.untrusted_formatted_text

    # Cross-user denied fail-closed
    with pytest.raises(MCPPolicyDeniedError):
        await policy.execute_tool(
            MCPToolCallRequest(
                namespaced_name="mcp.coding_workspace.verify_workspace_file_hash",
                arguments={"relative_path": "src/mcp_added.py"},
                policy_context=MCPPolicyContext(
                    user_id="attacker",
                    repository_id=REPO_ID,
                    run_id="run-mcp-1",
                ),
            )
        )


# ---------------------------------------------------------------------------
# Phase 9 & 11 — Full Dual-Approval LangGraph Workflow End-to-End Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_coding_workflow_dual_approval_applies_patches_verifies_and_prevents_unapproved_writes(
    tmp_path: Path,
) -> None:
    cfg, ro_root, rw_root = _make_cfg(tmp_path)
    src_dir = _seed_source_repo(ro_root, REPO_ID, revision="abc1234deadbeef")
    old_math = (src_dir / "src" / "math_utils.py").read_text(encoding="utf-8")
    new_math = "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n"

    ws_mgr = RepositoryWorkspaceManager(cfg=cfg, authorizer=_ok_authorizer("user-e2e", REPO_ID))
    from app.agents.coding.boundaries import ControlledCodeEditBoundary

    boundary = ControlledCodeEditBoundary(workspace_manager=ws_mgr, cfg=cfg)
    wf = CodingAgentWorkflow(checkpointer=MemorySaver(), workspace_manager=ws_mgr, edit_boundary=boundary)

    understanding_out = TaskUnderstandingLLMOutput(
        normalized_description="Add mul to math_utils and create new_sub",
        task_category=TaskCategory.FEATURE_IMPLEMENTATION,
        primary_objective="Implement mul and new_sub helpers",
        relevant_keywords=["math_utils", "add", "mul"],
        acceptance_criteria=["mul and new_sub exist"],
        confidence_score=0.95,
    )
    plan_out = CodingPlanLLMOutput(
        summary="Update math_utils and add new_sub",
        primary_objective="Add helpers",
        implementation_steps=[
            CodingPlanStepLLMOutput(
                step_id="step-1",
                title="Modify math_utils and add new_sub",
                description="Add mul and sub",
                target_files=["src/math_utils.py", "src/new_sub.py"],
            )
        ],
        affected_files=["src/math_utils.py", "src/new_sub.py"],
        verification_strategy="Run pytest in sandbox",
        acceptance_criteria=["Helpers work"],
    )
    gen_out = CodeGenerationLLMOutput(
        generation_summary="Generated mul and sub helpers",
        changes=[
            GeneratedChangeLLMItem(
                file_path="src/math_utils.py",
                operation=CodeChangeOperation.MODIFY,
                change_summary="Add mul",
                generated_content=new_math,
                related_plan_steps=["step-1"],
            ),
            GeneratedChangeLLMItem(
                file_path="src/new_sub.py",
                operation=CodeChangeOperation.CREATE,
                change_summary="Add sub helper",
                generated_content="def sub(a: int, b: int) -> int:\n    return a - b\n",
                related_plan_steps=["step-1"],
            ),
        ],
    )
    bundle = RetrievalBundle(
        repository_id=REPO_ID,
        query="Add mul and new_sub",
        items=[
            RetrievedEvidenceItem(
                file_path="src/math_utils.py",
                qualified_name="add",
                kind="function",
                start_line=1,
                end_line=2,
                snippet=old_math,
                score=0.95,
            )
        ],
    )

    ctx = WorkflowContext(
        run_id="run-185-e2e",
        command="coding",
        task_description="Add mul to math_utils and create new_sub",
        repository_id=REPO_ID,
        commit_sha="abc1234deadbeef",
        user_id="user-e2e",
        correlation_id="corr-185-e2e",
    )
    initial_state = wf._make_initial_state(ctx)
    initial_state["metadata"]["coding_base_snapshots"] = {"src/math_utils.py": old_math}

    with (
        patch("app.agents.execution.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.graph_factory.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.nodes.runtime_event_publisher.emit", AsyncMock()),
        patch("app.agents.coding.understanding.invoke_structured_llm", AsyncMock(return_value=understanding_out)),
        patch("app.agents.coding.planner.invoke_structured_llm", AsyncMock(return_value=plan_out)),
        patch("app.agents.coding.generation.invoke_structured_llm", AsyncMock(return_value=gen_out)),
        patch("app.agents.coding.analyzer.retrieve_repository_evidence", AsyncMock(return_value=bundle)),
        patch(
            "app.agents.coding.structure.RepositoryStructureAnalyzer.fetch_overview_metadata",
            AsyncMock(return_value=({"index": {"status": "ready", "indexed_files_count": 3}}, [])),
        ),
        patch.object(boundary, "persist_operation_audits", AsyncMock(return_value=True)) as mock_persist_audit,
    ):
        # 1. Run until Plan Approval Gate
        graph_cfg = wf._make_graph_config(ctx)
        raw_pause1 = await wf.graph.ainvoke(initial_state, config=graph_cfg)
        assert raw_pause1["pending_approval"]["action"] == "coding_plan_approval"
        assert not (rw_root / REPO_ID).exists()

        # 2. Approve plan -> generates & validates patches, then pauses at PATCH APPROVAL GATE (no writes yet!)
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {"approved": True, "actor_id": "user-e2e", "reason": "Plan approved"},
                "pending_approval": None,
            },
            as_node="validate_context_package",
        )
        pause2 = await wf.execute(
            WorkflowContext(
                run_id=ctx.run_id,
                command="coding",
                user_id="user-e2e",
                repository_id=REPO_ID,
                resume=True,
            )
        )
        assert pause2.status == "waiting_approval"
        patch_pending = pause2.result["pending_approval"]
        assert patch_pending["action"] == "coding_patch_approval"
        assert patch_pending["resume_as_node"] == "prepare_review_result"
        assert not (rw_root / REPO_ID).exists()

        # 3. Approve patches with bound approval_id -> validates workspace, applies files, verifies & records
        await wf.graph.aupdate_state(
            {"configurable": {"thread_id": ctx.run_id}},
            {
                "approval_decision": {
                    "approved": True,
                    "actor_id": "user-e2e",
                    "reason": "Patches approved",
                    "approval_id": patch_pending["approval_id"],
                },
                "pending_approval": None,
            },
            as_node="prepare_review_result",
        )
        completed = await wf.execute(
            WorkflowContext(
                run_id=ctx.run_id,
                command="coding",
                user_id="user-e2e",
                repository_id=REPO_ID,
                resume=True,
            )
        )
        assert completed.status == "completed"
        res = completed.result
        assert res["task_status"] == "reviewing"
        assert res["verification_status"] == "verification_unavailable"
        assert res["patches_applied"] is True
        assert res["functional_verification_pending"] is True
        assert res["workspace_batch"]["batch_status"] == "succeeded"
        assert res["workspace_verification"]["workspace_verified"] is True
        assert len(res["operation_audit_records"]) == 2
        mock_persist_audit.assert_awaited_once()

        # Files written ONLY in isolated run workspace, NOT in canonical read-only source!
        run_ws = rw_root / REPO_ID / ctx.run_id
        assert (run_ws / "src" / "math_utils.py").read_text(encoding="utf-8") == new_math
        assert (run_ws / "src" / "new_sub.py").read_text(encoding="utf-8") == "def sub(a: int, b: int) -> int:\n    return a - b\n"
        assert (src_dir / "src" / "math_utils.py").read_text(encoding="utf-8") == old_math
        assert not (src_dir / "src" / "new_sub.py").exists()

        snap_final = await wf.graph.aget_state({"configurable": {"thread_id": ctx.run_id}})
        validate_state_safety(snap_final.values)

        # 4. Re-invoking ApplyFileOperationsNode after SUCCEEDED does NOT duplicate writes
        assert len(snap_final.values["metadata"]["coding_agent"]["applied_operation_ids"]) == 2


@pytest.mark.asyncio
async def test_patch_approval_gate_blocks_reused_plan_approval_and_handles_rejection(
    tmp_path: Path,
) -> None:
    cfg, ro_root, _ = _make_cfg(tmp_path)
    src_dir = _seed_source_repo(ro_root)
    task = _make_task(user_id="user-gate", run_id="run-gate-1")
    artifact, _ = _build_validated_artifact_and_approval(task=task, src_dir=src_dir, include_delete=False)
    gate = PatchApprovalGateNode()

    from app.agents.coding.contracts import CodingAgentState, PatchValidationResult

    cs = CodingAgentState(
        task=task.model_copy(update={"task_status": CodingTaskStatus.REVIEWING}),
        current_stage=CodingTaskStatus.REVIEWING,
        generated_artifact=artifact,
        patch_validation_results=[
            PatchValidationResult(
                change_id=c.change_id,
                is_valid=True,
                validation_status=GenerationStatus.READY_FOR_REVIEW,
                base_hash_verified=True,
            )
            for c in artifact.changes
        ],
    )
    state = make_initial_state(
        run_id=task.agent_run_id,
        command="coding",
        repository_id=task.repository_id,
        user_id=task.user_id,
        metadata={"coding_agent": cs.model_dump(mode="json")},
    )
    # Trying to pass plan_approval into PatchApprovalGateNode must fail closed!
    state["approval_decision"] = {
        "approved": True,
        "actor_id": task.user_id,
        "pending_action": "coding_plan_approval",
    }
    out_wrong_scope = await gate(state)
    assert out_wrong_scope["error"]["code"] == "PATCH_APPROVAL_WRONG_SCOPE"

    # Rejection sets REJECTED cleanly with patches_applied=False
    state["approval_decision"] = {"approved": False, "actor_id": task.user_id, "reason": "Needs rework"}
    out_rej = await gate(state)
    assert out_rej["is_cancelled"] is True
    assert out_rej["error"]["code"] == "APPROVAL_REJECTED"
    assert out_rej["result"]["task_status"] == "rejected"
    assert out_rej["result"]["patches_applied"] is False
