"""
NEX CLI — Live Monitoring & Event Streaming Tests (Phase 5).

Tests nex runs events command, DjangoClient.stream_run_events, and inspect progress.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

from nex.client.django import NexDjangoClient
from nex.core.exceptions import NexError
from nex.main import NexTyper, app
from typer.testing import CliRunner, Result


class NexCliRunner(CliRunner):
    """Custom test runner emulating NexTyper argument normalization."""

    def invoke(self, app: Any, args: Any = None, **kwargs: Any) -> Result:  # type: ignore[override]
        normalized = NexTyper._normalize_args(list(args or []))
        try:
            return super().invoke(app, normalized, catch_exceptions=False, **kwargs)
        except NexError as err:
            msg = f"✕ ERROR: {err.message}\n"
            return Result(
                runner=self,
                stdout_bytes=msg.encode(),
                stderr_bytes=b"",
                output_bytes=msg.encode(),
                return_value=None,
                exit_code=err.exit_code,
                exception=err,
            )


runner = NexCliRunner()


def test_runs_events_historical_list() -> None:
    mock_events_resp = {
        "run_id": "run-test-123",
        "total": 2,
        "latest_sequence": 2,
        "events": [
            {
                "sequence": 1,
                "event_type": "workflow.node.started",
                "stage": "discovery",
                "node": "discover_repository",
                "severity": "info",
                "message": "Starting discovery",
            },
            {
                "sequence": 2,
                "event_type": "workflow.node.completed",
                "stage": "discovery",
                "node": "discover_repository",
                "severity": "info",
                "message": "Discovery done",
            },
        ],
    }

    with patch.object(NexDjangoClient, "get_run_events", return_value=mock_events_resp):
        result = runner.invoke(app, ["runs", "events", "run-test-123"])
        assert result.exit_code == 0
        assert "run-test" in result.output.lower()
        assert "EXECUTION AUDIT TRAIL" in result.output


def test_runs_events_live_follow() -> None:
    mock_stream = iter(
        [
            {
                "sequence": 1,
                "event_type": "workflow.node.started",
                "stage": "discovery",
                "node": "discover_repository",
                "message": "Starting discovery",
            },
            {
                "sequence": 2,
                "event_type": "workflow.node.completed",
                "stage": "discovery",
                "node": "discover_repository",
                "message": "Completed discovery",
            },
        ]
    )

    with patch.object(NexDjangoClient, "stream_run_events", return_value=mock_stream):
        result = runner.invoke(app, ["runs", "events", "run-test-123", "-f"])
        assert result.exit_code == 0
        assert "live stream: run run-test" in result.output.lower()
        assert "Starting discovery" in result.output


def test_client_stream_run_events_parsing() -> None:
    client = NexDjangoClient(base_url="http://localhost:8000/api/v1")

    sse_lines = [
        "id: 1",
        "event: workflow.node.started",
        'data: {"stage": "discovery", "node": "discover_repository", "message": "Starting discovery"}',
        "",
        "id: 2",
        "event: workflow.node.completed",
        'data: {"stage": "discovery", "node": "discover_repository", "duration_ms": 125.0}',
        "",
        "event: close",
        'data: {"reason": "terminal_state", "status": "completed"}',
        "",
    ]

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.iter_lines.return_value = sse_lines

    mock_stream_context = MagicMock()
    mock_stream_context.__enter__.return_value = mock_resp
    mock_stream_context.__exit__.return_value = None

    with patch("httpx.Client.stream", return_value=mock_stream_context):
        events = list(client.stream_run_events("run-stream-id"))

        assert len(events) == 3
        assert events[0]["sequence"] == 1
        assert events[0]["event_type"] == "workflow.node.started"
        assert events[0]["stage"] == "discovery"

        assert events[1]["sequence"] == 2
        assert events[1]["event_type"] == "workflow.node.completed"

        assert events[2]["event_type"] == "close"
