"""NEX Sandbox Controller — Narrow Docker Engine REST Client (Step 17).

Communicates strictly with the local Unix socket or a dedicated mTLS TCP
Docker Engine API using `httpx` directly.
Exposes ONLY purpose-built typed operations (info, inspect image, create/start/
wait/logs/kill/remove container, list managed containers) — NEVER proxies raw
Docker endpoints or arbitrary parameters.
"""

from __future__ import annotations

import hashlib
import logging
import ssl
import struct
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import Settings

logger = logging.getLogger("sandbox_controller.docker_client")

_DOCKER_API_PREFIX = "/v1.45"


class DockerEngineError(RuntimeError):
    """Raised when the Docker Engine API returns an unexpected error."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f"Docker Engine error ({status_code}): {message}")


def hash_container_id(container_id: str) -> str:
    """Return a non-reversible shortened SHA-256 digest of a container ID for logs/DB."""
    if not container_id:
        return ""
    return hashlib.sha256(container_id.encode("utf-8")).hexdigest()[:24]


def decode_docker_multiplexed_logs(
    raw_bytes: bytes,
    *,
    max_stream_bytes: int,
) -> tuple[str, str, int, int, bool, bool]:
    """Decode Docker multiplexed stdout/stderr frames cleanly and enforce size bounds.

    Docker Engine frame header layout (8 bytes big-endian):
      byte 0: stream type (1 = stdout, 2 = stderr, 0 = stdin)
      bytes 1..3: reserved zero padding
      bytes 4..7: unsigned uint32 payload length
    """
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    stdout_total = 0
    stderr_total = 0
    stdout_kept = 0
    stderr_kept = 0
    truncated_stdout = False
    truncated_stderr = False

    offset = 0
    total_len = len(raw_bytes)
    while offset + 8 <= total_len:
        stream_type = raw_bytes[offset]
        payload_len = struct.unpack(">I", raw_bytes[offset + 4 : offset + 8])[0]
        offset += 8
        if payload_len < 0 or offset + payload_len > total_len:
            # Partial trailing chunk if daemon truncated stream mid-frame
            payload = raw_bytes[offset:]
            offset = total_len
        else:
            payload = raw_bytes[offset : offset + payload_len]
            offset += payload_len

        if stream_type == 1:
            stdout_total += len(payload)
            if stdout_kept < max_stream_bytes:
                take = max_stream_bytes - stdout_kept
                stdout_chunks.append(payload[:take])
                stdout_kept += min(len(payload), take)
                if len(payload) > take:
                    truncated_stdout = True
            else:
                truncated_stdout = True
        elif stream_type == 2:
            stderr_total += len(payload)
            if stderr_kept < max_stream_bytes:
                take = max_stream_bytes - stderr_kept
                stderr_chunks.append(payload[:take])
                stderr_kept += min(len(payload), take)
                if len(payload) > take:
                    truncated_stderr = True
            else:
                truncated_stderr = True

    stdout_str = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_str = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    return (
        stdout_str,
        stderr_str,
        stdout_total,
        stderr_total,
        truncated_stdout,
        truncated_stderr,
    )


class DockerEngineClient:
    """Async Docker Engine API client encapsulated inside sandbox-controller."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = self._build_client(settings)

    @staticmethod
    def _build_client(settings: Settings) -> httpx.AsyncClient:
        timeout = httpx.Timeout(settings.sandbox_docker_api_timeout_seconds)
        host = settings.sandbox_docker_host
        if host and host.startswith(("tcp://", "https://")):
            scheme = "https" if settings.sandbox_docker_tls_verify else "http"
            netloc = host.split("://", 1)[1].rstrip("/")
            base_url = f"{scheme}://{netloc}{_DOCKER_API_PREFIX}"
            verify: bool | ssl.SSLContext = False
            if settings.sandbox_docker_tls_verify:
                ctx = ssl.create_default_context(
                    cafile=settings.sandbox_docker_tls_ca_cert
                )
                if settings.sandbox_docker_tls_client_cert and settings.sandbox_docker_tls_client_key:
                    ctx.load_cert_chain(
                        certfile=settings.sandbox_docker_tls_client_cert,
                        keyfile=settings.sandbox_docker_tls_client_key,
                    )
                verify = ctx
            return httpx.AsyncClient(base_url=base_url, timeout=timeout, verify=verify)

        socket_path = (
            host.removeprefix("unix://")
            if host and host.startswith("unix://")
            else settings.sandbox_docker_socket
        )
        transport = httpx.AsyncHTTPTransport(uds=socket_path)
        return httpx.AsyncClient(
            transport=transport,
            base_url=f"http://docker{_DOCKER_API_PREFIX}",
            timeout=timeout,
        )

    async def close(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _extract_error(resp: httpx.Response) -> str:
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("message"):
                return str(body["message"])
        except Exception:
            pass
        return resp.text[:400] or resp.reason_phrase

    async def ping(self) -> bool:
        try:
            resp = await self._client.get("/_ping", timeout=5.0)
            return resp.status_code == 200
        except Exception:
            return False

    async def get_info(self) -> dict[str, Any]:
        resp = await self._client.get("/info", timeout=10.0)
        if resp.status_code != 200:
            raise DockerEngineError(resp.status_code, self._extract_error(resp))
        return dict(resp.json())

    async def image_exists(self, image_ref: str) -> bool:
        encoded = quote(image_ref, safe="")
        resp = await self._client.get(f"/images/{encoded}/json", timeout=10.0)
        if resp.status_code == 200:
            return True
        if resp.status_code == 404:
            return False
        raise DockerEngineError(resp.status_code, self._extract_error(resp))

    async def inspect_image(self, image_ref: str) -> dict[str, Any]:
        encoded = quote(image_ref, safe="")
        resp = await self._client.get(f"/images/{encoded}/json", timeout=10.0)
        if resp.status_code != 200:
            raise DockerEngineError(resp.status_code, self._extract_error(resp))
        return dict(resp.json())

    async def create_container(self, name: str, spec: dict[str, Any]) -> str:
        resp = await self._client.post(
            "/containers/create",
            params={"name": name},
            json=spec,
            timeout=20.0,
        )
        if resp.status_code not in (200, 201):
            raise DockerEngineError(resp.status_code, self._extract_error(resp))
        data = resp.json()
        cid = str(data.get("Id") or "")
        if not cid:
            raise DockerEngineError(500, "Docker Engine did not return container ID.")
        return cid

    async def start_container(self, container_id: str) -> None:
        resp = await self._client.post(f"/containers/{container_id}/start", timeout=15.0)
        if resp.status_code not in (200, 204):
            raise DockerEngineError(resp.status_code, self._extract_error(resp))

    async def wait_container(self, container_id: str, *, timeout_seconds: float) -> dict[str, Any]:
        # Client timeout exceeds container deadline slightly to allow wait HTTP completion.
        resp = await self._client.post(
            f"/containers/{container_id}/wait",
            timeout=httpx.Timeout(timeout_seconds + 15.0),
        )
        if resp.status_code != 200:
            raise DockerEngineError(resp.status_code, self._extract_error(resp))
        return dict(resp.json())

    async def inspect_container(self, container_id: str) -> dict[str, Any]:
        resp = await self._client.get(f"/containers/{container_id}/json", timeout=10.0)
        if resp.status_code != 200:
            raise DockerEngineError(resp.status_code, self._extract_error(resp))
        return dict(resp.json())

    async def fetch_logs(
        self,
        container_id: str,
        *,
        max_stream_bytes: int,
    ) -> tuple[str, str, int, int, bool, bool]:
        resp = await self._client.get(
            f"/containers/{container_id}/logs",
            params={"stdout": "true", "stderr": "true", "timestamps": "false"},
            timeout=15.0,
        )
        if resp.status_code != 200:
            raise DockerEngineError(resp.status_code, self._extract_error(resp))
        return decode_docker_multiplexed_logs(
            resp.content, max_stream_bytes=max_stream_bytes
        )

    async def kill_container(self, container_id: str, signal: str = "SIGKILL") -> None:
        resp = await self._client.post(
            f"/containers/{container_id}/kill",
            params={"signal": signal},
            timeout=10.0,
        )
        if resp.status_code not in (200, 204, 404, 409):
            raise DockerEngineError(resp.status_code, self._extract_error(resp))

    async def remove_container(self, container_id: str) -> None:
        resp = await self._client.delete(
            f"/containers/{container_id}",
            params={"force": "true", "v": "true"},
            timeout=15.0,
        )
        if resp.status_code not in (200, 204, 404):
            raise DockerEngineError(resp.status_code, self._extract_error(resp))

    async def list_managed_containers(self) -> list[dict[str, Any]]:
        import json

        filters = json.dumps({"label": ["nex.managed=true"]})
        resp = await self._client.get(
            "/containers/json",
            params={"all": "true", "filters": filters},
            timeout=10.0,
        )
        if resp.status_code != 200:
            raise DockerEngineError(resp.status_code, self._extract_error(resp))
        data = resp.json()
        return list(data) if isinstance(data, list) else []
