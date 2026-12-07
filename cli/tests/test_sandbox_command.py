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
