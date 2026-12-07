"""Unit tests for SandboxExecutionManager using a deterministic fake Docker client."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import pytest
from app.core.config import Settings
from app.engine.contracts import CleanupStatus, SandboxExecutionRequest, SandboxStatus
from app.engine.docker_client import decode_docker_multiplexed_logs
from app.engine.manager import SandboxExecutionManager

from tests.conftest import make_docker_info


def _frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


class FakeDockerEngineClient:
    def __init__(self, *, exit_code: int = 0, sleep_wait: float = 0.0, oom: bool = False) -> None:
        self.exit_code = exit_code
        self.sleep_wait = sleep_wait
        self.oom = oom
        self.created_specs: list[dict[str, Any]] = []
        self.removed_ids: list[str] = []
        self.killed_ids: list[str] = []
        self.managed_containers: list[dict[str, Any]] = []

    async def get_info(self) -> dict[str, Any]:
        return make_docker_info(seccomp=True, apparmor=False, rootless=False)

    async def image_exists(self, image_ref: str) -> bool:
        return True

    async def inspect_image(self, image_ref: str) -> dict[str, Any]:
        return {"RepoDigests": [image_ref]}

    async def create_container(self, name: str, spec: dict[str, Any]) -> str:
        self.created_specs.append(spec)
        return "c1234567890abcdef"

    async def start_container(self, container_id: str) -> None:
        return None

    async def wait_container(self, container_id: str, *, timeout_seconds: float) -> dict[str, Any]:
        if self.sleep_wait > 0:
            await asyncio.sleep(self.sleep_wait)
        return {"StatusCode": self.exit_code}

    async def inspect_container(self, container_id: str) -> dict[str, Any]:
        return {"State": {"OOMKilled": self.oom}}

    async def fetch_logs(self, container_id: str, *, max_stream_bytes: int):
        raw = _frame(1, b"1 passed in 0.01s token=sk-secretvalue123456789\n") + _frame(2, b"warn\n")
        return decode_docker_multiplexed_logs(raw, max_stream_bytes=max_stream_bytes)

    async def kill_container(self, container_id: str, signal: str = "SIGKILL") -> None:
        self.killed_ids.append(container_id)

    async def remove_container(self, container_id: str) -> None:
        self.removed_ids.append(container_id)

    async def list_managed_containers(self) -> list[dict[str, Any]]:
        return list(self.managed_containers)

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_manager_executes_scrubs_secrets_and_cleans_up(
    temp_workspace_env: tuple[Settings, Path, Path],
) -> None:
    settings, ws_root, staging_root = temp_workspace_env
    repo_uuid = "11111111-1111-4111-8111-111111111111"
    (ws_root / repo_uuid).mkdir()
    (ws_root / repo_uuid / "test_sample.py").write_text("def test_pass(): assert 1 == 1\n")

    fake_docker = FakeDockerEngineClient(exit_code=0)
    mgr = SandboxExecutionManager(settings, fake_docker)  # type: ignore[arg-type]

    req = SandboxExecutionRequest(
        execution_id="exec-unit-1",
        run_id="run-1",
        user_id="user-1",
        repository_id=repo_uuid,
    )
    res = await mgr.submit_execution(req)
    assert res.status == SandboxStatus.SUCCEEDED
    assert res.cleanup_status == CleanupStatus.CLEANED
    assert res.exit_code == 0
    assert "sk-secretvalue" not in res.stdout_excerpt
    assert "[REDACTED]" in res.stdout_excerpt
    assert fake_docker.removed_ids == ["c1234567890abcdef"]
    assert not (staging_root / "exec-unit-1").exists()


@pytest.mark.asyncio
async def test_manager_enforces_timeout_kill_and_cleanup(
    temp_workspace_env: tuple[Settings, Path, Path],
) -> None:
    settings, ws_root, staging_root = temp_workspace_env
    repo_uuid = "11111111-1111-4111-8111-111111111111"
    (ws_root / repo_uuid).mkdir()
    (ws_root / repo_uuid / "test_slow.py").write_text("import time; time.sleep(10)\n")

    fake_docker = FakeDockerEngineClient(exit_code=137, sleep_wait=5.0)
    mgr = SandboxExecutionManager(settings, fake_docker)  # type: ignore[arg-type]

    req = SandboxExecutionRequest(
        execution_id="exec-timeout-1",
        run_id="run-1",
        user_id="user-1",
        repository_id=repo_uuid,
        timeout_seconds=1,
    )
    res = await mgr.submit_execution(req)
    assert res.status == SandboxStatus.TIMED_OUT
    assert res.timed_out is True
    assert res.cleanup_status == CleanupStatus.CLEANED
    assert "c1234567890abcdef" in fake_docker.killed_ids
    assert "c1234567890abcdef" in fake_docker.removed_ids
    assert not (staging_root / "exec-timeout-1").exists()


@pytest.mark.asyncio
async def test_reconcile_removes_orphan_containers_and_staging_dirs(
    temp_workspace_env: tuple[Settings, Path, Path],
) -> None:
    settings, _, staging_root = temp_workspace_env
    orphan_dir = staging_root / "exec-orphan-old"
    orphan_dir.mkdir()
    (orphan_dir / "file.txt").write_text("stale")

    fake_docker = FakeDockerEngineClient()
    fake_docker.managed_containers = [
        {
            "Id": "orphan-dead-1",
            "State": "exited",
            "Created": 1000.0,
            "Labels": {"nex.managed": "true", "nex.execution_id": "exec-orphan-old"},
        },
    ]
    mgr = SandboxExecutionManager(settings, fake_docker)  # type: ignore[arg-type]
    report = await mgr.reconcile_orphans()

    assert report.removed_orphan_containers == 1
    assert report.removed_staging_dirs == 1
    assert "orphan-dead-1" in fake_docker.removed_ids
    assert not orphan_dir.exists()
