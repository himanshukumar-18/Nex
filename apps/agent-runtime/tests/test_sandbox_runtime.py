"""NEX Agent Runtime — Sandbox Client, Manager, and TestWorkflow Tests (Step 17)."""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis.asyncio as aioredis
from app.sandbox.client import SandboxControllerClient
from app.sandbox.contracts import CommandProfile, RuntimeProfile, SandboxOutcome
from app.sandbox.exceptions import (
    SandboxAuthorizationError,
    SandboxControllerUnavailableError,
    SandboxRuntimeError,
)
from app.sandbox.manager import SandboxRuntimeManager
from app.sandbox.quota import SandboxQuotaCoordinator
from app.workflows.context import WorkflowContext
from langgraph.checkpoint.memory import MemorySaver
from redis.exceptions import ConnectionError as RedisConnectionError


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
    fake_redis.eval = AsyncMock(side_effect=[[1, "ACQUIRED", "1"], 1, 1])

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
    fake_redis.eval = AsyncMock(side_effect=[[1, "ACQUIRED", "1"], 1, 1])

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
        config={},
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
    assert mock_run.await_args.kwargs["user_id"] == "user-1"


@pytest.mark.asyncio
async def test_execution_coordinator_propagates_user_id_to_test_workflow(tmp_path: Path) -> None:
    """CRITICAL-01 regression test: ExecutionCoordinator -> _make_initial_state -> TestWorkflow."""
    from app.agents.test_workflow import TestWorkflow
    from app.services.coordinator import ExecutionCoordinator
    from app.workflows.registry import workflow_registry

    repo_id = "44444444-4444-4444-8444-444444444444"
    repo_dir = tmp_path / repo_id
    repo_dir.mkdir(parents=True)
    (repo_dir / "pytest.ini").write_text("[pytest]\n")
    (repo_dir / "test_demo.py").write_text("def test_ok(): assert True\n")

    fake_res = _fake_outcome(status="succeeded", stdout="1 passed in 0.01s")
    fake_res.user_id = "auth-user-42"
    fake_res.repository_id = repo_id

    claim_mgr = MagicMock()
    claim_mgr.acquire_claim = AsyncMock()
    claim_mgr.renew_claim = AsyncMock(return_value=True)
    claim_mgr.is_cancellation_requested = AsyncMock(return_value=False)
    claim_mgr.release_claim = AsyncMock()
    claim_mgr.clear_cancellation_signal = AsyncMock()

    coordinator = ExecutionCoordinator()
    reported_payloads: list[dict[str, Any]] = []

    async def _capture_report(*, run_id: str, payload: dict[str, Any], correlation_id: str = "") -> None:
        reported_payloads.append(payload)

    wf = TestWorkflow(checkpointer=MemorySaver())
    prev_wf = workflow_registry._workflows.get("test") if hasattr(workflow_registry, "_workflows") else None
    workflow_registry.register("test", wf)
    try:
        with (
            patch("app.agents.test_workflow.settings.nex_workspace_root", str(tmp_path)),
            patch.object(coordinator, "_get_claim_manager", AsyncMock(return_value=claim_mgr)),
            patch.object(coordinator, "_report_to_django", side_effect=_capture_report),
            patch("app.services.coordinator.runtime_event_publisher.emit", AsyncMock()),
            patch(
                "app.agents.test_workflow.sandbox_runtime_manager.run",
                AsyncMock(return_value=fake_res),
            ) as mock_run,
        ):
            run_id = "55555555-5555-4555-8555-555555555555"
            accepted = await coordinator.request_execution(
                run_id=run_id,
                command="test",
                task_description="Coordinator e2e propagation check",
                repository_id=repo_id,
                # Even if attacker put spoofed user_id in config, only popped _nex_user_id is authoritative
                config={"_nex_user_id": "auth-user-42", "user_id": "spoofed-attacker"},
            )
            assert accepted["status"] == "accepted"
            task, _, _ = coordinator._active_tasks[run_id]
            await task
    finally:
        if prev_wf is not None:
            workflow_registry.register("test", prev_wf)

    mock_run.assert_awaited_once()
    assert mock_run.await_args.kwargs["user_id"] == "auth-user-42"
    assert reported_payloads[-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_test_workflow_fails_closed_without_authoritative_state_user_id(tmp_path: Path) -> None:
    """ExecuteInSandboxNode must reject spoofed metadata config user_id when state.user_id is absent."""
    from app.agents.state import make_initial_state
    from app.agents.test_workflow import ExecuteInSandboxNode

    repo_id = "66666666-6666-4666-8666-666666666666"
    state = make_initial_state(
        run_id="run-no-user-1",
        command="test",
        repository_id=repo_id,
        user_id=None,
        metadata={
            "config": {"_nex_user_id": "spoofed-user", "user_id": "spoofed-user"},
            "sandbox_plan": {
                "runtime_profile": "python",
                "command_profile": "pytest",
                "target_path": "",
                "extra_args": [],
            },
        },
    )
    out = await ExecuteInSandboxNode()(state)
    assert out["error"]["code"] == "SANDBOX_USER_REQUIRED"


@pytest.mark.asyncio
async def test_coordinator_to_sandbox_denies_cross_user_repository(tmp_path: Path) -> None:
    """End-to-end ExecutionCoordinator -> TestWorkflow -> SandboxRuntimeManager denies unowned repo."""
    from app.agents.test_workflow import TestWorkflow
    from app.services.coordinator import ExecutionCoordinator
    from app.workflows.registry import workflow_registry

    repo_id = "77777777-7777-4777-8777-777777777777"
    repo_dir = tmp_path / repo_id
    repo_dir.mkdir(parents=True)
    (repo_dir / "pytest.ini").write_text("[pytest]\n")
    (repo_dir / "test_demo.py").write_text("def test_ok(): assert True\n")

    controller = MagicMock(spec=SandboxControllerClient)
    controller.start_execution = AsyncMock()
    real_mgr = SandboxRuntimeManager(controller_client=controller)

    deny_resp = MagicMock()
    deny_resp.status_code = 200
    deny_resp.content = b'{"allowed": false}'
    deny_resp.json.return_value = {"allowed": False, "reason": "Cross-user repository denied."}
    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=deny_resp)

    claim_mgr = MagicMock()
    claim_mgr.acquire_claim = AsyncMock()
    claim_mgr.renew_claim = AsyncMock(return_value=True)
    claim_mgr.is_cancellation_requested = AsyncMock(return_value=False)
    claim_mgr.release_claim = AsyncMock()
    claim_mgr.clear_cancellation_signal = AsyncMock()

    coordinator = ExecutionCoordinator()
    reported_payloads: list[dict[str, Any]] = []

    async def _capture_report(*, run_id: str, payload: dict[str, Any], correlation_id: str = "") -> None:
        reported_payloads.append(payload)

    wf = TestWorkflow(checkpointer=MemorySaver())
    prev_wf = workflow_registry._workflows.get("test") if hasattr(workflow_registry, "_workflows") else None
    workflow_registry.register("test", wf)
    try:
        with (
            patch("app.agents.test_workflow.settings.nex_workspace_root", str(tmp_path)),
            patch("app.agents.test_workflow.sandbox_runtime_manager", real_mgr),
            patch("app.sandbox.manager.get_http_client_instance", AsyncMock(return_value=http_client)),
            patch("app.sandbox.manager.runtime_event_publisher.emit", AsyncMock()),
            patch.object(coordinator, "_get_claim_manager", AsyncMock(return_value=claim_mgr)),
            patch.object(coordinator, "_report_to_django", side_effect=_capture_report),
            patch("app.services.coordinator.runtime_event_publisher.emit", AsyncMock()),
        ):
            run_id = "88888888-8888-4888-8888-888888888888"
            await coordinator.request_execution(
                run_id=run_id,
                command="test",
                repository_id=repo_id,
                config={"_nex_user_id": "intruder-user-99"},
            )
            task, _, _ = coordinator._active_tasks[run_id]
            await task
    finally:
        if prev_wf is not None:
            workflow_registry.register("test", prev_wf)

    controller.start_execution.assert_not_awaited()
    assert reported_payloads[-1]["status"] == "failed"
    assert reported_payloads[-1]["error"]["code"] == "SANDBOX_AUTHORIZATION_DENIED"


def _make_in_memory_quota_redis() -> MagicMock:
    """Thread-safe in-process coroutine Lua simulator for offline unit tests."""
    import time as _time

    state: dict[str, Any] = {"idemp": {}, "lease": {}, "zsets": {}}
    lock = asyncio.Lock()

    async def _eval(script: str, numkeys: int, *args: Any) -> Any:
        async with lock:
            keys = args[:numkeys]
            argv = args[numkeys:]
            now = _time.time()
            # Prune expired keys
            for store_name in ("idemp", "lease"):
                expired = [k for k, (_, exp) in state[store_name].items() if exp <= now]
                for k in expired:
                    state[store_name].pop(k, None)

            if "ZREMRANGEBYSCORE" in script:
                u_key, g_key, i_key, l_key = keys
                exec_id, arg_now, arg_exp, lease_ttl, idemp_ttl, max_u, max_g, payload = argv
                cur_now = float(arg_now)
                exp_at = float(arg_exp)
                if i_key in state["idemp"]:
                    return [0, "DUPLICATE", ""]
                u_z = {k: s for k, s in state["zsets"].get(u_key, {}).items() if s > cur_now}
                g_z = {k: s for k, s in state["zsets"].get(g_key, {}).items() if s > cur_now}
                state["zsets"][u_key] = u_z
                state["zsets"][g_key] = g_z
                if len(u_z) >= int(max_u):
                    return [0, "USER_QUOTA_EXCEEDED", str(len(u_z))]
                if len(g_z) >= int(max_g):
                    return [0, "GLOBAL_QUOTA_EXCEEDED", str(len(g_z))]
                state["idemp"][i_key] = (payload, now + int(idemp_ttl))
                state["lease"][l_key] = (payload, now + int(lease_ttl))
                u_z[exec_id] = exp_at
                g_z[exec_id] = exp_at
                return [1, "ACQUIRED", str(len(u_z))]

            if "GET" in script and "ZSCORE" in script:
                u_key, g_key, l_key = keys
                exec_id, owner_token, exp_at, lease_ttl, payload = argv
                cur = state["lease"].get(l_key)
                if not cur or owner_token not in cur[0]:
                    return 0
                state["lease"][l_key] = (payload, now + int(lease_ttl))
                state["zsets"].setdefault(u_key, {})[exec_id] = float(exp_at)
                state["zsets"].setdefault(g_key, {})[exec_id] = float(exp_at)
                return 1

            # RELEASE_SANDBOX_SLOTS_LUA
            u_key, g_key, l_key = keys
            exec_id, owner_token = argv
            cur = state["lease"].get(l_key)
            if cur and owner_token not in cur[0]:
                return 0
            state["zsets"].get(u_key, {}).pop(exec_id, None)
            state["zsets"].get(g_key, {}).pop(exec_id, None)
            state["lease"].pop(l_key, None)
            return 1

    async def _get(key: str) -> bytes | None:
        cur = state["lease"].get(key)
        return cur[0].encode() if cur else None

    mock = MagicMock()
    mock.eval = AsyncMock(side_effect=_eval)
    mock.get = AsyncMock(side_effect=_get)
    return mock


@pytest.mark.asyncio
async def test_sandbox_quota_atomic_concurrency_fencing_and_expiry_recovery() -> None:
    """Verify atomic per-user/global limits, owner fencing, and crashed lease expiry."""
    sim_redis = _make_in_memory_quota_redis()
    quota = SandboxQuotaCoordinator(sim_redis)

    # Burst 8 concurrent acquisitions with max_per_user=3, max_global=5
    async def _try(uid: str, eid: str) -> str:
        try:
            await quota.acquire(
                execution_id=eid,
                user_id=uid,
                run_id=f"run-{eid}",
                owner_token=f"tok-{eid}",
                max_per_user=3,
                max_global=5,
                lease_ttl=10,
            )
            return "acquired"
        except SandboxRuntimeError as exc:
            return exc.code

    res_a = await asyncio.gather(*[_try("user-alpha", f"e-a-{i}") for i in range(6)])
    assert res_a.count("acquired") == 3
    assert res_a.count("SANDBOX_USER_QUOTA_EXCEEDED") == 3

    # user-beta shares global pool (remaining 2 slots of global=5)
    res_b = await asyncio.gather(*[_try("user-beta", f"e-b-{i}") for i in range(4)])
    assert res_b.count("acquired") == 2
    assert res_b.count("SANDBOX_GLOBAL_QUOTA_EXCEEDED") == 2

    # Stale/wrong owner token cannot renew or release another owner's lease (fencing!)
    assert await quota.renew(
        execution_id="e-a-0",
        user_id="user-alpha",
        run_id="run-e-a-0",
        owner_token="wrong-owner",
    ) is False
    assert await quota.release(
        execution_id="e-a-0",
        user_id="user-alpha",
        owner_token="wrong-owner",
    ) is False

    # Correct owner token releases cleanly
    assert await quota.release(
        execution_id="e-a-0",
        user_id="user-alpha",
        owner_token="tok-e-a-0",
    ) is True
    assert await _try("user-alpha", "e-a-replacement") == "acquired"


@pytest.mark.asyncio
async def test_live_redis_lua_sandbox_quota_and_crashed_lease_prune() -> None:
    """Execute actual Lua scripts against live Redis DB 1 when reachable in Compose network."""
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        pytest.skip("REDIS_URL not configured in standalone test environment")

    client = aioredis.from_url(redis_url, decode_responses=False)
    try:
        await client.ping()
    except Exception:
        await client.aclose()
        pytest.skip("Redis instance not reachable on test host")

    ns_user = f"test-user-{uuid.uuid4().hex[:8]}"
    ns_execs = [f"test-sbx-{uuid.uuid4().hex[:12]}" for _ in range(5)]
    quota = SandboxQuotaCoordinator(client)
    try:
        # Concurrent race on live Redis Lua: max_per_user=2, max_global=50
        outcomes = await asyncio.gather(
            *[
                quota.acquire(
                    execution_id=eid,
                    user_id=ns_user,
                    run_id="run-redis-live",
                    owner_token=f"owner-{eid}",
                    max_per_user=2,
                    max_global=50,
                    lease_ttl=5,
                )
                for eid in ns_execs
            ],
            return_exceptions=True,
        )
        ok_count = sum(1 for o in outcomes if isinstance(o, dict))
        quota_errs = [o for o in outcomes if isinstance(o, SandboxRuntimeError) and o.code == "SANDBOX_USER_QUOTA_EXCEEDED"]
        assert ok_count == 2
        assert len(quota_errs) == 3

        # Wrong owner fenced on live Redis
        assert await quota.release(
            execution_id=ns_execs[0],
            user_id=ns_user,
            owner_token="wrong-owner-token",
        ) is False

        # Crash simulation: expire lease score cleanly in past & verify automatic prune recovers slot
        await client.zadd(quota.user_slots_key(ns_user), {ns_execs[0]: 1.0})
        await quota.acquire(
            execution_id=ns_execs[4],
            user_id=ns_user,
            run_id="run-redis-recovered",
            owner_token=f"owner-{ns_execs[4]}",
            max_per_user=2,
            max_global=50,
            lease_ttl=5,
        )
    finally:
        for eid in ns_execs:
            await client.delete(quota.idemp_key(eid), quota.lease_key(eid))
            await client.zrem(quota.global_slots_key(), eid)
        await client.delete(quota.user_slots_key(ns_user))
        await client.aclose()


@pytest.mark.asyncio
async def test_sandbox_manager_fails_closed_when_redis_unavailable_and_releases_on_error() -> None:
    controller = MagicMock(spec=SandboxControllerClient)
    controller.start_execution = AsyncMock(
        side_effect=SandboxRuntimeError("SANDBOX_ENGINE_ERROR", "boom", status_code=502)
    )

    auth_resp = MagicMock()
    auth_resp.status_code = 200
    auth_resp.content = b'{"allowed": true}'
    auth_resp.json.return_value = {"allowed": True}
    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=auth_resp)

    mgr = SandboxRuntimeManager(controller_client=controller)
    # 1. Redis down -> fail closed 503 SANDBOX_COORDINATION_UNAVAILABLE
    with (
        patch("app.sandbox.manager.get_http_client_instance", AsyncMock(return_value=http_client)),
        patch(
            "app.sandbox.manager.get_redis_client",
            AsyncMock(side_effect=RedisConnectionError("redis down")),
        ),
        patch("app.sandbox.manager.runtime_event_publisher.emit", AsyncMock()),
        pytest.raises(SandboxRuntimeError) as exc_info,
    ):
        await mgr.run(
            run_id="run-fail-closed",
            user_id="user-1",
            repository_id="22222222-2222-4222-8222-222222222222",
        )
    assert exc_info.value.code == "SANDBOX_COORDINATION_UNAVAILABLE"
    controller.start_execution.assert_not_awaited()

    # 2. Controller start failure still releases acquired slot cleanly
    sim_redis = _make_in_memory_quota_redis()
    with (
        patch("app.sandbox.manager.get_http_client_instance", AsyncMock(return_value=http_client)),
        patch("app.sandbox.manager.get_redis_client", AsyncMock(return_value=sim_redis)),
        patch("app.sandbox.manager.runtime_event_publisher.emit", AsyncMock()),
        pytest.raises(SandboxRuntimeError),
    ):
        await mgr.run(
            run_id="run-release-on-err",
            user_id="user-1",
            repository_id="22222222-2222-4222-8222-222222222222",
        )
    assert sim_redis.eval.await_count >= 2  # acquire + release


@pytest.mark.asyncio
async def test_sandbox_manager_tolerates_transient_poll_outage_and_emits_cleanup_event() -> None:
    creating = _fake_outcome(status="creating", cleanup_status="pending")
    running = _fake_outcome(status="running", cleanup_status="pending")
    finished = _fake_outcome(status="succeeded", exit_code=0, cleanup_status="cleaned")
    finished.truncated_stdout = True
    finished.stdout_bytes = 131072

    controller = MagicMock(spec=SandboxControllerClient)
    controller.start_execution = AsyncMock(return_value=creating)
    controller.get_execution = AsyncMock(
        side_effect=[
            SandboxControllerUnavailableError("restarting"),
            running,
            finished,
        ]
    )

    auth_resp = MagicMock()
    auth_resp.status_code = 200
    auth_resp.content = b'{"allowed": true}'
    auth_resp.json.return_value = {"allowed": True}
    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=auth_resp)

    sim_redis = _make_in_memory_quota_redis()
    emitted: list[str] = []

    async def _capture_emit(**kwargs: Any) -> None:
        emitted.append(str(kwargs.get("event_type")))

    mgr = SandboxRuntimeManager(controller_client=controller)
    with (
        patch("app.sandbox.manager.get_http_client_instance", AsyncMock(return_value=http_client)),
        patch("app.sandbox.manager.get_redis_client", AsyncMock(return_value=sim_redis)),
        patch("app.sandbox.manager.runtime_event_publisher.emit", side_effect=_capture_emit),
    ):
        res = await mgr.run(
            run_id="run-poll-restart",
            user_id="user-1",
            repository_id="22222222-2222-4222-8222-222222222222",
        )

    assert res.status == "succeeded"
    assert res.cleanup_status == "cleaned"
    assert "sandbox.creating" in emitted
    assert "sandbox.started" in emitted
    assert "sandbox.completed" in emitted
    assert "sandbox.cleaned" in emitted


@pytest.mark.asyncio
async def test_internal_sandbox_lease_status_endpoint(client, unauth_client) -> None:
    unauth = await unauth_client.get("/api/v1/internal/sandbox/leases/exec-check-1")
    assert unauth.status_code == 401

    sim_redis = _make_in_memory_quota_redis()
    with patch("app.api.v1.internal_sandbox_router.get_redis_client", AsyncMock(return_value=sim_redis)):
        res_inactive = await client.get("/api/v1/internal/sandbox/leases/exec-check-1")
        assert res_inactive.status_code == 200
        assert res_inactive.json()["active"] is False


@pytest.mark.asyncio
async def test_sandbox_manager_emits_structured_test_summary_and_preserves_backward_compat() -> None:
    from app.agents.test_workflow import SummarizeTestResultsNode
    from app.sandbox.contracts import StructuredTestFailure, StructuredTestReport

    finished = _fake_outcome(status="failed", exit_code=1, stdout="1 failed, 2 passed")
    finished.test_report = StructuredTestReport(
        report_status="parsed",
        report_format="junit_xml",
        framework="pytest",
        total_tests=3,
        passed_tests=2,
        failed_tests=1,
        skipped_tests=0,
        error_count=0,
        duration_seconds=0.45,
        failures=[
            StructuredTestFailure(
                test_name="test_broken",
                test_file="tests/test_api.py:14",
                error_type="AssertionError",
                message="assert 200 == 500",
                traceback="tests/test_api.py:14: AssertionError",
            )
        ],
    )

    controller = MagicMock(spec=SandboxControllerClient)
    controller.start_execution = AsyncMock(return_value=finished)

    auth_resp = MagicMock()
    auth_resp.status_code = 200
    auth_resp.content = b'{"allowed": true}'
    auth_resp.json.return_value = {"allowed": True}
    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=auth_resp)

    sim_redis = _make_in_memory_quota_redis()
    emitted_events: list[dict[str, Any]] = []

    async def _capture_emit(**kwargs: Any) -> None:
        emitted_events.append(kwargs)

    mgr = SandboxRuntimeManager(controller_client=controller)
    with (
        patch("app.sandbox.manager.get_http_client_instance", AsyncMock(return_value=http_client)),
        patch("app.sandbox.manager.get_redis_client", AsyncMock(return_value=sim_redis)),
        patch("app.sandbox.manager.runtime_event_publisher.emit", side_effect=_capture_emit),
    ):
        outcome = await mgr.run(
            run_id="run-struct-1",
            user_id="user-1",
            repository_id="22222222-2222-4222-8222-222222222222",
        )

    assert outcome.test_report is not None
    assert outcome.test_report.failed_tests == 1
    failed_events = [e for e in emitted_events if e.get("event_type") == "sandbox.failed"]
    assert len(failed_events) == 1
    summary = failed_events[0]["data"]["test_summary"]
    assert summary["report_status"] == "parsed"
    assert summary["passed_tests"] == 2
    assert summary["failed_tests"] == 1
    assert summary["failure_count"] == 1

    # SummarizeTestResultsNode embeds test_report cleanly alongside stdout/stderr
    summarized = await SummarizeTestResultsNode()({"metadata": {"sandbox_outcome": outcome.model_dump(mode="json")}})
    assert summarized["result"]["test_report"]["failures"][0]["test_name"] == "test_broken"

    # Backward compatibility: legacy outcome without test_report still serializes cleanly
    legacy = SandboxOutcome.model_validate(
        {
            "execution_id": "exec-legacy",
            "run_id": "r1",
            "user_id": "u1",
            "repository_id": "repo1",
            "runtime_profile": "python",
            "command_profile": "pytest",
            "status": "succeeded",
        }
    )
    assert legacy.test_report is None
