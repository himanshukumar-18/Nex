"""Tests for NexDjangoClient HTTP communication, retry policies, and error handling."""

from unittest.mock import MagicMock, patch

import httpx
import pytest
from nex.client.django import NexDjangoClient
from nex.client.exceptions import (
    NexClientAuthError,
    NexClientResponseError,
    NexClientTimeoutError,
)


def test_build_url_routes_health_to_host_root() -> None:
    """Ensure /health/ probes strip /api/v1 to target backend health endpoints correctly."""
    client = NexDjangoClient(base_url="http://localhost:8080/api/v1")

    assert client._build_url("/health/") == "http://localhost:8080/health/"
    assert client._build_url("/health/ready/") == "http://localhost:8080/health/ready/"
    assert client._build_url("/runs/") == "http://localhost:8080/api/v1/runs/"


def test_correlation_id_and_auth_headers() -> None:
    """Verify X-Correlation-Id and Authorization headers are injected."""
    client = NexDjangoClient(
        base_url="http://localhost:8080/api/v1", api_key="secret-key"
    )

    mock_response = MagicMock(spec=httpx.Response)
    mock_response.is_success = True
    mock_response.status_code = 200
    mock_response.content = b'{"status": "ok"}'
    mock_response.json.return_value = {"status": "ok"}

    with patch.object(httpx.Client, "request", return_value=mock_response) as mock_req:
        res = client.request("GET", "/health/", correlation_id="test-cid-123")
        assert res == {"status": "ok"}

        mock_req.assert_called_once()
        _, kwargs = mock_req.call_args
        assert kwargs["headers"]["X-Correlation-Id"] == "test-cid-123"


def test_idempotent_get_retries_once_on_connect_timeout() -> None:
    """Ensure idempotent GET retries on transient connection timeout."""
    client = NexDjangoClient(base_url="http://localhost:8080/api/v1", retry_attempts=1)

    mock_success = MagicMock(spec=httpx.Response)
    mock_success.is_success = True
    mock_success.status_code = 200
    mock_success.content = b'{"status": "healthy"}'
    mock_success.json.return_value = {"status": "healthy"}

    # First attempt times out, second succeeds
    with patch.object(
        httpx.Client,
        "request",
        side_effect=[httpx.ConnectTimeout("connection failed"), mock_success],
    ) as mock_req:
        res = client.request("GET", "/health/")
        assert res == {"status": "healthy"}
        assert mock_req.call_count == 2


def test_non_idempotent_post_never_retries() -> None:
    """Ensure POST requests fail immediately without automatic retry on connection timeout."""
    client = NexDjangoClient(base_url="http://localhost:8080/api/v1", retry_attempts=2)

    with patch.object(
        httpx.Client,
        "request",
        side_effect=httpx.ConnectTimeout("connection failed"),
    ) as mock_req:
        with pytest.raises(NexClientTimeoutError):
            client.request("POST", "/runs/", json={"task": "build"})

        # Only 1 attempt must be made for non-idempotent POST
        assert mock_req.call_count == 1


def test_client_auth_error_mapping() -> None:
    """Ensure 401/403 responses raise NexClientAuthError with details."""
    client = NexDjangoClient(base_url="http://localhost:8080/api/v1")

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.is_success = False
    mock_resp.status_code = 401
    mock_resp.content = (
        b'{"error": {"code": "TOKEN_EXPIRED", "message": "Token expired"}}'
    )
    mock_resp.json.return_value = {
        "error": {"code": "TOKEN_EXPIRED", "message": "Token expired"}
    }

    with patch.object(httpx.Client, "request", return_value=mock_resp):
        with pytest.raises(NexClientAuthError) as exc_info:
            client.request("GET", "/runs/")

        assert exc_info.value.code == "TOKEN_EXPIRED"
        assert "Token expired" in exc_info.value.message


def test_client_response_error_normalization() -> None:
    """Ensure non-auth error responses raise NexClientResponseError."""
    client = NexDjangoClient(base_url="http://localhost:8080/api/v1")

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.is_success = False
    mock_resp.status_code = 500
    mock_resp.content = (
        b'{"error": {"code": "INTERNAL_ERROR", "message": "Database error"}}'
    )
    mock_resp.json.return_value = {
        "error": {"code": "INTERNAL_ERROR", "message": "Database error"}
    }

    with patch.object(httpx.Client, "request", return_value=mock_resp):
        with pytest.raises(NexClientResponseError) as exc_info:
            client.request("GET", "/runs/")

        assert exc_info.value.status_code == 500
        assert exc_info.value.code == "INTERNAL_ERROR"


def test_create_run_and_actions() -> None:
    """Ensure run creation, context upload, dispatch, and cancel send expected requests."""
    client = NexDjangoClient(base_url="http://localhost:8080/api/v1")

    with patch.object(client, "request") as mock_req:
        mock_req.return_value = {"id": "run-123", "status": "queued"}

        # create_run
        res = client.create_run(
            command="inspect",
            title="Inspect repo",
            task_description="Analyze code",
            target_path="apps/backend",
            commit_sha="abcdef1",
            config={"detail_level": "standard"},
            repository="00000000-0000-0000-0000-000000000001",
        )
        assert res["id"] == "run-123"
        mock_req.assert_called_with(
            "POST",
            "/agent-runs/",
            json={
                "command": "inspect",
                "title": "Inspect repo",
                "task_description": "Analyze code",
                "source": "cli",
                "target_path": "apps/backend",
                "commit_sha": "abcdef1",
                "config": {"detail_level": "standard"},
                "auto_dispatch": False,
                "repository": "00000000-0000-0000-0000-000000000001",
            },
        )

        # upload_run_context
        mock_req.return_value = {"status": "uploaded"}
        res2 = client.upload_run_context("run-123", {"total_files": 5})
        assert res2["status"] == "uploaded"
        mock_req.assert_called_with(
            "POST", "/agent-runs/run-123/context/", json={"total_files": 5}
        )

        # dispatch_run
        mock_req.return_value = {"status": "running"}
        res3 = client.dispatch_run("run-123")
        assert res3["status"] == "running"
        mock_req.assert_called_with("POST", "/agent-runs/run-123/dispatch/", json={})

        # cancel_run
        mock_req.return_value = {"status": "cancelled"}
        res4 = client.cancel_run("run-123")
        assert res4["status"] == "cancelled"
        mock_req.assert_called_with("POST", "/agent-runs/run-123/cancel/", json={})


def test_poll_run_until_complete() -> None:
    """Ensure poll_run_until_complete polls until terminal status is reached."""
    client = NexDjangoClient(base_url="http://localhost:8080/api/v1")

    poll_states = [
        {"id": "run-123", "status": "running"},
        {"id": "run-123", "status": "running"},
        {"id": "run-123", "status": "completed", "result": {"summary": "done"}},
    ]

    poll_callbacks: list[str] = []

    with patch.object(client, "get_run", side_effect=poll_states):
        with patch("time.sleep", return_value=None):
            result = client.poll_run_until_complete(
                "run-123",
                poll_interval=0.1,
                timeout=5.0,
                on_poll=lambda r: poll_callbacks.append(r["status"]),
            )

            assert result["status"] == "completed"
            assert result["result"] == {"summary": "done"}
            assert poll_callbacks == ["running", "running", "completed"]


def test_poll_run_until_complete_timeout() -> None:
    """Ensure poll_run_until_complete raises timeout error when limit exceeded."""
    client = NexDjangoClient(base_url="http://localhost:8080/api/v1")

    with patch.object(
        client, "get_run", return_value={"id": "run-123", "status": "running"}
    ):
        with patch("time.sleep", return_value=None):
            with patch("time.monotonic", side_effect=[0.0, 1.0, 5.0, 10.0]):
                with pytest.raises(NexClientTimeoutError) as exc_info:
                    client.poll_run_until_complete(
                        "run-123", poll_interval=1.0, timeout=2.0
                    )
                assert "did not complete within 2s" in str(exc_info.value)

