"""Tests for `nex test` sandbox dispatch CLI integration (Step 17)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

from nex.main import NexTyper, app
from typer.testing import CliRunner, Result


class _Runner(CliRunner):
    def invoke(self, cli_app: Any, args: Any = None, **kwargs: Any) -> Result:  # type: ignore[override]
        normalized = NexTyper._normalize_args(list(args or []))
        return super().invoke(cli_app, normalized, catch_exceptions=False, **kwargs)


runner = _Runner()


def test_cli_test_dispatch_calls_backend_and_displays_sandbox_result() -> None:
    fake_client = MagicMock()
    fake_client.create_run.return_value = {"id": "run-sbx-cli-1"}
    fake_client.dispatch_run.return_value = {"status": "accepted"}
    fake_client.poll_run_until_complete.return_value = {
        "id": "run-sbx-cli-1",
        "status": "completed",
        "result": {
            "runtime_profile": "python",
            "command_profile": "pytest",
            "exit_code": 0,
            "cleanup_status": "cleaned",
            "stdout_excerpt": "3 passed in 0.12s",
        },
    }

    with patch("nex.core.context.CLIContext.client", new=fake_client):
        result = runner.invoke(
            app,
            [
                "test",
                "--repo",
                "11111111-1111-4111-8111-111111111111",
                "--dispatch",
                "--profile",
                "pytest",
                "--runtime",
                "python",
                "--json",
            ],
        )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["status"] == "ok"
    assert payload["data"]["status"] == "completed"
    fake_client.create_run.assert_called_once()
    assert fake_client.create_run.call_args.kwargs["command"] == "test"
    fake_client.dispatch_run.assert_called_once_with("run-sbx-cli-1")


def test_cli_test_dispatch_reports_truncated_logs_warning() -> None:
    fake_client = MagicMock()
    fake_client.create_run.return_value = {"id": "run-sbx-cli-trunc"}
    fake_client.dispatch_run.return_value = {"status": "accepted"}
    fake_client.poll_run_until_complete.return_value = {
        "id": "run-sbx-cli-trunc",
        "status": "completed",
        "result": {
            "runtime_profile": "python",
            "command_profile": "pytest",
            "exit_code": 0,
            "cleanup_status": "cleaned",
            "truncated_stdout": True,
            "stdout_excerpt": "1 passed...\n... [stdout truncated at 65536B cap]",
        },
    }

    with patch("nex.core.context.CLIContext.client", new=fake_client):
        result = runner.invoke(
            app,
            [
                "test",
                "--repo",
                "11111111-1111-4111-8111-111111111111",
                "--dispatch",
            ],
        )

    assert result.exit_code == 0
    assert "truncated" in result.output.lower()


def test_cli_test_renders_structured_report_failures_and_skips() -> None:
    fake_client = MagicMock()
    fake_client.create_run.return_value = {"id": "run-sbx-cli-fail"}
    fake_client.dispatch_run.return_value = {"status": "accepted"}
    fake_client.poll_run_until_complete.return_value = {
        "id": "run-sbx-cli-fail",
        "status": "failed",
        "result": {
            "runtime_profile": "python",
            "command_profile": "pytest",
            "exit_code": 1,
            "cleanup_status": "cleaned",
            "duration_ms": 210.0,
            "test_report": {
                "report_status": "parsed",
                "report_format": "junit_xml",
                "framework": "pytest",
                "total_tests": 4,
                "passed_tests": 2,
                "failed_tests": 1,
                "skipped_tests": 1,
                "error_count": 0,
                "duration_seconds": 0.19,
                "truncated": True,
                "failures": [
                    {
                        "test_name": "test_array[0]",
                        "test_file": "tests/test_calc.py:11",
                        "error_type": "AssertionError",
                        "message": "expected 4 got 5",
                        "traceback": "tests/test_calc.py:11: assert 5 == 4 [0]",
                    }
                ],
            },
        },
    }

    with patch("nex.core.context.CLIContext.client", new=fake_client):
        result = runner.invoke(
            app,
            ["test", "--repo", "11111111-1111-4111-8111-111111111111", "--dispatch"],
        )

    assert result.exit_code == 1
    assert "pytest" in result.output
    assert "test_array[0]" in result.output
    assert "tests/test_calc.py:11" in result.output
    assert "AssertionError" in result.output
    assert "truncated" in result.output.lower()


def test_cli_test_renders_missing_report_notice_without_fabricated_counts() -> None:
    fake_client = MagicMock()
    fake_client.create_run.return_value = {"id": "run-sbx-cli-miss"}
    fake_client.dispatch_run.return_value = {"status": "accepted"}
    fake_client.poll_run_until_complete.return_value = {
        "id": "run-sbx-cli-miss",
        "status": "failed",
        "result": {
            "runtime_profile": "node",
            "command_profile": "vitest",
            "exit_code": 2,
            "cleanup_status": "cleaned",
            "test_report": {
                "report_status": "malformed",
                "report_format": "junit_xml",
                "framework": "vitest",
                "parse_error": "Malformed JUnit XML: unclosed token",
            },
            "stderr_excerpt": "SyntaxError in config",
        },
    }

    with patch("nex.core.context.CLIContext.client", new=fake_client):
        result = runner.invoke(
            app,
            ["test", "--repo", "11111111-1111-4111-8111-111111111111", "--dispatch"],
        )

    assert result.exit_code == 1
    assert "MALFORMED" in result.output
    assert "Total Tests" not in result.output
    assert "SyntaxError in config" in result.output
