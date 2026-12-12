"""Step 17.4 — Structured Test Report Parsing, Security & Manager Integration Tests."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from app.core.config import Settings
from app.engine.contracts import (
    CleanupStatus,
    CommandProfile,
    RuntimeProfile,
    SandboxExecutionRequest,
    SandboxStatus,
    TestReportStatus,
)
from app.engine.manager import SandboxExecutionManager
from app.engine.policy import build_command_argv
from app.engine.test_report import (
    REPORT_CONTAINER_PATH,
    REPORT_FILENAME,
    collect_structured_test_report,
    parse_junit_xml,
    parse_unittest_output,
)
from app.engine.workspace_staging import REPORT_STAGING_DIR_NAME


class _ReportWritingFakeDocker:
    """Simulated Docker daemon that writes synthetic JUnit XML into staged `.reports`."""

    def __init__(
        self,
        *,
        xml_content: str | None = None,
        exit_code: int = 0,
        stdout: str = "",
        stderr: str = "",
        hang_wait: bool = False,
        create_symlink_report: bool = False,
        staging_dir: Path,
    ) -> None:
        self.xml_content = xml_content
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.hang_wait = hang_wait
        self.create_symlink_report = create_symlink_report
        self.staging_dir = staging_dir
        self.removed_ids: list[str] = []
        self.killed_ids: list[str] = []
        self.last_spec: dict[str, Any] = {}
        self._exec_id = ""

    async def get_info(self) -> dict[str, Any]:
        return {
            "ServerVersion": "27.0.0",
            "OSType": "linux",
            "Architecture": "x86_64",
            "SecurityOptions": ["name=seccomp,profile=default"],
        }

    async def image_exists(self, image_ref: str) -> bool:
        return True

    async def inspect_image(self, image_ref: str) -> dict[str, Any]:
        return {"RepoDigests": [image_ref]}

    async def create_container(self, name: str, spec: dict[str, Any]) -> str:
        self.last_spec = spec
        self._exec_id = str((spec.get("Labels") or {}).get("nex.execution_id") or "")
        return f"cid-{self._exec_id}"

    async def start_container(self, container_id: str) -> None:
        report_file = self.staging_dir / REPORT_STAGING_DIR_NAME / self._exec_id / REPORT_FILENAME
        if self.create_symlink_report:
            target = self.staging_dir / "outside-secret.txt"
            target.write_text("secret=topsecret", encoding="utf-8")
            os.symlink(target, report_file)
        elif self.xml_content is not None:
            report_file.write_text(self.xml_content, encoding="utf-8")

    async def wait_container(self, container_id: str, timeout_seconds: float = 30.0) -> dict[str, Any]:
        if self.hang_wait:
            import asyncio

            await asyncio.sleep(5.0)
        return {"StatusCode": self.exit_code}

    async def inspect_container(self, container_id: str) -> dict[str, Any]:
        return {"State": {"OOMKilled": False, "ExitCode": self.exit_code}}

    async def fetch_logs(self, container_id: str, max_stream_bytes: int = 65536) -> tuple[str, str, int, int, bool, bool]:
        return (
            self.stdout[:max_stream_bytes],
            self.stderr[:max_stream_bytes],
            len(self.stdout.encode()),
            len(self.stderr.encode()),
            False,
            False,
        )

    async def kill_container(self, container_id: str, signal: str = "SIGKILL") -> None:
        self.killed_ids.append(container_id)

    async def remove_container(self, container_id: str) -> None:
        self.removed_ids.append(container_id)

    async def list_managed_containers(self) -> list[dict[str, Any]]:
        return []


@pytest.fixture()
def report_env(tmp_path: Path) -> tuple[Settings, Path, Path]:
    ws_root = tmp_path / "workspaces"
    staging_root = tmp_path / "staging"
    ws_root.mkdir()
    staging_root.mkdir()
    settings = Settings(
        app_env="test",
        internal_service_key="test-key-123456",
        sandbox_workspace_root=str(ws_root),
        sandbox_staging_dir=str(staging_root),
        sandbox_require_seccomp=True,
        sandbox_max_report_bytes=32768,
        sandbox_max_report_failures=25,
        sandbox_max_failure_traceback_chars=2048,
    )
    return settings, ws_root, staging_root


def test_build_command_argv_injects_junit_flags_when_report_path_given() -> None:
    pytest_req = SandboxExecutionRequest(
        run_id="r1",
        user_id="u1",
        repository_id="11111111-1111-4111-8111-111111111111",
        runtime_profile=RuntimeProfile.PYTHON,
        command_profile=CommandProfile.PYTEST,
        extra_args=["tests/unit"],
    )
    assert build_command_argv(pytest_req, report_path=REPORT_CONTAINER_PATH) == [
        "python3",
        "-m",
        "pytest",
        "-q",
        "--tb=short",
        "--junitxml=/nex-report/junit.xml",
        "tests/unit",
    ]

    vitest_req = SandboxExecutionRequest(
        run_id="r1",
        user_id="u1",
        repository_id="11111111-1111-4111-8111-111111111111",
        runtime_profile=RuntimeProfile.NODE,
        command_profile=CommandProfile.VITEST,
    )
    assert build_command_argv(vitest_req, report_path=REPORT_CONTAINER_PATH) == [
        "vitest",
        "run",
        "--reporter=default",
        "--reporter=junit",
        "--outputFile.junit=/nex-report/junit.xml",
    ]

    node_req = SandboxExecutionRequest(
        run_id="r1",
        user_id="u1",
        repository_id="11111111-1111-4111-8111-111111111111",
        runtime_profile=RuntimeProfile.NODE,
        command_profile=CommandProfile.NODE_TEST,
    )
    assert build_command_argv(node_req, report_path=REPORT_CONTAINER_PATH) == [
        "node",
        "--test",
        "--test-reporter=spec",
        "--test-reporter-destination=stdout",
        "--test-reporter=junit",
        "--test-reporter-destination=/nex-report/junit.xml",
    ]


def test_parse_pytest_vitest_node_empty_and_skipped_junit_xml() -> None:
    # 1. Successful + skipped pytest XML
    pytest_xml = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="0" failures="0" skipped="1" tests="3" time="0.245">
    <testcase classname="tests.test_math" name="test_add" time="0.01" />
    <testcase classname="tests.test_math" name="test_sub" time="0.02" />
    <testcase classname="tests.test_math" name="test_skip" time="0.00">
      <skipped type="pytest.skip" message="env specific" />
    </testcase>
  </testsuite>
</testsuites>"""
    rep = parse_junit_xml(pytest_xml, framework="pytest", max_failures=25, max_traceback_chars=2048)
    assert rep.report_status == TestReportStatus.PARSED
    assert rep.total_tests == 3
    assert rep.passed_tests == 2
    assert rep.failed_tests == 0
    assert rep.skipped_tests == 1
    assert rep.error_count == 0
    assert rep.duration_seconds == 0.245
    assert rep.failures == []

    # 2. Failed Vitest JUnit XML
    vitest_xml = """<?xml version="1.0" encoding="UTF-8" ?>
<testsuites name="vitest tests" tests="2" failures="1" errors="0" time="0.412">
  <testsuite name="src/calc.test.js" tests="2" failures="1" errors="0" skipped="0" time="0.412">
    <testcase classname="src/calc.test.js" name="adds numbers" time="0.01" />
    <testcase classname="src/calc.test.js" name="divides safely" time="0.02">
      <failure message="expected 1 to be 2" type="AssertionError">AssertionError: expected 1 to be 2
    at src/calc.test.js:18:10</failure>
    </testcase>
  </testsuite>
</testsuites>"""
    v_rep = parse_junit_xml(vitest_xml, framework="vitest", max_failures=25, max_traceback_chars=2048)
    assert v_rep.report_status == TestReportStatus.PARSED
    assert v_rep.framework == "vitest"
    assert v_rep.total_tests == 2
    assert v_rep.passed_tests == 1
    assert v_rep.failed_tests == 1
    assert len(v_rep.failures) == 1
    assert v_rep.failures[0].test_name == "divides safely"
    assert v_rep.failures[0].test_file == "src/calc.test.js:18"
    assert v_rep.failures[0].error_type == "AssertionError"
    assert "expected 1 to be 2" in v_rep.failures[0].message

    # 3. Node --test JUnit XML (<testsuites> wrapping <testcase> without <testsuite>)
    node_xml = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <!-- tests 2 -->
  <testcase name="passes" time="0.005" classname="test" />
  <testcase name="fails" time="0.004" classname="test">
    <failure type="ERR_ASSERTION" message="boom">AssertionError [ERR_ASSERTION]: boom</failure>
  </testcase>
</testsuites>"""
    n_rep = parse_junit_xml(node_xml, framework="node_test", max_failures=25, max_traceback_chars=2048)
    assert n_rep.report_status == TestReportStatus.PARSED
    assert n_rep.total_tests == 2
    assert n_rep.passed_tests == 1
    assert n_rep.failed_tests == 1
    assert n_rep.duration_seconds == 0.009
    assert n_rep.failures[0].error_type == "ERR_ASSERTION"

    # 4. Empty suite explicitly declared by pytest
    empty_xml = '<testsuites><testsuite name="pytest" tests="0" failures="0" errors="0" skipped="0" time="0.01" /></testsuites>'
    e_rep = parse_junit_xml(empty_xml, framework="pytest", max_failures=25, max_traceback_chars=2048)
    assert e_rep.report_status == TestReportStatus.PARSED
    assert e_rep.total_tests == 0
    assert e_rep.passed_tests == 0


def test_unittest_output_parser_and_no_fabricated_counts() -> None:
    stderr = """test_ok (test_sample.DemoTest.test_ok) ... ok
test_fail (test_sample.DemoTest.test_fail) ... FAIL
test_skip (test_sample.DemoTest.test_skip) ... skipped 'skip me'

======================================================================
FAIL: test_fail (test_sample.DemoTest.test_fail)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/workspace/tests/test_sample.py", line 9, in test_fail
    self.assertEqual(1, 2)
AssertionError: 1 != 2

----------------------------------------------------------------------
Ran 3 tests in 0.014s

FAILED (failures=1, skipped=1)
"""
    rep = parse_unittest_output(stdout="", stderr=stderr, max_failures=25, max_traceback_chars=2048)
    assert rep.report_status == TestReportStatus.PARSED
    assert rep.total_tests == 3
    assert rep.passed_tests == 1
    assert rep.failed_tests == 1
    assert rep.skipped_tests == 1
    assert rep.duration_seconds == 0.014
    assert len(rep.failures) == 1
    assert rep.failures[0].test_file == "tests/test_sample.py:9"
    assert rep.failures[0].error_type == "AssertionError"

    # Unparseable output returns UNAVAILABLE with None counts (never fabricated 0s)
    unavail = parse_unittest_output(stdout="", stderr="SyntaxError: invalid syntax", max_failures=25, max_traceback_chars=2048)
    assert unavail.report_status == TestReportStatus.UNAVAILABLE
    assert unavail.total_tests is None
    assert unavail.passed_tests is None


def test_report_parser_security_redacts_secrets_bounds_output_and_blocks_xxe_and_symlinks(
    report_env: tuple[Settings, Path, Path],
) -> None:
    settings, _, tmp = report_env
    report_dir = tmp / "unit-sec-dir"
    report_dir.mkdir()

    # 1. DTD / ENTITY XXE payload must be rejected before XML parsing
    (report_dir / REPORT_FILENAME).write_text(
        '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><testsuites />',
        encoding="utf-8",
    )
    xxe_rep = collect_structured_test_report(
        command_profile=CommandProfile.PYTEST,
        status=SandboxStatus.SUCCEEDED,
        report_dir=report_dir,
        stdout="",
        stderr="",
        settings=settings,
    )
    assert xxe_rep.report_status == TestReportStatus.MALFORMED
    assert xxe_rep.total_tests is None
    assert "dtd" in xxe_rep.parse_error.lower() or "entity" in xxe_rep.parse_error.lower()

    # 2. Oversized report must be rejected without loading huge payload
    settings_small = settings.model_copy(update={"sandbox_max_report_bytes": 4096})
    (report_dir / REPORT_FILENAME).write_text("<testsuites>" + ("a" * 5000) + "</testsuites>")
    oversized_rep = collect_structured_test_report(
        command_profile=CommandProfile.PYTEST,
        status=SandboxStatus.SUCCEEDED,
        report_dir=report_dir,
        stdout="",
        stderr="",
        settings=settings_small,
    )
    assert oversized_rep.report_status == TestReportStatus.OVERSIZED
    assert oversized_rep.total_tests is None

    # 3. Secret redaction + bounded failure list & traceback truncation
    settings_tight = settings.model_copy(
        update={"sandbox_max_report_failures": 2, "sandbox_max_failure_traceback_chars": 300}
    )
    many_failures = "\n".join(
        f'''<testcase classname="tests.test_leak" name="test_{i}">
<failure type="AssertionError" message="token=sk-SecretLeakKey1234567890 failed">
/workspace/tests/test_leak.py:{i + 1}: AssertionError
GITHUB=ghp_1234567890abcdef123456
{'X' * 500}
</failure></testcase>'''
        for i in range(4)
    )
    (report_dir / REPORT_FILENAME).write_text(
        f'<testsuites><testsuite tests="4" failures="4" errors="0" skipped="0">{many_failures}</testsuite></testsuites>',
        encoding="utf-8",
    )
    bounded_rep = collect_structured_test_report(
        command_profile=CommandProfile.PYTEST,
        status=SandboxStatus.FAILED,
        report_dir=report_dir,
        stdout="",
        stderr="",
        settings=settings_tight,
    )
    assert bounded_rep.report_status == TestReportStatus.PARSED
    assert bounded_rep.failed_tests == 4
    assert len(bounded_rep.failures) == 2
    assert bounded_rep.truncated is True
    for failure in bounded_rep.failures:
        assert "sk-SecretLeak" not in failure.message
        assert "ghp_123456" not in failure.traceback
        assert "[REDACTED]" in failure.message
        assert "[REDACTED]" in failure.traceback
        assert len(failure.traceback) <= 300


@pytest.mark.asyncio
async def test_manager_executes_extracts_failure_report_cleans_up_and_preserves_security(
    report_env: tuple[Settings, Path, Path],
) -> None:
    settings, ws_root, staging_root = report_env
    repo_uuid = "11111111-1111-4111-8111-111111111111"
    (ws_root / repo_uuid).mkdir()
    (ws_root / repo_uuid / "test_app.py").write_text("def test_bad(): assert 1 == 2\n")

    xml_out = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="0" failures="1" skipped="0" tests="2" time="0.088">
    <testcase classname="test_app" name="test_good" time="0.01" />
    <testcase classname="test_app" name="test_bad" time="0.02">
      <failure message="assert 1 == 2">test_app.py:1: in test_bad
    assert 1 == 2
E   assert 1 == 2</failure>
    </testcase>
  </testsuite>
</testsuites>"""

    fake_docker = _ReportWritingFakeDocker(
        xml_content=xml_out,
        exit_code=1,
        stdout="1 failed, 1 passed in 0.09s",
        staging_dir=staging_root,
    )
    mgr = SandboxExecutionManager(settings, fake_docker)  # type: ignore[arg-type]

    exec_id = "exec-rep-pytest-1"
    res = await mgr.submit_execution(
        SandboxExecutionRequest(
            execution_id=exec_id,
            run_id="run-rep-1",
            user_id="user-1",
            repository_id=repo_uuid,
            runtime_profile=RuntimeProfile.PYTHON,
            command_profile=CommandProfile.PYTEST,
        )
    )

    assert res.status == SandboxStatus.FAILED
    assert res.cleanup_status == CleanupStatus.CLEANED
    assert res.test_report is not None
    assert res.test_report.report_status == TestReportStatus.PARSED
    assert res.test_report.total_tests == 2
    assert res.test_report.passed_tests == 1
    assert res.test_report.failed_tests == 1
    assert res.test_report.failures[0].test_name == "test_bad"
    assert res.test_report.failures[0].test_file == "test_app.py:1"

    # Workspace remains read-only while isolated /nex-report subpath mount is separate and cleaned up
    mounts = fake_docker.last_spec["HostConfig"]["Mounts"]
    assert len(mounts) == 2
    assert mounts[0]["Target"] == "/workspace" and mounts[0]["ReadOnly"] is True
    assert mounts[1]["Target"] == "/nex-report"
    assert not (staging_root / exec_id).exists()
    assert not (staging_root / REPORT_STAGING_DIR_NAME / exec_id).exists()


@pytest.mark.asyncio
async def test_manager_handles_missing_xml_symlink_and_timeout_without_fabricating_counts(
    report_env: tuple[Settings, Path, Path],
) -> None:
    settings, ws_root, staging_root = report_env
    repo_uuid = "22222222-2222-4222-8222-222222222222"
    (ws_root / repo_uuid).mkdir()
    (ws_root / repo_uuid / "test_x.py").write_text("pass\n")

    # 1. Missing JUnit XML after normal failure
    mgr_missing = SandboxExecutionManager(
        settings,
        _ReportWritingFakeDocker(xml_content=None, exit_code=2, staging_dir=staging_root),  # type: ignore[arg-type]
    )
    res_missing = await mgr_missing.submit_execution(
        SandboxExecutionRequest(
            execution_id="exec-rep-miss-1",
            run_id="run-miss",
            user_id="user-1",
            repository_id=repo_uuid,
        )
    )
    assert res_missing.status == SandboxStatus.FAILED
    assert res_missing.test_report is not None
    assert res_missing.test_report.report_status == TestReportStatus.MISSING
    assert res_missing.test_report.total_tests is None

    # 2. Container-created symlink inside /nex-report must be rejected safely
    mgr_sym = SandboxExecutionManager(
        settings,
        _ReportWritingFakeDocker(create_symlink_report=True, exit_code=0, staging_dir=staging_root),  # type: ignore[arg-type]
    )
    res_sym = await mgr_sym.submit_execution(
        SandboxExecutionRequest(
            execution_id="exec-rep-sym-1",
            run_id="run-sym",
            user_id="user-1",
            repository_id=repo_uuid,
        )
    )
    assert res_sym.test_report is not None
    assert res_sym.test_report.report_status == TestReportStatus.MALFORMED
    assert "secret=topsecret" not in res_sym.test_report.parse_error

    # 3. Timed out execution without XML gets UNAVAILABLE with None counts
    mgr_to = SandboxExecutionManager(
        settings,
        _ReportWritingFakeDocker(xml_content=None, hang_wait=True, exit_code=137, staging_dir=staging_root),  # type: ignore[arg-type]
    )
    res_to = await mgr_to.submit_execution(
        SandboxExecutionRequest(
            execution_id="exec-rep-to-1",
            run_id="run-to",
            user_id="user-1",
            repository_id=repo_uuid,
            timeout_seconds=1,
        )
    )
    assert res_to.status == SandboxStatus.TIMED_OUT
    assert res_to.test_report is not None
    assert res_to.test_report.report_status == TestReportStatus.UNAVAILABLE
    assert res_to.test_report.total_tests is None
