"""NEX Django API Gateway Client.

Provides synchronous HTTP communication with the Django backend.
Enforces explicit timeouts, connection pooling, correlation ID tracking,
idempotent retries, and normalized error mapping.
"""

import json
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager
from typing import Any

import httpx

from nex.client.contracts import BackendHealthStatus
from nex.client.exceptions import (
    NexClientAuthError,
    NexClientError,
    NexClientMalformedResponseError,
    NexClientNetworkError,
    NexClientResponseError,
    NexClientTimeoutError,
)
from nex.core.credentials import get_stored_token

DEFAULT_CONNECT_TIMEOUT: float = 5.0
DEFAULT_READ_TIMEOUT: float = 15.0
DEFAULT_WRITE_TIMEOUT: float = 10.0
DEFAULT_POOL_TIMEOUT: float = 5.0


class NexDjangoClient(AbstractContextManager["NexDjangoClient"]):
    """Synchronous HTTP client for interacting with the Django Core Backend."""

    def __init__(
        self,
        base_url: str = "http://localhost:8080/api/v1",
        *,
        api_key: str | None = None,
        timeout_seconds: float = DEFAULT_READ_TIMEOUT,
        retry_attempts: int = 1,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.retry_attempts = max(0, retry_attempts)

        self._timeout = httpx.Timeout(
            connect=DEFAULT_CONNECT_TIMEOUT,
            read=timeout_seconds,
            write=DEFAULT_WRITE_TIMEOUT,
            pool=DEFAULT_POOL_TIMEOUT,
        )

        self._limits = httpx.Limits(
            max_keepalive_connections=5,
            max_connections=10,
            keepalive_expiry=30.0,
        )

        self._client: httpx.Client | None = None

    def _build_headers(self, accept: str = "application/json") -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": "nex-cli/0.1.0",
        }
        token = self.api_key or get_stored_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _get_client(self) -> httpx.Client:
        """Lazily initialize client instance."""
        if self._client is None or self._client.is_closed:
            headers = self._build_headers()
            self._client = httpx.Client(
                timeout=self._timeout,
                limits=self._limits,
                headers=headers,
                follow_redirects=False,
            )
        return self._client

    def close(self) -> None:
        """Close connection pool cleanly."""
        if self._client and not self._client.is_closed:
            self._client.close()
            self._client = None

    def __enter__(self) -> "NexDjangoClient":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _build_url(self, path: str) -> str:
        """Construct full URL ensuring clean formatting."""
        clean_path = path if path.startswith("/") else f"/{path}"
        if clean_path.startswith("/health"):
            host_base = self.base_url.split("/api")[0]
            return f"{host_base}{clean_path}"
        return f"{self.base_url}{clean_path}"

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute HTTP request with correlation tracking and error normalization.

        Idempotent methods (GET, HEAD) retry up to retry_attempts times on transient connect errors.
        Non-idempotent methods (POST, PUT, DELETE, PATCH) NEVER retry automatically.
        """
        method_upper = method.upper()
        cid = correlation_id or f"nex-cli-{uuid.uuid4()}"
        headers = {"X-Correlation-Id": cid}
        url = self._build_url(path)
        client = self._get_client()

        is_idempotent = method_upper in {"GET", "HEAD", "OPTIONS"}
        max_attempts = (1 + self.retry_attempts) if is_idempotent else 1
        current_attempt = 0

        while current_attempt < max_attempts:
            current_attempt += 1
            try:
                response = client.request(
                    method=method_upper,
                    url=url,
                    params=params,
                    json=json,
                    headers=headers,
                )
                return self._handle_response(response, method_upper, path)

            except httpx.ConnectTimeout as err:
                if is_idempotent and current_attempt < max_attempts:
                    time.sleep(0.1)
                    continue
                raise NexClientTimeoutError(
                    f"Connection timed out connecting to NEX backend on {method_upper} {path}",
                    detail=str(err),
                ) from err

            except httpx.ReadTimeout as err:
                raise NexClientTimeoutError(
                    f"Read timeout after {self.timeout_seconds}s waiting for NEX backend response",
                    detail=str(err),
                ) from err

            except (httpx.ConnectError, httpx.NetworkError) as err:
                if is_idempotent and current_attempt < max_attempts:
                    time.sleep(0.1)
                    continue
                raise NexClientNetworkError(
                    f"Network error connecting to NEX backend: {err}",
                    detail=str(err),
                ) from err

            except httpx.HTTPError as err:
                raise NexClientError(
                    f"HTTP transport failure communicating with NEX backend: {err}",
                    detail=str(err),
                ) from err

        raise NexClientNetworkError(
            f"Failed to connect to NEX backend on {method_upper} {path} after {max_attempts} attempts."
        )

    def _handle_response(
        self,
        response: httpx.Response,
        method: str,
        path: str,
    ) -> dict[str, Any]:
        """Normalize response and handle error envelopes."""
        status_code = response.status_code

        # Attempt to parse JSON body
        body_data: dict[str, Any] = {}
        if response.content:
            try:
                body_data = response.json()
            except Exception as err:
                if not response.is_success:
                    raise NexClientMalformedResponseError(
                        f"NEX backend returned HTTP {status_code} with non-JSON body on {method} {path}",
                        detail=response.text[:200],
                    ) from err
                body_data = {"raw": response.text}

        if response.is_success:
            return body_data

        # Extract normalized error details if present
        error_dict = body_data.get("error", {})
        code = error_dict.get("code") if isinstance(error_dict, dict) else None
        message = (
            error_dict.get("message")
            if isinstance(error_dict, dict)
            else body_data.get("message")
            or body_data.get("detail")
            or f"HTTP {status_code}"
        )
        detail = error_dict.get("detail") if isinstance(error_dict, dict) else None

        if status_code in {401, 403}:
            raise NexClientAuthError(
                f"Authentication failed ({message}) on {method} {path}",
                code=code or "AUTHENTICATION_FAILED",
                detail=detail,
            )

        raise NexClientResponseError(
            f"NEX backend error ({code or status_code}): {message}",
            status_code=status_code,
            code=code or f"HTTP_{status_code}",
            detail=detail,
        )

    def check_health(self) -> BackendHealthStatus:
        """Probe backend liveness."""
        data = self.request("GET", "/health/")
        return BackendHealthStatus.model_validate(data)

    def get_runs(
        self,
        limit: int = 10,
        *,
        status: str | None = None,
        command: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch historical task runs from backend, with optional status/command filters."""
        params: dict[str, Any] = {"page_size": limit}
        if status:
            params["status"] = status
        if command:
            params["command"] = command
        data = self.request("GET", "/agent-runs/", params=params)
        runs = data.get("results") if isinstance(data, dict) else None
        if runs is None and isinstance(data, dict):
            runs = data.get("runs")
        if isinstance(runs, list):
            return [r for r in runs if isinstance(r, dict)]
        return []

    def get_run(self, run_id: str) -> dict[str, Any]:
        """Fetch details of a specific task run from backend."""
        return self.request("GET", f"/agent-runs/{run_id}/")

    def create_run(
        self,
        command: str,
        *,
        title: str = "",
        task_description: str = "",
        target_path: str = "",
        commit_sha: str = "",
        config: dict[str, Any] | None = None,
        repository: str | None = None,
        auto_dispatch: bool = False,
    ) -> dict[str, Any]:
        """Create a new agent run on the backend."""
        payload: dict[str, Any] = {
            "command": command,
            "title": title,
            "task_description": task_description,
            "source": "cli",
            "target_path": target_path,
            "commit_sha": commit_sha,
            "config": config or {},
            "auto_dispatch": auto_dispatch,
        }
        if repository:
            payload["repository"] = repository
        return self.request("POST", "/agent-runs/", json=payload)

    def upload_run_context(
        self,
        run_id: str,
        context_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Upload bounded repository context for a queued run."""
        return self.request("POST", f"/agent-runs/{run_id}/context/", json=context_data)

    def dispatch_run(self, run_id: str) -> dict[str, Any]:
        """Dispatch a queued run to the agent runtime for execution."""
        return self.request("POST", f"/agent-runs/{run_id}/dispatch/", json={})

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Cancel a running or queued agent run."""
        return self.request("POST", f"/agent-runs/{run_id}/cancel/", json={})

    def poll_run_until_complete(
        self,
        run_id: str,
        *,
        poll_interval: float = 1.0,
        timeout: float = 300.0,
        on_poll: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Poll run status until it reaches a terminal state or timeout."""
        terminal_statuses = {"completed", "failed", "cancelled"}
        start_time = time.monotonic()

        while True:
            run_data = self.get_run(run_id)
            if on_poll:
                on_poll(run_data)

            run_status = run_data.get("status")
            if run_status in terminal_statuses:
                return run_data

            elapsed = time.monotonic() - start_time
            if elapsed >= timeout:
                raise NexClientTimeoutError(
                    f"Agent run {run_id} did not complete within {timeout:.0f}s (last status: {run_status})"
                )

            sleep_time = min(poll_interval, max(0.1, timeout - elapsed))
            time.sleep(sleep_time)

    def get_run_events(
        self,
        run_id: str,
        *,
        after_sequence: int | None = None,
        limit: int = 100,
        stage: str | None = None,
        event_type: str | None = None,
    ) -> dict[str, Any]:
        """Fetch historical events for an agent run."""
        params: dict[str, Any] = {"limit": limit}
        if after_sequence is not None:
            params["after_sequence"] = after_sequence
        if stage:
            params["stage"] = stage
        if event_type:
            params["event_type"] = event_type
        return self.request("GET", f"/agent-runs/{run_id}/events/", params=params)

    def get_run_telemetry(self, run_id: str) -> dict[str, Any]:
        """Fetch aggregated execution telemetry for an agent run."""
        return self.request("GET", f"/agent-runs/{run_id}/telemetry/")

    def stream_run_events(
        self,
        run_id: str,
        *,
        after_sequence: int = 0,
        timeout: float = 300.0,
    ) -> Generator[dict[str, Any], None, None]:
        """
        Stream real-time SSE events for an agent run.
        Yields event dictionaries with keys: sequence, event_type, stage, node, severity, message, data, etc.
        """
        headers = self._build_headers(accept="text/event-stream")
        if after_sequence > 0:
            headers["Last-Event-ID"] = str(after_sequence)

        url = f"{self.base_url}/agent-runs/{run_id}/events/stream/"
        current_event_type = "message"
        current_id = None
        data_lines: list[str] = []

        with httpx.Client(timeout=timeout) as client:
            with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    raise NexClientResponseError(
                        f"Failed to connect to event stream (HTTP {response.status_code})",
                        status_code=response.status_code,
                    )

                for line in response.iter_lines():
                    if not line:
                        if data_lines:
                            raw_data = "\n".join(data_lines)
                            try:
                                parsed_data = json.loads(raw_data)
                            except Exception:
                                parsed_data = {"raw": raw_data}

                            event_obj = {
                                "event_type": current_event_type,
                                "sequence": current_id,
                                "data": parsed_data,
                            }
                            if isinstance(parsed_data, dict):
                                if "event_type" in parsed_data:
                                    event_obj["event_type"] = parsed_data["event_type"]
                                if "sequence" in parsed_data:
                                    event_obj["sequence"] = parsed_data["sequence"]
                                if "stage" in parsed_data:
                                    event_obj["stage"] = parsed_data["stage"]
                                if "node" in parsed_data:
                                    event_obj["node"] = parsed_data["node"]
                                if "message" in parsed_data:
                                    event_obj["message"] = parsed_data["message"]
                                if "severity" in parsed_data:
                                    event_obj["severity"] = parsed_data["severity"]

                            yield event_obj

                            if current_event_type == "close" or (
                                isinstance(parsed_data, dict)
                                and parsed_data.get("reason") == "terminal_state"
                            ):
                                break

                        current_event_type = "message"
                        current_id = None
                        data_lines = []
                        continue

                    if line.startswith(":"):
                        # SSE comment / heartbeat
                        continue
                    elif line.startswith("event:"):
                        current_event_type = line[6:].strip()
                    elif line.startswith("id:"):
                        id_str = line[3:].strip()
                        current_id = int(id_str) if id_str.isdigit() else id_str
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].strip())

    # ── MCP Tool System (Step 16) ────────────────────────────────────────────

    def get_mcp_servers(
        self,
        *,
        repository_id: str | None = None,
        transport: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if repository_id:
            params["repository_id"] = repository_id
        if transport:
            params["transport"] = transport
        data = self.request("GET", "/mcp/servers/", params=params or None)
        servers = data.get("servers")
        return [s for s in servers if isinstance(s, dict)] if isinstance(servers, list) else []

    def get_mcp_server(self, server_id: str) -> dict[str, Any]:
        return self.request("GET", f"/mcp/servers/{server_id}/")

    def create_mcp_server(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/mcp/servers/", json=payload)

    def delete_mcp_server(self, server_id: str) -> dict[str, Any]:
        return self.request("DELETE", f"/mcp/servers/{server_id}/")

    def connect_mcp_server(self, server_id: str) -> dict[str, Any]:
        return self.request("POST", f"/mcp/servers/{server_id}/connect/", json={})

    def disconnect_mcp_server(self, server_id: str) -> dict[str, Any]:
        return self.request("POST", f"/mcp/servers/{server_id}/disconnect/", json={})

    def refresh_mcp_server(self, server_id: str) -> dict[str, Any]:
        return self.request("POST", f"/mcp/servers/{server_id}/refresh/", json={})

    def test_mcp_server(self, server_id: str) -> dict[str, Any]:
        return self.request("POST", f"/mcp/servers/{server_id}/test/", json={})

    def get_mcp_server_health(self, server_id: str) -> dict[str, Any]:
        return self.request("GET", f"/mcp/servers/{server_id}/health/")

    def get_mcp_tools(
        self,
        *,
        server_id: str | None = None,
        risk_level: str | None = None,
        search: str | None = None,
        only_available: bool = False,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if server_id:
            params["server_id"] = server_id
        if risk_level:
            params["risk_level"] = risk_level
        if search:
            params["search"] = search
        if only_available:
            params["only_available"] = "true"
        data = self.request("GET", "/mcp/tools/", params=params or None)
        tools = data.get("tools")
        return [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []

    def get_mcp_approvals(self, *, status: str | None = None) -> list[dict[str, Any]]:
        params = {"status": status} if status else None
        data = self.request("GET", "/mcp/approvals/", params=params)
        items = data.get("approvals")
        return [a for a in items if isinstance(a, dict)] if isinstance(items, list) else []

    def decide_mcp_approval(
        self,
        approval_id: str,
        *,
        approved: bool,
        reason: str = "",
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            f"/mcp/approvals/{approval_id}/decide/",
            json={"approved": approved, "reason": reason},
        )


