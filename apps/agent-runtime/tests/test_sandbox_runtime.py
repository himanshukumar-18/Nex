"""NEX Agent Runtime — Sandbox Client, Manager, and TestWorkflow Tests (Step 17)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.sandbox.client import SandboxControllerClient
from app.sandbox.contracts import CommandProfile, RuntimeProfile, SandboxOutcome
from app.sandbox.exceptions import SandboxAuthorizationError
from app.sandbox.manager import SandboxRuntimeManager
from app.workflows.context import WorkflowContext
from langgraph.checkpoint.memory import MemorySaver


def _fake_outcome(
    *,
    exec_id: str = "exec-12345678",
    status: str = "succeeded",
    exit_code: int = 0,
    stdout: str = "2 passed",
    cleanup_status: str = "cleaned",
) -> SandboxOutcome:
    return SandboxOutcome(
        execution_id=exec_id,
        run_id="11111111-1111-4111-8111-111111111111",
        user_id="user-1",
        repository_id="22222222-2222-4222-8222-222222222222",
        runtime_profile="python",
        command_profile="pytest",
        argv=["python3", "-m", "pytest"],
        image_ref="nex-sandbox-python:dev",
        workspace_mode="read_only",
        status=status,
        cleanup_status=cleanup_status,
        exit_code=exit_code,
        stdout_excerpt=stdout,
        duration_ms=42.5,
        security_profile={
            "non_root_uid": 10001,
            "cap_drop_all": True,
            "read_only_rootfs": True,
            "network_disabled": True,
        },
    )


@pytest.mark.asyncio
async def test_sandbox_manager_fails_closed_when_backend_denies() -> None:
    controller = MagicMock(spec=SandboxControllerClient)
    controller.start_execution = AsyncMock()

    backend_resp = MagicMock()
    backend_resp.status_code = 200
    backend_resp.content = b'{"allowed": false}'
    backend_resp.json.return_value = {"allowed": False, "reason": "Repository not owned by user."}

    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=backend_resp)

    mgr = SandboxRuntimeManager(controller_client=controller)
    with (
        patch("app.sandbox.manager.get_http_client_instance", AsyncMock(return_value=http_client)),
        patch("app.sandbox.manager.runtime_event_publisher.emit", AsyncMock()),
        pytest.raises(SandboxAuthorizationError),
    ):
        await mgr.run(
            run_id="11111111-1111-4111-8111-111111111111",
            user_id="user-1",
            repository_id="22222222-2222-4222-8222-222222222222",
        )

    controller.start_execution.assert_not_awaited()


@pytest.mark.asyncio
async def test_sandbox_manager_runs_polls_and_persists_records() -> None:
    queued = _fake_outcome(status="running", exit_code=0, cleanup_status="pending")
    finished = _fake_outcome(status="succeeded", exit_code=0, cleanup_status="cleaned")

    controller = MagicMock(spec=SandboxControllerClient)
    controller.start_execution = AsyncMock(return_value=queued)
    controller.get_execution = AsyncMock(return_value=finished)

    auth_resp = MagicMock()
    auth_resp.status_code = 200
    auth_resp.content = b'{"allowed": true}'
    auth_resp.json.return_value = {"allowed": True}

    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=auth_resp)

    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(return_value=True)
    fake_redis.sadd = AsyncMock()
    fake_redis.expire = AsyncMock()
    fake_redis.srem = AsyncMock()

    mgr = SandboxRuntimeManager(controller_client=controller)
    with (
        patch("app.sandbox.manager.get_http_client_instance", AsyncMock(return_value=http_client)),
        patch("app.sandbox.manager.get_redis_client", AsyncMock(return_value=fake_redis)),
        patch("app.sandbox.manager.runtime_event_publisher.emit", AsyncMock()),
    ):
        res = await mgr.run(
            run_id="11111111-1111-4111-8111-111111111111",
            user_id="user-1",
            repository_id="22222222-2222-4222-8222-222222222222",
            runtime_profile=RuntimeProfile.PYTHON,
            command_profile=CommandProfile.PYTEST,
        )

    assert res.status == "succeeded"
    assert res.cleanup_status == "cleaned"
    controller.start_execution.assert_awaited_once()
    controller.get_execution.assert_awaited()


@pytest.mark.asyncio
async def test_sandbox_manager_cancels_remote_container_on_task_cancel() -> None:
    running = _fake_outcome(status="running", cleanup_status="pending")
    cancelled = _fake_outcome(status="cancelled", cleanup_status="cleaned")

    controller = MagicMock(spec=SandboxControllerClient)
    controller.start_execution = AsyncMock(return_value=running)
    controller.get_execution = AsyncMock(return_value=running)
    controller.cancel_execution = AsyncMock(return_value=cancelled)

    auth_resp = MagicMock()
    auth_resp.status_code = 200
    auth_resp.content = b'{"allowed": true}'
    auth_resp.json.return_value = {"allowed": True}

    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=auth_resp)

    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(return_value=True)
    fake_redis.sadd = AsyncMock()
    fake_redis.expire = AsyncMock()
    fake_redis.srem = AsyncMock()

    mgr = SandboxRuntimeManager(controller_client=controller)
    cancel_evt = asyncio.Event()
    cancel_evt.set()

    with (
        patch("app.sandbox.manager.get_http_client_instance", AsyncMock(return_value=http_client)),
        patch("app.sandbox.manager.get_redis_client", AsyncMock(return_value=fake_redis)),
        patch("app.sandbox.manager.runtime_event_publisher.emit", AsyncMock()),
    ):
        res = await mgr.run(
            run_id="11111111-1111-4111-8111-111111111111",
            user_id="user-1",
            repository_id="22222222-2222-4222-8222-222222222222",
            cancellation_event=cancel_evt,
        )

    assert res.status == "cancelled"
    controller.cancel_execution.assert_awaited_once()


@pytest.mark.asyncio
async def test_test_workflow_detects_python_suite_and_runs_in_sandbox(tmp_path: Path) -> None:
    from app.agents.test_workflow import TestWorkflow

    repo_id = "33333333-3333-4333-8333-333333333333"
    repo_dir = tmp_path / repo_id
    repo_dir.mkdir(parents=True)
    (repo_dir / "pytest.ini").write_text("[pytest]\n")
    (repo_dir / "test_demo.py").write_text("def test_demo(): assert True\n")

    fake_res = _fake_outcome(status="succeeded", stdout="1 passed in 0.02s")

    workflow = TestWorkflow(checkpointer=MemorySaver())
    ctx = WorkflowContext(
        run_id="run-sandbox-wf-1",
        command="test",
        task_description="Verify Python unit tests inside isolated sandbox",
        target_path="",
        repository_id=repo_id,
        user_id="user-1",
        config={"_nex_user_id": "user-1"},
    )

    with (
        patch("app.agents.test_workflow.settings.nex_workspace_root", str(tmp_path)),
        patch(
            "app.agents.test_workflow.sandbox_runtime_manager.run",
            AsyncMock(return_value=fake_res),
        ) as mock_run,
    ):
        wf_result = await workflow.execute(ctx)

    assert wf_result.success is True
    assert wf_result.status == "completed"
    assert wf_result.result["report_type"] == "sandbox_test_report"
    assert "<untrusted_sandbox_output" in wf_result.result["stdout_excerpt"]
    mock_run.assert_awaited_once()
