"""Step 17.3 Reliability Tests: Bounded Log Streaming, Atomic Quotas, Recovery & Lifecycle."""

from __future__ import annotations

import asyncio
import struct
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.core.config import Settings
from app.engine.contracts import (
    CleanupStatus,
    SandboxExecutionRequest,
    SandboxStatus,
)
from app.engine.docker_client import (
    DockerEngineClient,
    DockerEngineError,
    DockerLogStreamResult,
    IncrementalDockerLogDemuxer,
)
from app.engine.manager import SandboxExecutionManager, SandboxManagerError
from app.engine.state_store import STATE_DIR_NAME
from app.main import create_app

from tests.conftest import make_docker_info


def _frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


class ControllableFakeDockerClient:
    """Async controllable fake Docker daemon for concurrency, streaming, and recovery tests."""

    def __init__(self, *, hold_wait_event: asyncio.Event | None = None) -> None:
        self.hold_wait_event = hold_wait_event
        self.managed_containers: list[dict[str, Any]] = []
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.started_ids: list[str] = []
        self.removed_ids: list[str] = []
        self.killed_ids: list[str] = []
        self.exit_code = 0
        self.oom_killed = False
        self.log_stream_result: DockerLogStreamResult | None = None
        self.wait_delay = 0.0
        self.fail_list_with: Exception | None = None
        self.counter = 0

    async def get_info(self) -> dict[str, Any]:
        return make_docker_info(seccomp=True, apparmor=False, rootless=False)

    async def image_exists(self, image_ref: str) -> bool:
        return True

    async def inspect_image(self, image_ref: str) -> dict[str, Any]:
        return {"RepoDigests": [image_ref]}

    async def create_container(self, name: str, spec: dict[str, Any]) -> str:
        self.counter += 1
        cid = f"cid-{self.counter}-{name}"
        self.created.append((cid, spec))
        return cid

    async def start_container(self, container_id: str) -> None:
        self.started_ids.append(container_id)

    async def wait_container(self, container_id: str, *, timeout_seconds: float) -> dict[str, Any]:
        if self.hold_wait_event is not None:
            await self.hold_wait_event.wait()
        elif self.wait_delay > 0:
            await asyncio.sleep(self.wait_delay)
        return {"StatusCode": self.exit_code}

    async def inspect_container(self, container_id: str) -> dict[str, Any]:
        return {"State": {"OOMKilled": self.oom_killed, "ExitCode": self.exit_code}}

    async def stream_logs(
        self,
        container_id: str,
        *,
        max_stream_bytes: int,
        max_total_bytes: int | None = None,
        max_raw_read_bytes: int | None = None,
        follow: bool = True,
        read_timeout_seconds: float = 15.0,
    ) -> DockerLogStreamResult:
        if self.log_stream_result is not None:
            return self.log_stream_result
        return DockerLogStreamResult(
            stdout="ok\n",
            stderr="",
            stdout_bytes=3,
            stderr_bytes=0,
            truncated_stdout=False,
            truncated_stderr=False,
            stream_error="",
        )

    async def fetch_logs(
        self,
        container_id: str,
        *,
        max_stream_bytes: int,
    ) -> tuple[str, str, int, int, bool, bool]:
        if self.log_stream_result is not None:
            return self.log_stream_result.as_legacy_tuple()
        return ("ok\n", "", 3, 0, False, False)

    async def kill_container(self, container_id: str, signal: str = "SIGKILL") -> None:
        self.killed_ids.append(container_id)
        if self.hold_wait_event is not None:
            self.hold_wait_event.set()

    async def remove_container(self, container_id: str) -> None:
        self.removed_ids.append(container_id)

    async def list_managed_containers(self) -> list[dict[str, Any]]:
        if self.fail_list_with is not None:
            raise self.fail_list_with
        return list(self.managed_containers)

    async def close(self) -> None:
        return None


def test_incremental_demuxer_large_stdout_stderr_and_combined_caps() -> None:
    # 1. Large stdout only (512 KB across tiny split TCP chunks)
    big_out = b"A" * (512 * 1024)
    wire_out = _frame(1, big_out) + _frame(2, b"minor err\n")
    demux_out = IncrementalDockerLogDemuxer(max_stream_bytes=1024, max_total_bytes=2048)
    for i in range(0, len(wire_out), 13):  # intentionally misalign 8-byte Docker headers
        assert demux_out.feed(wire_out[i : i + 13]) is True
    res_out = demux_out.finalize()
    assert res_out.truncated_stdout is True
    assert res_out.truncated_stderr is False
    assert res_out.stdout_bytes == len(big_out)
    assert res_out.stderr == "minor err\n"
    assert len(res_out.stdout) <= 1024
    assert "stdout truncated" in res_out.stdout

    # 2. Large stderr only
    big_err = b"E" * (256 * 1024)
    demux_err = IncrementalDockerLogDemuxer(max_stream_bytes=1024, max_total_bytes=2048)
    assert demux_err.feed(_frame(1, b"ok\n") + _frame(2, big_err)) is True
    res_err = demux_err.finalize()
    assert res_err.truncated_stdout is False
    assert res_err.truncated_stderr is True
    assert res_err.stdout == "ok\n"
    assert len(res_err.stderr) <= 1024
    assert "stderr truncated" in res_err.stderr

    # 3. Combined output cap smaller than 2 * per_stream cap
    demux_combo = IncrementalDockerLogDemuxer(max_stream_bytes=1000, max_total_bytes=1200)
    demux_combo.feed(_frame(1, b"1" * 900) + _frame(2, b"2" * 600))
    res_combo = demux_combo.finalize()
    assert res_combo.truncated_stdout is False
    assert res_combo.truncated_stderr is True
    assert res_combo.stdout_bytes == 900
    assert res_combo.stderr_bytes == 600
    assert len(res_combo.stdout) + len(res_combo.stderr) <= 1200

    # 4. Secret redaction preserved even when output hits truncation (including unclosed PEM keys)
    secret_wire = _frame(
        1,
        b"header token=ghp_1234567890abcdef123456\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAK\n"
        + b"Z" * 2048,
    )
    demux_sec = IncrementalDockerLogDemuxer(max_stream_bytes=512, max_total_bytes=1024)
    demux_sec.feed(secret_wire)
    res_sec = demux_sec.finalize()
    assert res_sec.truncated_stdout is True
    assert "ghp_" not in res_sec.stdout
    assert "MIIEowIBAAK" not in res_sec.stdout
    assert "[REDACTED]" in res_sec.stdout


@pytest.mark.asyncio
async def test_streaming_client_handles_interrupted_log_stream_and_raw_cap() -> None:
    class InterruptedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _frame(1, b"partial line\ntoken=sk-1234567890abcdef12345\n")
            raise httpx.ReadError("socket reset mid-stream")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logs"):
            return httpx.Response(200, stream=InterruptedStream())
        return httpx.Response(404)

    settings = Settings(app_env="test", internal_service_key="test-key")
    client = DockerEngineClient(settings)
    await client.close()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://docker/v1.45",
    )
    try:
        res = await client.stream_logs("cid-interrupted", max_stream_bytes=4096)
        assert "partial line" in res.stdout
        assert "sk-123456" not in res.stdout
        assert "[REDACTED]" in res.stdout
        assert "interrupted" in res.stream_error.lower()

        # Raw read ceiling stops oversized infinite streams cleanly
        class FloodStream(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                chunk = _frame(1, b"X" * 4096)
                for _ in range(100):
                    yield chunk

        await client.close()
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, stream=FloodStream())
            ),
            base_url="http://docker/v1.45",
        )
        capped = await client.stream_logs(
            "cid-flood",
            max_stream_bytes=512,
            max_total_bytes=1024,
            max_raw_read_bytes=8192,
        )
        assert capped.truncated_stdout is True
        assert "safety cap" in capped.stream_error.lower()
        assert len(capped.stdout) <= 512
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_controller_enforces_atomic_per_user_and_global_quotas(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    st_root = tmp_path / "staging"
    ws_root.mkdir()
    st_root.mkdir()
    repo_uuid = "11111111-1111-4111-8111-111111111111"
    (ws_root / repo_uuid).mkdir()
    (ws_root / repo_uuid / "test_a.py").write_text("def test_a(): assert True\n")

    settings = Settings(
        app_env="test",
        internal_service_key="test-key",
        sandbox_workspace_root=str(ws_root),
        sandbox_staging_dir=str(st_root),
        sandbox_max_concurrent_per_user=2,
        sandbox_max_concurrent_executions=3,
    )
    gate = asyncio.Event()
    fake_docker = ControllableFakeDockerClient(hold_wait_event=gate)
    mgr = SandboxExecutionManager(settings, fake_docker)  # type: ignore[arg-type]

    async def _try_submit(idx: int, user_id: str) -> tuple[str, str]:
        try:
            res = await mgr.submit_execution(
                SandboxExecutionRequest(
                    execution_id=f"exec-quota-{user_id}-{idx}",
                    run_id=f"run-{idx}",
                    user_id=user_id,
                    repository_id=repo_uuid,
                    wait_for_completion=False,
                )
            )
            return ("ok", res.execution_id)
        except SandboxManagerError as exc:
            return ("err", exc.code)

    # Burst 6 simultaneous requests for user-a (cap=2) -> strictly 2 allowed, 4 rejected
    user_a_results = await asyncio.gather(*[_try_submit(i, "user-a") for i in range(6)])
    assert sum(1 for k, _ in user_a_results if k == "ok") == 2
    assert sum(1 for k, c in user_a_results if k == "err" and c == "SANDBOX_USER_QUOTA_EXCEEDED") == 4

    # user-b can still use 1 remaining global slot, 2nd fails global quota
    user_b_results = await asyncio.gather(*[_try_submit(i, "user-b") for i in range(3)])
    assert sum(1 for k, _ in user_b_results if k == "ok") == 1
    assert sum(1 for k, c in user_b_results if k == "err" and c == "SANDBOX_GLOBAL_QUOTA_EXCEEDED") == 2

    # Release containers & finish background tasks -> slots are immediately reusable
    gate.set()
    await asyncio.gather(*list(mgr._bg_tasks), return_exceptions=True)

    after_release = await _try_submit(99, "user-a")
    assert after_release[0] == "ok"
    await asyncio.gather(*list(mgr._bg_tasks), return_exceptions=True)
    await mgr.close()


@pytest.mark.asyncio
async def test_orphan_recovery_and_restart_preservation(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    st_root = tmp_path / "staging"
    ws_root.mkdir()
    st_root.mkdir()
    repo_uuid = "22222222-2222-4222-8222-222222222222"
    (ws_root / repo_uuid).mkdir()
    (ws_root / repo_uuid / "test_b.py").write_text("def test_b(): assert True\n")

    settings = Settings(
        app_env="test",
        internal_service_key="test-key",
        sandbox_workspace_root=str(ws_root),
        sandbox_staging_dir=str(st_root),
        sandbox_orphan_max_age_seconds=900,
    )

    gate = asyncio.Event()
    docker1 = ControllableFakeDockerClient(hold_wait_event=gate)
    mgr1 = SandboxExecutionManager(settings, docker1)  # type: ignore[arg-type]

    active_exec_id = "exec-preserve-1"
    await mgr1.submit_execution(
        SandboxExecutionRequest(
            execution_id=active_exec_id,
            run_id="run-preserve-1",
            user_id="user-p",
            repository_id=repo_uuid,
            timeout_seconds=60,
            wait_for_completion=False,
        )
    )
    # Wait briefly until container is RUNNING & persisted on staging state store
    for _ in range(40):
        rec = await mgr1.get_execution(active_exec_id)
        if rec and rec.status == SandboxStatus.RUNNING:
            break
        await asyncio.sleep(0.02)
    assert (st_root / STATE_DIR_NAME / f"{active_exec_id}.json").is_file()

    # Cancel old in-memory manager WITHOUT running its cleanup (simulates sudden SIGKILL crash!)
    for t in list(mgr1._bg_tasks):
        t.cancel()

    # Simulate restart with second controller process & active Docker daemon state
    active_cid = docker1.created[0][0]
    gate2 = asyncio.Event()
    docker2 = ControllableFakeDockerClient(hold_wait_event=gate2)
    now_ts = time.time()
    docker2.managed_containers = [
        # 1. Valid active container with live lease -> PRESERVE
        {
            "Id": active_cid,
            "State": "running",
            "Created": now_ts - 2.0,
            "Labels": {
                "nex.managed": "true",
                "nex.execution_id": active_exec_id,
                "nex.user_id": "user-p",
                "nex.timeout_seconds": "60",
            },
        },
        # 2. Missing execution record container -> ORPHAN REMOVED
        {
            "Id": "cid-missing-rec-1",
            "State": "running",
            "Created": now_ts - 5.0,
            "Labels": {
                "nex.managed": "true",
                "nex.execution_id": "exec-unknown-999",
                "nex.user_id": "user-x",
            },
        },
        # 3. Unrelated non-NEX containers -> NEVER TOUCH
        {"Id": "pg-container-prod", "State": "running", "Created": 100.0, "Labels": {"app": "postgres"}},
        {"Id": "unlabeled-container", "State": "exited", "Created": 100.0, "Labels": {}},
    ]

    reported_outcomes: list[SandboxStatus] = []

    async def _lease_check(eid: str) -> bool | None:
        return eid == active_exec_id

    async def _record_check(eid: str) -> str | None:
        return "running" if eid == active_exec_id else "missing"

    async def _report_cb(res: Any) -> None:
        reported_outcomes.append(res.status)

    mgr2 = SandboxExecutionManager(
        settings,
        docker2,  # type: ignore[arg-type]
        lease_checker=_lease_check,
        record_checker=_record_check,
        record_reporter=_report_cb,
    )
    # Hydrated immediately before reconcile
    assert (await mgr2.get_execution(active_exec_id)) is not None

    rep = await mgr2.reconcile_orphans(force_all=False)
    assert rep.preserved_active_containers == 1
    assert rep.removed_orphan_containers == 1
    assert "cid-missing-rec-1" in docker2.removed_ids
    assert active_cid not in docker2.removed_ids
    assert "pg-container-prod" not in docker2.removed_ids
    assert "unlabeled-container" not in docker2.removed_ids

    # Finish active recovered container & confirm recovery reports & cleans up
    gate2.set()
    await asyncio.gather(*list(mgr2._bg_tasks), return_exceptions=True)
    final_rec = await mgr2.get_execution(active_exec_id)
    assert final_rec is not None
    assert final_rec.status == SandboxStatus.SUCCEEDED
    assert final_rec.cleanup_status == CleanupStatus.CLEANED
    assert active_cid in docker2.removed_ids
    assert SandboxStatus.SUCCEEDED in reported_outcomes

    # Idempotent repeated reconcile finds no remaining orphans to remove
    docker2.managed_containers = []
    rep2 = await mgr2.reconcile_orphans(force_all=False)
    assert rep2.removed_orphan_containers == 0
    assert rep2.removed_staging_dirs == 0
    await mgr2.close()


@pytest.mark.asyncio
async def test_reconcile_handles_expired_lease_and_daemon_unavailable(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    st_root = tmp_path / "staging"
    ws_root.mkdir()
    st_root.mkdir()

    settings = Settings(
        app_env="test",
        internal_service_key="test-key",
        sandbox_workspace_root=str(ws_root),
        sandbox_staging_dir=str(st_root),
    )

    docker = ControllableFakeDockerClient()
    stale_exec_id = "exec-expired-lease-1"
    (st_root / stale_exec_id).mkdir()
    docker.managed_containers = [
        {
            "Id": "cid-expired-lease",
            "State": "running",
            "Created": 100.0,
            "Labels": {"nex.managed": "true", "nex.execution_id": stale_exec_id},
        }
    ]

    async def _expired_lease(eid: str) -> bool | None:
        return False

    mgr = SandboxExecutionManager(
        settings,
        docker,  # type: ignore[arg-type]
        lease_checker=_expired_lease,
    )
    rep = await mgr.reconcile_orphans(force_all=False)
    assert rep.removed_orphan_containers == 1
    assert rep.removed_staging_dirs == 1
    assert "cid-expired-lease" in docker.removed_ids

    # Docker daemon unavailable is handled cleanly both in reconcile and startup lifespan
    docker.fail_list_with = DockerEngineError(503, "daemon down")
    rep_err = await mgr.reconcile_orphans()
    assert any("list_containers" in e for e in rep_err.errors)

    app = create_app(settings_override=settings)
    assert app is not None
    await mgr.close()


@pytest.mark.asyncio
async def test_cancel_is_idempotent_on_terminal_execution(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    st_root = tmp_path / "staging"
    ws_root.mkdir()
    st_root.mkdir()
    repo_uuid = "33333333-3333-4333-8333-333333333333"
    (ws_root / repo_uuid).mkdir()
    (ws_root / repo_uuid / "test_c.py").write_text("def test_c(): assert True\n")

    settings = Settings(
        app_env="test",
        internal_service_key="test-key",
        sandbox_workspace_root=str(ws_root),
        sandbox_staging_dir=str(st_root),
    )
    docker = ControllableFakeDockerClient()
    mgr = SandboxExecutionManager(settings, docker)  # type: ignore[arg-type]
    req = SandboxExecutionRequest(
        execution_id="exec-term-cancel-1",
        run_id="run-tc-1",
        user_id="user-tc",
        repository_id=repo_uuid,
    )
    res = await mgr.submit_execution(req)
    assert res.status == SandboxStatus.SUCCEEDED
    assert res.cleanup_status == CleanupStatus.CLEANED

    # Cancelling terminal execution is an idempotent no-op (no status regression, no kill call)
    cancelled = await mgr.cancel_execution("exec-term-cancel-1")
    assert cancelled is not None
    assert cancelled.status == SandboxStatus.SUCCEEDED
    assert docker.killed_ids == []
    await mgr.close()
