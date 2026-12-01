"""Automated unit and integration test suite for CLI repository intelligence commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from nex.core import credentials
from nex.core.exceptions import NexError
from nex.core.exit_codes import ExitCode
from nex.main import NexTyper, app
from typer.testing import CliRunner, Result


class NexCliRunner(CliRunner):
    """Custom test runner emulating NexTyper argument normalization and error handling."""

    def invoke(self, target_app: Any, args: Any = None, **kwargs: Any) -> Result:  # type: ignore[override]
        normalized = NexTyper._normalize_args(list(args or []))
        try:
            return super().invoke(target_app, normalized, catch_exceptions=False, **kwargs)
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


@pytest.fixture(autouse=True)
def clean_credentials_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure clean isolated credential vault for each test."""
    fake_fallback_dir = tmp_path / ".nex"
    fake_fallback_file = fake_fallback_dir / "credentials.json"
    monkeypatch.setattr(credentials, "_has_keyring_backend", lambda: False)
    monkeypatch.setattr(credentials, "FALLBACK_DIR", fake_fallback_dir)
    monkeypatch.setattr(credentials, "FALLBACK_FILE", fake_fallback_file)
    monkeypatch.delenv("NEX_API_KEY", raising=False)
    monkeypatch.delenv("NEX_CLI_TOKEN", raising=False)


def test_repo_help() -> None:
    """Verify nex repo --help lists all 6 intelligence subcommands."""
    result = runner.invoke(app, ["repo", "--help"])
    assert result.exit_code == 0
    assert "index" in result.output
    assert "status" in result.output
    assert "search" in result.output
    assert "symbols" in result.output
    assert "deps" in result.output
    assert "impact" in result.output


def test_repo_unauthenticated() -> None:
    """Executing repo intelligence commands without credentials fails with AUTH_ERROR."""
    result = runner.invoke(app, ["repo", "status"])
    assert result.exit_code == ExitCode.AUTH_ERROR
    assert "Not authenticated" in result.output


@patch("nex.commands.repo._require_auth", return_value="fake-token")
@patch("nex.commands.repo._resolve_repo", return_value={"id": "99999999-9999-9999-9999-999999999999", "name": "test-repo", "full_name": "nex-org/test-repo"})
def test_repo_index_command(
    mock_resolve: MagicMock,
    mock_auth: MagicMock,
) -> None:
    """Verify nex repo index triggers indexing job and supports --json output."""
    credentials.save_credentials(access_token="valid_session_token_123")

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 200
    mock_resp.is_success = True
    mock_resp.content = b'{"status": "ready", "files_indexed": 15, "files_unchanged": 5, "total_symbols": 40, "total_chunks": 25}'
    mock_resp.json.return_value = {
        "status": "ready",
        "files_indexed": 15,
        "files_unchanged": 5,
        "total_symbols": 40,
        "total_chunks": 25,
    }

    with patch.object(httpx.Client, "request", return_value=mock_resp):
        result = runner.invoke(app, ["repo", "index", "--reindex"])
        assert result.exit_code == 0
        assert "REPOSITORY INTELLIGENCE" in result.output
        assert "READY" in result.output
        assert "15" in result.output

        json_result = runner.invoke(app, ["--json", "repo", "index"])
        assert json_result.exit_code == 0
        data = json.loads(json_result.output)
        assert data["data"]["status"] == "ready"


@patch("nex.commands.repo._require_auth", return_value="fake-token")
@patch("nex.commands.repo._resolve_repo", return_value={"id": "99999999-9999-9999-9999-999999999999", "name": "test-repo", "full_name": "nex-org/test-repo"})
def test_repo_status_command(
    mock_resolve: MagicMock,
    mock_auth: MagicMock,
) -> None:
    """Verify nex repo status renders overview and metrics."""
    credentials.save_credentials(access_token="valid_session_token_123")

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 200
    mock_resp.is_success = True
    payload = {
        "repository_id": "99999999-9999-9999-9999-999999999999",
        "repository_name": "test-repo",
        "status": "ready",
        "index_status": "ready",
        "index_version": 2,
        "last_indexed_at": "2026-11-24T10:00:00Z",
        "total_files": 42,
        "indexed_files": 42,
        "total_symbols": 128,
        "total_chunks": 85,
        "discovery_summary": {"languages": {"Python": 42}, "frameworks": ["Django"]},
        "architecture_layers": [{"layer": "api", "count": 10}],
        "circular_dependencies": [],
    }
    mock_resp.content = json.dumps(payload).encode()
    mock_resp.json.return_value = payload

    with patch.object(httpx.Client, "request", return_value=mock_resp):
        result = runner.invoke(app, ["repo", "status"])
        assert result.exit_code == 0
        assert "TEST-REPO" in result.output.upper()
        assert "READY" in result.output
        assert "42" in result.output


@patch("nex.commands.repo._require_auth", return_value="fake-token")
@patch("nex.commands.repo._resolve_repo", return_value={"id": "99999999-9999-9999-9999-999999999999", "name": "test-repo", "full_name": "nex-org/test-repo"})
def test_repo_search_command(
    mock_resolve: MagicMock,
    mock_auth: MagicMock,
) -> None:
    """Verify nex repo search executes hybrid query."""
    credentials.save_credentials(access_token="valid_session_token_123")

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 200
    mock_resp.is_success = True
    payload = {
        "query": "BaseEngine",
        "total": 1,
        "results": [
            {
                "name": "BaseEngine",
                "symbol_type": "class",
                "file_path": "apps/core/models.py",
                "start_line": 10,
                "end_line": 40,
                "score": 0.95,
                "docstring": "Core abstract workflow engine.",
            }
        ],
    }
    mock_resp.content = json.dumps(payload).encode()
    mock_resp.json.return_value = payload

    with patch.object(httpx.Client, "request", return_value=mock_resp):
        result = runner.invoke(app, ["repo", "search", "BaseEngine", "--type", "class"])
        assert result.exit_code == 0
        assert "BaseEngine" in result.output
        assert "apps/core/models.py" in result.output


@patch("nex.commands.repo._require_auth", return_value="fake-token")
@patch("nex.commands.repo._resolve_repo", return_value={"id": "99999999-9999-9999-9999-999999999999", "name": "test-repo", "full_name": "nex-org/test-repo"})
def test_repo_impact_command(
    mock_resolve: MagicMock,
    mock_auth: MagicMock,
) -> None:
    """Verify nex repo impact calculates downstream blast radius."""
    credentials.save_credentials(access_token="valid_session_token_123")

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 200
    mock_resp.is_success = True
    payload = {
        "changed_component": "apps/core/models.py",
        "directly_affected_files": ["apps/api/views.py"],
        "transitively_affected_files": ["apps/services/pipeline.py"],
        "affected_tests": ["tests/test_models.py"],
        "affected_api_boundaries": ["apps/api/views.py"],
        "confidence": "high",
        "evidence": [],
    }
    mock_resp.content = json.dumps(payload).encode()
    mock_resp.json.return_value = payload

    with patch.object(httpx.Client, "request", return_value=mock_resp):
        result = runner.invoke(app, ["repo", "impact", "apps/core/models.py"])
        assert result.exit_code == 0
        assert "CHANGE IMPACT BLAST RADIUS" in result.output
        assert "apps/api/views.py" in result.output
        assert "tests/test_models.py" in result.output


@patch("nex.commands.repo._require_auth", return_value="fake-token")
@patch("nex.commands.repo._resolve_repo", return_value={"id": "99999999-9999-9999-9999-999999999999", "name": "test-repo", "full_name": "nex-org/test-repo"})
def test_repo_search_modes_and_degraded_warning(
    mock_resolve: MagicMock,
    mock_auth: MagicMock,
) -> None:
    """Verify nex repo search supports --mode, --symbol-type, and displays degraded warning cleanly."""
    credentials.save_credentials(access_token="valid_session_token_123")

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 200
    mock_resp.is_success = True
    payload = {
        "query": "verify_jwt_token",
        "retrieval_mode": "hybrid",
        "retrieval_mode_used": "lexical",
        "degraded": True,
        "degraded_reason": "Semantic embedding service unavailable",
        "total": 1,
        "results": [
            {
                "name": "verify_jwt_token",
                "kind": "function",
                "file_path": "apps/auth/jwt.py",
                "start_line": 12,
                "end_line": 34,
                "score": 0.9125,
                "retrieval_source": "lexical",
                "snippet": "def verify_jwt_token(token): ...",
            }
        ],
    }
    mock_resp.content = json.dumps(payload).encode()
    mock_resp.json.return_value = payload

    with patch.object(httpx.Client, "request", return_value=mock_resp) as mock_req:
        result = runner.invoke(
            app,
            ["repo", "search", "verify_jwt_token", "--mode", "hybrid", "--symbol-type", "function", "--dependencies"],
        )
        assert result.exit_code == 0
        assert "Retrieval degraded" in result.output
        assert "verify_jwt_token" in result.output
        assert "apps/auth" in result.output
        assert "12-34" in result.output
        req_params = mock_req.call_args.kwargs["params"]
        assert req_params["mode"] == "hybrid"
        assert req_params["symbol_type"] == "function"
        assert req_params["include_dependencies"] == "true"

        json_result = runner.invoke(
            app,
            ["--json", "repo", "search", "verify_jwt_token", "--mode", "lexical"],
        )
        assert json_result.exit_code == 0
        parsed = json.loads(json_result.output)
        assert parsed["data"]["degraded"] is True
        assert parsed["data"]["results"][0]["file_path"] == "apps/auth/jwt.py"


@patch("nex.commands.repo._require_auth", return_value="fake-token")
@patch("nex.commands.repo._resolve_repo", return_value={"id": "99999999-9999-9999-9999-999999999999", "name": "test-repo", "full_name": "nex-org/test-repo"})
@patch("nex.commands.repo.collect_safe_context")
def test_repo_index_fails_loudly_on_failed_status(
    mock_collect: MagicMock,
    mock_resolve: MagicMock,
    mock_auth: MagicMock,
) -> None:
    """Verify nex repo index passes inventory_complete and exits non-zero if backend/runtime reports failed."""
    credentials.save_credentials(access_token="valid_session_token_123")
    mock_collect.return_value = {
        "file_samples": [{"path": "app.py", "content": "x = 1", "size": 5}],
        "manifests": {},
        "file_inventory": ["app.py"],
        "inventory_complete": True,
        "commit_sha": "abc",
        "git_branch": "main",
    }

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 200
    mock_resp.is_success = True
    failed_payload = {
        "repository_id": "99999999-9999-9999-9999-999999999999",
        "status": "failed",
        "error_message": "OpenAI API authentication failed",
    }
    mock_resp.content = json.dumps(failed_payload).encode()
    mock_resp.json.return_value = failed_payload

    with patch.object(httpx.Client, "request", return_value=mock_resp) as mock_req:
        result = runner.invoke(app, ["repo", "index"])
        assert result.exit_code != 0
        assert "Repository indexing failed" in result.output
        assert mock_req.call_args.kwargs["json"]["inventory_complete"] is True
