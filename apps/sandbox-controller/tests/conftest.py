"""Shared pytest fixtures for Sandbox Controller tests."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from app.core.config import Settings, reset_settings_cache

os.environ.setdefault("INTERNAL_SERVICE_KEY", "test-sandbox-internal-key-123456")


@pytest.fixture(autouse=True)
def _reset_settings() -> None:
    reset_settings_cache()
    yield
    reset_settings_cache()


@pytest.fixture
def temp_workspace_env(tmp_path: Path) -> tuple[Settings, Path, Path]:
    ws_root = tmp_path / "workspaces"
    staging_root = tmp_path / "staging"
    ws_root.mkdir(parents=True)
    staging_root.mkdir(parents=True)
    settings = Settings(
        app_env="test",
        internal_service_key="test-sandbox-internal-key-123456",
        sandbox_workspace_root=str(ws_root),
        sandbox_staging_dir=str(staging_root),
        sandbox_staging_volume="nex_sandbox_staging_test",
    )
    return settings, ws_root, staging_root


def make_docker_info(
    *,
    seccomp: bool = True,
    apparmor: bool = False,
    rootless: bool = False,
) -> dict[str, Any]:
    opts: list[str] = ["cgroupns"]
    if seccomp:
        opts.append("name=seccomp,profile=builtin")
    if apparmor:
        opts.append("apparmor")
    if rootless:
        opts.append("rootless")
    return {
        "ServerVersion": "29.9.3",
        "OSType": "linux",
        "Architecture": "x86_64",
        "CgroupDriver": "cgroupfs",
        "CgroupVersion": "2",
        "SecurityOptions": opts,
    }
