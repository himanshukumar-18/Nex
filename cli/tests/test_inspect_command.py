"""Tests for the 'nex inspect' CLI command."""

from pathlib import Path
from unittest.mock import patch

from nex.client.exceptions import NexClientAuthError, NexClientNetworkError
from nex.main import app
from typer.testing import CliRunner

runner = CliRunner()


def test_inspect_dry_run_terminal_output(tmp_path: Path) -> None:
    """Test nex inspect --dry-run prints plan without contacting backend."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'dry-run-test'\n")
    (tmp_path / "README.md").write_text("# Dry Run\n")

    result = runner.invoke(app, ["--path", str(tmp_path), "inspect", "--dry-run"])
    assert result.exit_code == 0
    assert "REPOSITORY INSPECTION PLAN (DRY RUN)" in result.stdout
    assert "PLANNED INSPECTION SCOPE" in result.stdout
    assert "Dry run complete" in result.stdout


def test_inspect_dry_run_json_output(tmp_path: Path) -> None:
    """Test nex inspect --dry-run --json emits JSON payload."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'dry-run-json'\n")

    result = runner.invoke(
        app, ["--path", str(tmp_path), "--json", "inspect", "--dry-run"]
    )
    assert result.exit_code == 0
    assert '"command": "inspect_dry_run"' in result.stdout
    assert '"dry_run": true' in result.stdout


def test_inspect_scoped_path_dry_run(tmp_path: Path) -> None:
    """Test nex inspect --path <subpath> --dry-run scopes to subdirectory."""
    sub = tmp_path / "apps" / "backend"
    sub.mkdir(parents=True)
    (sub / "main.py").write_text("print('hello')\n")

    result = runner.invoke(
        app, ["--path", str(tmp_path), "inspect", "--path", "apps/backend", "--dry-run"]
    )
    assert result.exit_code == 0
    assert "apps/backend" in result.stdout


def test_inspect_path_traversal_rejection(tmp_path: Path) -> None:
    """Test path traversal outside repo root is rejected with error."""
    result = runner.invoke(
        app, ["--path", str(tmp_path), "inspect", "--path", "../../etc"]
    )
    assert result.exit_code != 0
    assert "Path traversal detected" in result.stdout or "Path traversal detected" in str(result.exception)


def test_inspect_end_to_end_mocked_success(tmp_path: Path) -> None:
    """Test nex inspect calls create, upload, dispatch, and poll."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'e2e-test'\n")

    mock_report = {
        "schema_version": "1.0.0",
        "command": "inspect",
        "target_path": "",
        "summary": "Repository is well structured.",
        "technologies": [
            {"name": "Python", "category": "language", "version": "3.12", "source": "pyproject.toml"},
            {"name": "FastAPI", "category": "framework", "version": "0.115.0", "source": "pyproject.toml"},
        ],
        "architecture_type": "modular_monolith",
        "architecture_description": "Clean decoupled service architecture.",
        "key_components": [
            {"name": "backend", "file_count": 10, "description": "Backend API"}
        ],
        "findings": [
            {"id": "SEC-001", "severity": "info", "title": "Secure headers configured", "evidence": []}
        ],
        "assessment": {
            "strengths": ["High maintainability"],
            "risks": [],
            "maintainability_score": 88,
            "readiness_for_automation": 82,
            "next_recommended_actions": ["Keep building"],
        },
    }

    with patch("nex.client.django.NexDjangoClient.create_run") as mock_create, \
         patch("nex.client.django.NexDjangoClient.upload_run_context") as mock_upload, \
         patch("nex.client.django.NexDjangoClient.dispatch_run") as mock_dispatch, \
         patch("nex.client.django.NexDjangoClient.poll_run_until_complete") as mock_poll:

        mock_create.return_value = {"id": "run-mock-123", "status": "queued"}
        mock_upload.return_value = {"status": "uploaded"}
        mock_dispatch.return_value = {"status": "running"}
        mock_poll.return_value = {
            "id": "run-mock-123",
            "status": "completed",
            "result": mock_report,
        }

        result = runner.invoke(app, ["--path", str(tmp_path), "inspect"])
        assert result.exit_code == 0
        mock_create.assert_called_once()
        mock_upload.assert_called_once()
        mock_dispatch.assert_called_once()
        mock_poll.assert_called_once()

        assert "Repository is well structured." in result.stdout
        assert "DETECTED TECHNOLOGIES" in result.stdout
        assert "Python" in result.stdout
        assert "FastAPI" in result.stdout
        assert "88/100" in result.stdout


def test_inspect_json_mode(tmp_path: Path) -> None:
    """Test nex inspect --json outputs report payload."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'e2e-json'\n")

    mock_report = {
        "schema_version": "1.0.0",
        "command": "inspect",
        "summary": "JSON inspection test",
        "technologies": [],
        "findings": [],
        "assessment": {"maintainability_score": 90},
    }

    with patch("nex.client.django.NexDjangoClient.create_run", return_value={"id": "run-json-1", "status": "queued"}), \
         patch("nex.client.django.NexDjangoClient.upload_run_context", return_value={"status": "uploaded"}), \
         patch("nex.client.django.NexDjangoClient.dispatch_run", return_value={"status": "running"}), \
         patch("nex.client.django.NexDjangoClient.poll_run_until_complete", return_value={"id": "run-json-1", "status": "completed", "result": mock_report}):

        result = runner.invoke(app, ["--path", str(tmp_path), "--json", "inspect"])
        assert result.exit_code == 0
        assert '"schema_version": "1.0.0"' in result.stdout
        assert '"summary": "JSON inspection test"' in result.stdout


def test_inspect_auth_error_handling(tmp_path: Path) -> None:
    """Test auth errors show login suggestion."""
    (tmp_path / "main.py").write_text("print(1)\n")

    with patch("nex.client.django.NexDjangoClient.create_run", side_effect=NexClientAuthError("Token expired")):
        result = runner.invoke(app, ["--path", str(tmp_path), "inspect"])
        assert result.exit_code != 0
        assert "Authentication failed" in result.output or "Token expired" in result.output


def test_inspect_network_error_handling(tmp_path: Path) -> None:
    """Test network connection error displays backend connection suggestion."""
    (tmp_path / "main.py").write_text("print(1)\n")

    with patch("nex.client.django.NexDjangoClient.create_run", side_effect=NexClientNetworkError("Connection refused")):
        result = runner.invoke(app, ["--path", str(tmp_path), "inspect"])
        assert result.exit_code != 0
        assert "Backend communication failure" in result.output or "Connection refused" in result.output
