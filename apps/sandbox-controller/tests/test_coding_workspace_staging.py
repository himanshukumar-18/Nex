"""Step 18.6 — Coding Workspace to Sandbox Clean-Room Staging Tests."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from app.core.config import Settings
from app.engine.contracts import (
    SandboxExecutionRequest,
    WorkspaceMode,
    WorkspaceSource,
)
from app.engine.policy import SandboxPolicyError
from app.engine.workspace_staging import cleanup_staged_workspace, stage_clean_workspace
from pydantic import ValidationError


def _seed_coding_workspace(
    coding_root: Path,
    *,
    repo_uuid: str,
    run_id: str,
    user_id: str,
    write_meta: bool = True,
) -> Path:
    run_dir = coding_root / repo_uuid / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (run_dir / "tests").mkdir(exist_ok=True)
    (run_dir / "tests" / "test_app.py").write_text(
        "from app import add\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    (run_dir / ".env").write_text("SECRET_KEY=top-secret\n", encoding="utf-8")
    (run_dir / ".git").mkdir(exist_ok=True)
    (run_dir / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (run_dir / ".nex-meta").mkdir(exist_ok=True)
    (run_dir / ".nex-meta" / "internal.json").write_text("{}", encoding="utf-8")

    if write_meta:
        meta_dir = coding_root / ".meta" / repo_uuid
        meta_dir.mkdir(parents=True, exist_ok=True)
        (meta_dir / f"{run_id}.json").write_text(
            json.dumps(
                {
                    "repository_id": repo_uuid,
                    "user_id": user_id,
                    "agent_run_id": run_id,
                    "task_id": "task-1",
                }
            ),
            encoding="utf-8",
        )
    return run_dir


def test_coding_workspace_staging_succeeds_and_strips_secrets(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    coding_root = tmp_path / "coding-workspaces"
    staging_root = tmp_path / "staging"
    ws_root.mkdir()
    coding_root.mkdir()
    staging_root.mkdir()

    settings = Settings(
        sandbox_workspace_root=str(ws_root),
        sandbox_coding_workspace_root=str(coding_root),
        sandbox_staging_dir=str(staging_root),
    )
    repo_uuid = "11111111-1111-4111-8111-111111111111"
    run_id = "run-coding-186"
    _seed_coding_workspace(coding_root, repo_uuid=repo_uuid, run_id=run_id, user_id="user-1")

    staged = stage_clean_workspace(
        execution_id="exec-coding-1",
        repository_id=repo_uuid,
        target_path="",
        workspace_mode=WorkspaceMode.READ_ONLY,
        settings=settings,
        user_id="user-1",
        workspace_source=WorkspaceSource.CODING_WORKSPACE,
        coding_run_id=run_id,
    )

    assert staged.staged_files == 2
    assert staged.mount_spec["ReadOnly"] is True
    assert (staging_root / "exec-coding-1" / "app.py").exists()
    assert (staging_root / "exec-coding-1" / "tests" / "test_app.py").exists()
    assert not (staging_root / "exec-coding-1" / ".env").exists()
    assert not (staging_root / "exec-coding-1" / ".git").exists()
    assert not (staging_root / "exec-coding-1" / ".nex-meta").exists()
    assert cleanup_staged_workspace("exec-coding-1", settings=settings) is True


def test_coding_workspace_staging_rejects_cross_user_or_missing_meta(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    coding_root = tmp_path / "coding-workspaces"
    staging_root = tmp_path / "staging"
    ws_root.mkdir()
    coding_root.mkdir()
    staging_root.mkdir()
    settings = Settings(
        sandbox_workspace_root=str(ws_root),
        sandbox_coding_workspace_root=str(coding_root),
        sandbox_staging_dir=str(staging_root),
    )
    repo_uuid = "22222222-2222-4222-8222-222222222222"
    run_id = "run-coding-owner"
    _seed_coding_workspace(coding_root, repo_uuid=repo_uuid, run_id=run_id, user_id="user-alice")

    with pytest.raises(SandboxPolicyError) as exc:
        stage_clean_workspace(
            execution_id="exec-cross-user",
            repository_id=repo_uuid,
            target_path="",
            workspace_mode=WorkspaceMode.READ_ONLY,
            settings=settings,
            user_id="user-bob",
            workspace_source=WorkspaceSource.CODING_WORKSPACE,
            coding_run_id=run_id,
        )
    assert exc.value.code == "SANDBOX_WORKSPACE_UNAUTHORIZED"

    # Missing metadata fails closed too
    run_id_nometa = "run-coding-nometa"
    _seed_coding_workspace(
        coding_root,
        repo_uuid=repo_uuid,
        run_id=run_id_nometa,
        user_id="user-alice",
        write_meta=False,
    )
    with pytest.raises(SandboxPolicyError) as exc2:
        stage_clean_workspace(
            execution_id="exec-no-meta",
            repository_id=repo_uuid,
            target_path="",
            workspace_mode=WorkspaceMode.READ_ONLY,
            settings=settings,
            user_id="user-alice",
            workspace_source=WorkspaceSource.CODING_WORKSPACE,
            coding_run_id=run_id_nometa,
        )
    assert exc2.value.code == "SANDBOX_WORKSPACE_UNAUTHORIZED"


def test_coding_workspace_staging_rejects_symlink_and_rw_mode(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspaces"
    coding_root = tmp_path / "coding-workspaces"
    staging_root = tmp_path / "staging"
    outside = tmp_path / "outside"
    ws_root.mkdir()
    coding_root.mkdir()
    staging_root.mkdir()
    outside.mkdir()
    settings = Settings(
        sandbox_workspace_root=str(ws_root),
        sandbox_coding_workspace_root=str(coding_root),
        sandbox_staging_dir=str(staging_root),
    )
    repo_uuid = "33333333-3333-4333-8333-333333333333"
    run_id = "run-sym-1"
    meta_dir = coding_root / ".meta" / repo_uuid
    meta_dir.mkdir(parents=True)
    (meta_dir / f"{run_id}.json").write_text(
        json.dumps({"repository_id": repo_uuid, "user_id": "u1", "agent_run_id": run_id}),
        encoding="utf-8",
    )
    (coding_root / repo_uuid).mkdir(parents=True)
    os.symlink(outside, coding_root / repo_uuid / run_id)

    with pytest.raises(SandboxPolicyError) as exc:
        stage_clean_workspace(
            execution_id="exec-sym-run",
            repository_id=repo_uuid,
            target_path="",
            workspace_mode=WorkspaceMode.READ_ONLY,
            settings=settings,
            user_id="u1",
            workspace_source=WorkspaceSource.CODING_WORKSPACE,
            coding_run_id=run_id,
        )
    assert exc.value.code == "SANDBOX_SYMLINK_VIOLATION"

    with pytest.raises(SandboxPolicyError) as exc_rw:
        stage_clean_workspace(
            execution_id="exec-rw-deny",
            repository_id=repo_uuid,
            target_path="",
            workspace_mode=WorkspaceMode.ISOLATED_RW,
            settings=settings,
            user_id="u1",
            workspace_source=WorkspaceSource.CODING_WORKSPACE,
            coding_run_id=run_id,
        )
    assert exc_rw.value.code == "SANDBOX_POLICY_VIOLATION"


def test_sandbox_execution_request_enforces_coding_workspace_contract() -> None:
    with pytest.raises(ValidationError):
        SandboxExecutionRequest(
            run_id="run-1",
            user_id="user-1",
            repository_id="11111111-1111-4111-8111-111111111111",
            workspace_source=WorkspaceSource.CODING_WORKSPACE,
            coding_run_id="run-other",
        )
    with pytest.raises(ValidationError):
        SandboxExecutionRequest(
            run_id="run-1",
            user_id="user-1",
            repository_id="11111111-1111-4111-8111-111111111111",
            workspace_source=WorkspaceSource.CODING_WORKSPACE,
            coding_run_id="run-1",
            workspace_mode=WorkspaceMode.ISOLATED_RW,
        )
