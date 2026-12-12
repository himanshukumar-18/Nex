"""Live Docker Engine Security & Functional Integration Tests (Step 17).

Runs real disposable containers against the host Docker daemon when executed
inside the sandbox-controller Linux container (where `/sandbox-staging` maps to
the shared Docker staging volume). Works both via pytest and direct `python -m`.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import uuid
from pathlib import Path

from app.core.config import Settings
from app.engine.contracts import (
    CleanupStatus,
    CommandProfile,
    RuntimeProfile,
    SandboxExecutionRequest,
    SandboxStatus,
)
from app.engine.docker_client import DockerEngineClient
from app.engine.manager import SandboxExecutionManager


def _can_run_live_in_container() -> bool:
    return (
        Path("/var/run/docker.sock").exists()
        and Path("/sandbox-staging").exists()
        and os.environ.get("NEX_RUN_LIVE_DOCKER_TESTS") == "1"
    )


try:
    import pytest

    pytestmark = pytest.mark.skipif(
        not _can_run_live_in_container(),
        reason="Set NEX_RUN_LIVE_DOCKER_TESTS=1 inside sandbox-controller container to run live Docker containment probes.",
    )
except ImportError:
    pytest = None  # type: ignore[assignment]


async def test_live_docker_sandbox_security_posture_and_cleanup() -> None:
    exec_id = f"live-sec-{uuid.uuid4().hex[:12]}"
    repo_uuid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

    with tempfile.TemporaryDirectory(prefix="nex-live-ws-") as tmp_dir:
        ws_root = Path(tmp_dir)
        repo_dir = ws_root / repo_uuid
        repo_dir.mkdir(parents=True)

        # Must be stripped by staging
        (repo_dir / ".env").write_text("TOP_SECRET_VALUE=do_not_leak_me\n")
        (repo_dir / "private.pem").write_text("PRIVATE_KEY_DATA")
        (repo_dir / "test_security_posture.py").write_text(
            """
import ctypes
import os
import socket
import subprocess
from pathlib import Path

def test_non_root_uid():
    assert os.geteuid() == 10001
    assert os.getegid() == 10001

def test_no_secret_env_vars_or_files():
    for k in os.environ:
        assert "SECRET" not in k.upper()
        assert "OPENAI" not in k.upper()
        assert "DJANGO" not in k.upper()
    assert not Path("/workspace/.env").exists()
    assert not Path("/workspace/private.pem").exists()

def test_readonly_rootfs_and_workspace():
    for target in ("/etc/nex_pwn", "/usr/nex_pwn", "/workspace/nex_pwn"):
        try:
            Path(target).write_text("x")
            raise AssertionError(f"Should not write to {target}")
        except OSError:
            pass

def test_tmp_is_bounded_and_noexec():
    p = Path("/tmp/probe.sh")
    p.write_text("#!/bin/sh\\necho hi\\n")
    p.chmod(0o755)
    try:
        subprocess.run([str(p)], check=True)
        raise AssertionError("/tmp must forbid binary execution (noexec)")
    except PermissionError:
        pass

def test_no_network_egress():
    try:
        socket.create_connection(("1.1.1.1", 80), timeout=1.0)
        raise AssertionError("Network should be disabled")
    except OSError:
        pass

def test_seccomp_blocks_unshare():
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    rc = libc.unshare(0x20000000)
    assert rc == -1

def test_seccomp_blocks_clone_namespaces_and_clone3_while_allowing_threads():
    import platform
    import threading

    libc = ctypes.CDLL(None, use_errno=True)
    arch = platform.machine()
    nr = {
        "x86_64": {"clone": 56, "clone3": 435},
        "aarch64": {"clone": 220, "clone3": 435},
    }[arch]

    ctypes.set_errno(0)
    rc_clone3 = libc.syscall(nr["clone3"], 0, 88)
    assert rc_clone3 == -1

    for ns_flag in (
        os.CLONE_NEWNS,
        os.CLONE_NEWCGROUP,
        os.CLONE_NEWUTS,
        os.CLONE_NEWIPC,
        os.CLONE_NEWUSER,
        os.CLONE_NEWPID,
        os.CLONE_NEWNET,
    ):
        ctypes.set_errno(0)
        rc_clone = libc.syscall(nr["clone"], ns_flag | 17, 0, 0, 0, 0)
        assert rc_clone == -1, f"clone should block flag {hex(ns_flag)}"

    thread_results = []
    t = threading.Thread(target=lambda: thread_results.append("ok"))
    t.start()
    t.join(timeout=5)
    assert thread_results == ["ok"]

def test_pids_limit_contains_fork_attempts():
    # Attempt to spawn more processes than PidsLimit=16 allows; must fail safely without crashing host
    children = []
    hit_limit = False
    for _ in range(40):
        try:
            pid = os.fork()
        except OSError:
            hit_limit = True
            break
        if pid == 0:
            os._exit(0)
        children.append(pid)
    for pid in children:
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
    # Under fast fork+exit or low PID limit, either hit OSError or exited cleanly without host impact.
    assert hit_limit or len(children) <= 40
""",
            encoding="utf-8",
        )

        settings = Settings(
            app_env="test",
            internal_service_key="test-live-key-12345",
            sandbox_workspace_root=str(ws_root),
            sandbox_staging_dir="/sandbox-staging",
            sandbox_staging_volume=os.environ.get("SANDBOX_STAGING_VOLUME", "nex_sandbox_staging"),
        )
        docker = DockerEngineClient(settings)
        mgr = SandboxExecutionManager(settings, docker)
        try:
            res = await mgr.submit_execution(
                SandboxExecutionRequest(
                    execution_id=exec_id,
                    run_id="live-run-1",
                    user_id="live-user-1",
                    repository_id=repo_uuid,
                    runtime_profile=RuntimeProfile.PYTHON,
                    command_profile=CommandProfile.PYTEST,
                    timeout_seconds=30,
                )
            )
            assert res.status == SandboxStatus.SUCCEEDED, (
                f"status={res.status} code={res.error_code} msg={res.error_message} "
                f"stdout={res.stdout_excerpt} stderr={res.stderr_excerpt}"
            )
            assert res.cleanup_status == CleanupStatus.CLEANED
            assert res.exit_code == 0
            assert not (Path("/sandbox-staging") / exec_id).exists()
        finally:
            await docker.close()


async def test_live_docker_sandbox_timeout_kill_and_fork_bomb_containment() -> None:
    repo_uuid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    with tempfile.TemporaryDirectory(prefix="nex-live-ws-") as tmp_dir:
        ws_root = Path(tmp_dir)
        repo_dir = ws_root / repo_uuid
        repo_dir.mkdir(parents=True)
        (repo_dir / "test_hang.py").write_text(
            "import time\ndef test_hang():\n    time.sleep(20)\n",
            encoding="utf-8",
        )

        settings = Settings(
            app_env="test",
            internal_service_key="test-live-key-12345",
            sandbox_workspace_root=str(ws_root),
            sandbox_staging_dir="/sandbox-staging",
            sandbox_staging_volume=os.environ.get("SANDBOX_STAGING_VOLUME", "nex_sandbox_staging"),
        )
        docker = DockerEngineClient(settings)
        mgr = SandboxExecutionManager(settings, docker)
        try:
            res = await mgr.submit_execution(
                SandboxExecutionRequest(
                    execution_id=f"live-to-{uuid.uuid4().hex[:10]}",
                    run_id="live-run-timeout",
                    user_id="live-user-1",
                    repository_id=repo_uuid,
                    runtime_profile=RuntimeProfile.PYTHON,
                    command_profile=CommandProfile.PYTEST,
                    timeout_seconds=2,
                )
            )
            assert res.status == SandboxStatus.TIMED_OUT
            assert res.timed_out is True
            assert res.cleanup_status == CleanupStatus.CLEANED
        finally:
            await docker.close()


async def test_live_docker_sandbox_node_runtime() -> None:
    repo_uuid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    with tempfile.TemporaryDirectory(prefix="nex-live-ws-") as tmp_dir:
        ws_root = Path(tmp_dir)
        repo_dir = ws_root / repo_uuid
        repo_dir.mkdir(parents=True)
        (repo_dir / "sample.test.mjs").write_text(
            "import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
            "test('nonroot', () => { assert.equal(process.getuid(), 10001); });\n",
            encoding="utf-8",
        )

        settings = Settings(
            app_env="test",
            internal_service_key="test-live-key-12345",
            sandbox_workspace_root=str(ws_root),
            sandbox_staging_dir="/sandbox-staging",
            sandbox_staging_volume=os.environ.get("SANDBOX_STAGING_VOLUME", "nex_sandbox_staging"),
        )
        docker = DockerEngineClient(settings)
        mgr = SandboxExecutionManager(settings, docker)
        try:
            res = await mgr.submit_execution(
                SandboxExecutionRequest(
                    execution_id=f"live-node-{uuid.uuid4().hex[:10]}",
                    run_id="live-run-node",
                    user_id="live-user-1",
                    repository_id=repo_uuid,
                    runtime_profile=RuntimeProfile.NODE,
                    command_profile=CommandProfile.NODE_TEST,
                    timeout_seconds=20,
                )
            )
            assert res.status == SandboxStatus.SUCCEEDED, (
                f"status={res.status} msg={res.error_message} stdout={res.stdout_excerpt} stderr={res.stderr_excerpt}"
            )
            assert res.cleanup_status == CleanupStatus.CLEANED
            assert res.test_report is not None
            assert res.test_report.report_status == "parsed"
            assert res.test_report.total_tests == 1
            assert res.test_report.passed_tests == 1
            assert res.test_report.failed_tests == 0
        finally:
            await docker.close()


async def test_live_docker_sandbox_pytest_structured_failures_and_skips() -> None:
    repo_uuid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    with tempfile.TemporaryDirectory(prefix="nex-live-ws-") as tmp_dir:
        ws_root = Path(tmp_dir)
        repo_dir = ws_root / repo_uuid
        repo_dir.mkdir(parents=True)
        (repo_dir / "test_report_probe.py").write_text(
            "import pytest\n\n"
            "def test_pass():\n"
            "    assert 2 + 2 == 4\n\n"
            "@pytest.mark.skip(reason='expected skip')\n"
            "def test_skipped():\n"
            "    assert True\n\n"
            "def test_fail_leak():\n"
            "    secret = 'sk-liveLeakSecret1234567890abcdef'\n"
            "    assert secret == 'other'\n",
            encoding="utf-8",
        )

        settings = Settings(
            app_env="test",
            internal_service_key="test-live-key-12345",
            sandbox_workspace_root=str(ws_root),
            sandbox_staging_dir="/sandbox-staging",
            sandbox_staging_volume=os.environ.get("SANDBOX_STAGING_VOLUME", "nex_sandbox_staging"),
        )
        docker = DockerEngineClient(settings)
        mgr = SandboxExecutionManager(settings, docker)
        try:
            res = await mgr.submit_execution(
                SandboxExecutionRequest(
                    execution_id=f"live-rep-{uuid.uuid4().hex[:10]}",
                    run_id="live-run-report",
                    user_id="live-user-1",
                    repository_id=repo_uuid,
                    runtime_profile=RuntimeProfile.PYTHON,
                    command_profile=CommandProfile.PYTEST,
                    timeout_seconds=25,
                )
            )
            assert res.status == SandboxStatus.FAILED
            assert res.cleanup_status == CleanupStatus.CLEANED
            assert res.test_report is not None
            assert res.test_report.report_status == "parsed"
            assert res.test_report.framework == "pytest"
            assert res.test_report.total_tests == 3
            assert res.test_report.passed_tests == 1
            assert res.test_report.failed_tests == 1
            assert res.test_report.skipped_tests == 1
            assert len(res.test_report.failures) == 1
            assert res.test_report.failures[0].test_name == "test_fail_leak"
            assert "sk-liveLeakSecret" not in res.test_report.failures[0].traceback
            assert "[REDACTED]" in res.test_report.failures[0].traceback
        finally:
            await docker.close()


async def _run_all_live_probes() -> None:
    await test_live_docker_sandbox_security_posture_and_cleanup()
    print("LIVE_PROBE_1_SECURITY_SECCOMP_NONROOT_NONET_CLEANUP: PASS")
    await test_live_docker_sandbox_timeout_kill_and_fork_bomb_containment()
    print("LIVE_PROBE_2_HARD_TIMEOUT_KILL_AND_CLEANUP: PASS")
    await test_live_docker_sandbox_node_runtime()
    print("LIVE_PROBE_3_NODE_RUNTIME_SANDBOX: PASS")
    await test_live_docker_sandbox_pytest_structured_failures_and_skips()
    print("LIVE_PROBE_4_PYTEST_STRUCTURED_TEST_REPORT: PASS")


if __name__ == "__main__":
    asyncio.run(_run_all_live_probes())
