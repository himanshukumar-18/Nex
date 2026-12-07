"""Clean-room workspace staging security & isolation tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from app.core.config import Settings
from app.engine.contracts import WorkspaceMode
from app.engine.policy import SandboxPolicyError
from app.engine.workspace_staging import cleanup_staged_workspace, stage_clean_workspace


def test_staging_excludes_secrets_git_and_symlinks(
    temp_workspace_env: tuple[Settings, Path, Path],
) -> None:
    settings, ws_root, staging_root = temp_workspace_env
    repo_uuid = "11111111-1111-4111-8111-111111111111"
    repo_dir = ws_root / repo_uuid
    repo_dir.mkdir(parents=True)

    # Safe files
    (repo_dir / "app.py").write_text("print('ok')\n")
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_ok.py").write_text("def test_ok(): assert True\n")

    # Secrets & excluded artifacts that must NEVER enter sandbox staging
    (repo_dir / ".env").write_text("API_KEY=super-secret\n")
    (repo_dir / ".env.production").write_text("DB_PASS=secret\n")
    (repo_dir / ".git").mkdir()
    (repo_dir / ".git" / "config").write_text("[core]\ntoken = secret\n")
    (repo_dir / "private.key").write_text("-----BEGIN RSA PRIVATE KEY-----\n")
    (repo_dir / "secrets").mkdir()
    (repo_dir / "secrets" / "cred.txt").write_text("leaked")
    os.symlink("/etc/passwd", repo_dir / "escape_link.txt")

    staged = stage_clean_workspace(
        execution_id="exec-stage-1",
        repository_id=repo_uuid,
        target_path="",
        workspace_mode=WorkspaceMode.READ_ONLY,
        settings=settings,
    )

    assert staged.staged_files == 2
    assert staged.skipped_files >= 4
    assert (staging_root / "exec-stage-1" / "app.py").exists()
    assert (staging_root / "exec-stage-1" / "tests" / "test_ok.py").exists()
    assert not (staging_root / "exec-stage-1" / ".env").exists()
    assert not (staging_root / "exec-stage-1" / ".env.production").exists()
    assert not (staging_root / "exec-stage-1" / ".git").exists()
    assert not (staging_root / "exec-stage-1" / "private.key").exists()
    assert not (staging_root / "exec-stage-1" / "secrets").exists()
    assert not (staging_root / "exec-stage-1" / "escape_link.txt").exists()
    assert staged.mount_spec["ReadOnly"] is True
    assert staged.mount_spec["VolumeOptions"]["Subpath"] == "exec-stage-1"

    assert cleanup_staged_workspace("exec-stage-1", settings=settings) is True
    assert not (staging_root / "exec-stage-1").exists()


def test_staging_rejects_symlink_workspace_root_and_traversal(
    temp_workspace_env: tuple[Settings, Path, Path],
    tmp_path: Path,
) -> None:
    settings, ws_root, _ = temp_workspace_env
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "pwn.py").write_text("print('pwn')")

    repo_uuid = "22222222-2222-4222-8222-222222222222"
    os.symlink(outside, ws_root / repo_uuid)

    with pytest.raises(SandboxPolicyError) as exc:
        stage_clean_workspace(
            execution_id="exec-sym-escape",
            repository_id=repo_uuid,
            target_path="",
            workspace_mode=WorkspaceMode.READ_ONLY,
            settings=settings,
        )
    assert exc.value.code == "SANDBOX_SYMLINK_VIOLATION"


def test_staging_enforces_file_size_and_count_quotas(
    temp_workspace_env: tuple[Settings, Path, Path],
) -> None:
    settings, ws_root, _ = temp_workspace_env
    repo_uuid = "33333333-3333-4333-8333-333333333333"
    repo_dir = ws_root / repo_uuid
    repo_dir.mkdir(parents=True)
    (repo_dir / "huge.txt").write_bytes(b"a" * (settings.sandbox_max_file_bytes + 10))

    with pytest.raises(SandboxPolicyError) as exc:
        stage_clean_workspace(
            execution_id="exec-quota-1",
            repository_id=repo_uuid,
            target_path="",
            workspace_mode=WorkspaceMode.READ_ONLY,
            settings=settings,
        )
    assert exc.value.code == "SANDBOX_FILE_TOO_LARGE"
