"""Tests for 'nex runs' CLI commands: list, show, cancel."""

from unittest.mock import patch

from nex.client.exceptions import NexClientAuthError, NexClientResponseError
from nex.main import app
from typer.testing import CliRunner

runner = CliRunner()

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

MOCK_RUN_LIST = [
    {
        "id": "aaaaaaaa-0000-0000-0000-000000000001",
        "command": "inspect",
        "status": "completed",
        "target_path": "apps/backend",
        "duration_seconds": 42.3,
        "created_at": "2026-11-21T10:00:00Z",
        "is_cancellable": False,
    },
    {
        "id": "bbbbbbbb-0000-0000-0000-000000000002",
        "command": "review",
        "status": "running",
        "target_path": "",
        "duration_seconds": None,
        "created_at": "2026-11-21T10:05:00Z",
        "is_cancellable": True,
    },
]

MOCK_RUN_DETAIL = {
    "id": "aaaaaaaa-0000-0000-0000-000000000001",
    "command": "inspect",
    "title": "Inspect repository",
    "task_description": "Full codebase inspection",
    "status": "completed",
    "source": "cli",
    "target_path": "apps/backend",
    "commit_sha": "abc12345",
    "duration_seconds": 42.3,
    "is_cancellable": False,
    "is_terminal": True,
    "created_at": "2026-11-21T10:00:00Z",
    "started_at": "2026-11-21T10:00:05Z",
    "completed_at": "2026-11-21T10:00:47Z",
    "result": {
        "summary": "Well-structured modular Django monolith.",
        "architecture_type": "modular_monolith",
        "assessment": {
            "maintainability_score": 85,
            "readiness_for_automation": 78,
        },
    },
    "error": None,
}

MOCK_RUN_RUNNING = {
    "id": "bbbbbbbb-0000-0000-0000-000000000002",
    "command": "inspect",
    "title": "Inspect running",
    "task_description": "Running inspection",
    "status": "running",
    "source": "cli",
    "target_path": "",
    "duration_seconds": None,
    "is_cancellable": True,
    "is_terminal": False,
    "created_at": "2026-11-21T10:05:00Z",
    "started_at": "2026-11-21T10:05:03Z",
    "completed_at": None,
    "result": None,
    "error": None,
}

MOCK_TELEMETRY = {
    "run_id": "aaaaaaaa-0000-0000-0000-000000000001",
    "status": "completed",
    "duration_seconds": 42.3,
    "total_events": 24,
    "latest_sequence": 23,
    "current_stage": "synthesis",
    "current_node": "report_generator",
    "total_tokens": 3800,
    "prompt_tokens": 2600,
    "completion_tokens": 1200,
    "models_used": ["gemini-2.0-flash"],
    "stages": [],
    "warning_count": 0,
    "error_count": 0,
}

MOCK_EVENTS_RESP = {
    "run_id": "aaaaaaaa-0000-0000-0000-000000000001",
    "total": 3,
    "latest_sequence": 2,
    "events": [
        {
            "id": "ev-1",
            "sequence": 0,
            "event_type": "workflow.started",
            "stage": "discovery",
            "node": "file_discoverer",
            "severity": "info",
            "message": "Workflow started",
            "created_at": "2026-11-21T10:00:05Z",
        },
        {
            "id": "ev-2",
            "sequence": 1,
            "event_type": "workflow.node.completed",
            "stage": "discovery",
            "node": "file_discoverer",
            "severity": "info",
            "message": "File discovery complete",
            "created_at": "2026-11-21T10:00:10Z",
        },
        {
            "id": "ev-3",
            "sequence": 2,
            "event_type": "run.completed",
            "stage": "synthesis",
            "node": "report_generator",
            "severity": "info",
            "message": "Run completed",
            "created_at": "2026-11-21T10:00:47Z",
        },
    ],
}

MOCK_CANCEL_RESP = {
    "id": "bbbbbbbb-0000-0000-0000-000000000002",
    "status": "cancellation_requested",
    "message": "Cancellation has been requested for this run.",
}


# ---------------------------------------------------------------------------
# nex runs list
# ---------------------------------------------------------------------------


def test_runs_list_basic() -> None:
    """List shows runs table when runs are returned."""
    with patch("nex.client.django.NexDjangoClient.get_runs", return_value=MOCK_RUN_LIST):
        result = runner.invoke(app, ["runs", "list"])
    assert result.exit_code == 0
    assert "AGENT TASK RUNS" in result.stdout
    assert "aaaaaaaa" in result.stdout
    assert "inspect" in result.stdout.lower()
    assert "completed" in result.stdout.lower()


def test_runs_list_empty() -> None:
    """Empty list shows info message, no 404 stub."""
    with patch("nex.client.django.NexDjangoClient.get_runs", return_value=[]):
        result = runner.invoke(app, ["runs", "list"])
    assert result.exit_code == 0
    assert "No task runs recorded" in result.stdout
    # Must NOT contain the old 404 stub message
    assert "endpoint_pending" not in result.stdout
    assert "not yet registered" not in result.stdout


def test_runs_list_status_filter() -> None:
    """--status filter passes the value to client.get_runs."""
    with patch("nex.client.django.NexDjangoClient.get_runs") as mock_get:
        mock_get.return_value = []
        runner.invoke(app, ["runs", "list", "--status", "running"])
    mock_get.assert_called_once_with(limit=10, status="running", command=None)


def test_runs_list_command_filter() -> None:
    """--command filter passes the value to client.get_runs."""
    with patch("nex.client.django.NexDjangoClient.get_runs") as mock_get:
        mock_get.return_value = MOCK_RUN_LIST[:1]
        runner.invoke(app, ["runs", "list", "--command", "inspect"])
    mock_get.assert_called_once_with(limit=10, status=None, command="inspect")


def test_runs_list_json() -> None:
    """--json outputs valid JSON envelope with runs array."""
    with patch("nex.client.django.NexDjangoClient.get_runs", return_value=MOCK_RUN_LIST):
        result = runner.invoke(app, ["--json", "runs", "list"])
    assert result.exit_code == 0
    assert '"command": "runs list"' in result.stdout
    assert '"runs"' in result.stdout
    assert "aaaaaaaa" in result.stdout


# ---------------------------------------------------------------------------
# nex runs show
# ---------------------------------------------------------------------------


def test_runs_show_completed_with_report() -> None:
    """show displays run header, telemetry, events, and report summary for completed run."""
    run_id = str(MOCK_RUN_DETAIL["id"])
    with (
        patch("nex.client.django.NexDjangoClient.get_run", return_value=MOCK_RUN_DETAIL),
        patch("nex.client.django.NexDjangoClient.get_run_telemetry", return_value=MOCK_TELEMETRY),
        patch("nex.client.django.NexDjangoClient.get_run_events", return_value=MOCK_EVENTS_RESP),
    ):
        result = runner.invoke(app, ["runs", "show", run_id])
    assert result.exit_code == 0
    assert "RUN DETAIL" in result.stdout
    assert "INSPECT" in result.stdout
    assert "COMPLETED" in result.stdout
    # Telemetry
    assert "3800" in result.stdout
    assert "gemini-2.0-flash" in result.stdout
    # Recent events table
    assert "RECENT EVENTS (LAST 3)" in result.stdout
    assert "discovery" in result.stdout
    assert "synthesis" in result.stdout
    # Report summary
    assert "Well-structured modular Django monolith." in result.stdout
    assert "85/100" in result.stdout


def test_runs_show_running() -> None:
    """show displays running run without report summary."""
    run_id = str(MOCK_RUN_RUNNING["id"])
    with (
        patch("nex.client.django.NexDjangoClient.get_run", return_value=MOCK_RUN_RUNNING),
        patch("nex.client.django.NexDjangoClient.get_run_telemetry", return_value=MOCK_TELEMETRY),
        patch("nex.client.django.NexDjangoClient.get_run_events", return_value={"events": []}),
    ):
        result = runner.invoke(app, ["runs", "show", run_id])
    assert result.exit_code == 0
    assert "RUNNING" in result.stdout
    # No report summary for running run
    assert "Inspection Report Summary" not in result.stdout


def test_runs_show_not_found() -> None:
    """show exits non-zero with clean error when run not found."""
    with patch(
        "nex.client.django.NexDjangoClient.get_run",
        side_effect=NexClientResponseError("Not found", status_code=404),
    ):
        result = runner.invoke(app, ["runs", "show", "nonexistent-id"])
    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_runs_show_json() -> None:
    """show --json outputs combined run, telemetry, and events dict."""
    run_id = str(MOCK_RUN_DETAIL["id"])
    with (
        patch("nex.client.django.NexDjangoClient.get_run", return_value=MOCK_RUN_DETAIL),
        patch("nex.client.django.NexDjangoClient.get_run_telemetry", return_value=MOCK_TELEMETRY),
        patch("nex.client.django.NexDjangoClient.get_run_events", return_value=MOCK_EVENTS_RESP),
    ):
        result = runner.invoke(app, ["--json", "runs", "show", run_id])
    assert result.exit_code == 0
    assert '"command": "runs show"' in result.stdout
    assert '"run"' in result.stdout
    assert '"telemetry"' in result.stdout
    assert '"recent_events"' in result.stdout


# ---------------------------------------------------------------------------
# nex runs cancel
# ---------------------------------------------------------------------------


def test_runs_cancel_success() -> None:
    """cancel calls cancel_run and shows confirmation for a cancellable run."""
    run_id = str(MOCK_RUN_RUNNING["id"])
    with (
        patch("nex.client.django.NexDjangoClient.get_run", return_value=MOCK_RUN_RUNNING),
        patch("nex.client.django.NexDjangoClient.cancel_run", return_value=MOCK_CANCEL_RESP) as mock_cancel,
    ):
        result = runner.invoke(app, ["runs", "cancel", run_id])
    assert result.exit_code == 0
    mock_cancel.assert_called_once_with(run_id)
    assert "Cancellation requested" in result.stdout
    assert "bbbbbbbb" in result.stdout


def test_runs_cancel_non_cancellable() -> None:
    """cancel exits non-zero without calling cancel_run if is_cancellable is False."""
    run_id = str(MOCK_RUN_DETAIL["id"])
    with (
        patch("nex.client.django.NexDjangoClient.get_run", return_value=MOCK_RUN_DETAIL),
        patch("nex.client.django.NexDjangoClient.cancel_run") as mock_cancel,
    ):
        result = runner.invoke(app, ["runs", "cancel", run_id])
    assert result.exit_code != 0
    mock_cancel.assert_not_called()
    assert "cannot be cancelled" in result.output.lower()


def test_runs_cancel_not_found() -> None:
    """cancel exits non-zero with clean error when run not found."""
    with patch(
        "nex.client.django.NexDjangoClient.get_run",
        side_effect=NexClientResponseError("Not found", status_code=404),
    ):
        result = runner.invoke(app, ["runs", "cancel", "nonexistent-id"])
    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_runs_cancel_json() -> None:
    """cancel --json outputs the cancel response dict."""
    run_id = str(MOCK_RUN_RUNNING["id"])
    with (
        patch("nex.client.django.NexDjangoClient.get_run", return_value=MOCK_RUN_RUNNING),
        patch("nex.client.django.NexDjangoClient.cancel_run", return_value=MOCK_CANCEL_RESP),
    ):
        result = runner.invoke(app, ["--json", "runs", "cancel", run_id])
    assert result.exit_code == 0
    assert '"command": "runs cancel"' in result.stdout
    assert "cancellation_requested" in result.stdout


def test_runs_cancel_non_cancellable_json() -> None:
    """cancel --json exits non-zero with error envelope when run is not cancellable."""
    run_id = str(MOCK_RUN_DETAIL["id"])
    with (
        patch("nex.client.django.NexDjangoClient.get_run", return_value=MOCK_RUN_DETAIL),
        patch("nex.client.django.NexDjangoClient.cancel_run") as mock_cancel,
    ):
        result = runner.invoke(app, ["--json", "runs", "cancel", run_id])
    assert result.exit_code != 0
    mock_cancel.assert_not_called()
    assert '"error"' in result.stdout


def test_runs_cancel_auth_error() -> None:
    """cancel exits non-zero when authentication fails."""
    with patch(
        "nex.client.django.NexDjangoClient.get_run",
        side_effect=NexClientAuthError("Token expired"),
    ):
        result = runner.invoke(app, ["runs", "cancel", "some-run-id"])
    assert result.exit_code != 0
