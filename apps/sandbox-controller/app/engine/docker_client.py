"""NEX Sandbox Controller — Narrow Docker Engine REST Client (Step 17).

Communicates strictly with the local Unix socket or a dedicated mTLS TCP
Docker Engine API using `httpx` directly.
Exposes ONLY purpose-built typed operations (info, inspect image, create/start/
wait/logs/kill/remove container, list managed containers) — NEVER proxies raw
Docker endpoints or arbitrary parameters.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import ssl
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.core.logging import scrub_secrets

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


_DEFAULT_RAW_READ_CAP_BYTES = 4 * 1024 * 1024


@dataclass(slots=True)
class DockerLogStreamResult:
    """Bounded, secret-scrubbed result from streaming Docker container logs."""

    stdout: str
    stderr: str
    stdout_bytes: int
    stderr_bytes: int
    truncated_stdout: bool
    truncated_stderr: bool
    stream_error: str = ""

    def as_legacy_tuple(self) -> tuple[str, str, int, int, bool, bool]:
        return (
            self.stdout,
            self.stderr,
            self.stdout_bytes,
            self.stderr_bytes,
            self.truncated_stdout,
            self.truncated_stderr,
        )


def _format_truncated_excerpt(text: str, *, label: str, max_bytes: int, total_bytes: int) -> str:
    """Append an explicit truncation notice without exceeding the DB excerpt ceiling."""
    marker = f"\n... [{label} truncated at {max_bytes}B cap; received {total_bytes}B]"
    if max_bytes <= len(marker):
        return marker[:max_bytes]
    budget = max_bytes - len(marker)
    trimmed = text[:budget]
    return f"{trimmed}{marker}"


class IncrementalDockerLogDemuxer:
    """O(bounded)-memory stateful parser for Docker multiplexed stdout/stderr streams."""

    def __init__(
        self,
        *,
        max_stream_bytes: int,
        max_total_bytes: int | None = None,
        max_raw_read_bytes: int = _DEFAULT_RAW_READ_CAP_BYTES,
    ) -> None:
        self.max_stream_bytes = max(1, int(max_stream_bytes))
        self.max_total_bytes = max(
            self.max_stream_bytes,
            int(max_total_bytes if max_total_bytes is not None else self.max_stream_bytes * 2),
        )
        self.max_raw_read_bytes = max(self.max_total_bytes, int(max_raw_read_bytes))
        self._header_buf = bytearray()
        self._current_stream: int = 1
        self._remaining_payload = 0
        self._raw_bytes_read = 0
        self._stdout_chunks: list[bytes] = []
        self._stderr_chunks: list[bytes] = []
        self.stdout_total = 0
        self.stderr_total = 0
        self.stdout_kept = 0
        self.stderr_kept = 0
        self.truncated_stdout = False
        self.truncated_stderr = False
        self.stream_error = ""

    def _record_payload(self, stream_type: int, payload: bytes) -> None:
        if not payload:
            return
        if stream_type == 1:
            self.stdout_total += len(payload)
            per_stream_room = max(0, self.max_stream_bytes - self.stdout_kept)
            total_room = max(0, self.max_total_bytes - (self.stdout_kept + self.stderr_kept))
            take = min(len(payload), per_stream_room, total_room)
            if take > 0:
                self._stdout_chunks.append(payload[:take])
                self.stdout_kept += take
            if len(payload) > take:
                self.truncated_stdout = True
        elif stream_type == 2:
            self.stderr_total += len(payload)
            per_stream_room = max(0, self.max_stream_bytes - self.stderr_kept)
            total_room = max(0, self.max_total_bytes - (self.stdout_kept + self.stderr_kept))
            take = min(len(payload), per_stream_room, total_room)
            if take > 0:
                self._stderr_chunks.append(payload[:take])
                self.stderr_kept += take
            if len(payload) > take:
                self.truncated_stderr = True

    def feed(self, chunk: bytes) -> bool:
        """Consume a wire chunk without retaining unbounded payloads.

        Returns False when raw safety ceiling is exceeded so callers stop streaming early.
        """
        if not chunk:
            return True
        self._raw_bytes_read += len(chunk)
        view = memoryview(chunk)
        pos = 0
        total = len(view)

        while pos < total:
            if self._remaining_payload > 0:
                avail = min(total - pos, self._remaining_payload)
                self._record_payload(self._current_stream, bytes(view[pos : pos + avail]))
                pos += avail
                self._remaining_payload -= avail
                continue

            need = 8 - len(self._header_buf)
            take_hdr = min(need, total - pos)
            self._header_buf.extend(view[pos : pos + take_hdr])
            pos += take_hdr
            if len(self._header_buf) < 8:
                break

            stream_type = self._header_buf[0]
            if stream_type in (0, 1, 2) and self._header_buf[1:4] == b"\x00\x00\x00":
                payload_len = struct.unpack(">I", self._header_buf[4:8])[0]
                self._header_buf.clear()
                self._current_stream = stream_type if stream_type in (1, 2) else 1
                self._remaining_payload = payload_len
            else:
                # Non-multiplexed / corrupted frame fallback: treat safely as bounded stdout
                fallback = bytes(self._header_buf)
                self._header_buf.clear()
                self._record_payload(1, fallback)
                if pos < total:
                    self._record_payload(1, bytes(view[pos:]))
                    pos = total

        if self._raw_bytes_read >= self.max_raw_read_bytes:
            if self.stdout_total > 0 and self.stdout_kept >= self.max_stream_bytes:
                self.truncated_stdout = True
            if self.stderr_total > 0 and self.stderr_kept >= self.max_stream_bytes:
                self.truncated_stderr = True
            return False
        return True

    def finalize(self) -> DockerLogStreamResult:
        """Flush trailing bytes, scrub secrets, and format truncation notices."""
        if self._header_buf:
            # Flush truncated tail chunk safely up to remaining budget
            self._record_payload(self._current_stream, bytes(self._header_buf))
            self._header_buf.clear()

        stdout_str = scrub_secrets(b"".join(self._stdout_chunks).decode("utf-8", errors="replace"))
        stderr_str = scrub_secrets(b"".join(self._stderr_chunks).decode("utf-8", errors="replace"))
        self._stdout_chunks.clear()
        self._stderr_chunks.clear()

        if self.truncated_stdout:
            reserve_err = min(self.max_total_bytes // 4, 96) if self.truncated_stderr else 0
            out_cap = min(self.max_stream_bytes, max(0, self.max_total_bytes - reserve_err))
            stdout_str = _format_truncated_excerpt(
                stdout_str,
                label="stdout",
                max_bytes=out_cap,
                total_bytes=self.stdout_total,
            )
        if self.truncated_stderr:
            rem_total = max(0, self.max_total_bytes - len(stdout_str))
            err_cap = min(self.max_stream_bytes, rem_total)
            stderr_str = _format_truncated_excerpt(
                stderr_str,
                label="stderr",
                max_bytes=err_cap,
                total_bytes=self.stderr_total,
            )

        return DockerLogStreamResult(
            stdout=stdout_str,
            stderr=stderr_str,
            stdout_bytes=self.stdout_total,
            stderr_bytes=self.stderr_total,
            truncated_stdout=self.truncated_stdout,
            truncated_stderr=self.truncated_stderr,
            stream_error=self.stream_error,
        )


def decode_docker_multiplexed_logs(
    raw_bytes: bytes,
    *,
    max_stream_bytes: int,
    max_total_bytes: int | None = None,
) -> tuple[str, str, int, int, bool, bool]:
    """Decode Docker multiplexed stdout/stderr frames cleanly and enforce size bounds."""
    demuxer = IncrementalDockerLogDemuxer(
        max_stream_bytes=max_stream_bytes,
        max_total_bytes=max_total_bytes,
    )
    if raw_bytes:
        demuxer.feed(raw_bytes)
    return demuxer.finalize().as_legacy_tuple()


class DockerEngineClient:
    """Async Docker Engine API client encapsulated inside sandbox-controller."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = self._build_client(settings)

    @staticmethod
    def _build_client(settings: Settings) -> httpx.AsyncClient:
        timeout = httpx.Timeout(settings.sandbox_docker_api_timeout_seconds)
        host = settings.sandbox_docker_host
        if host and not host.startswith(("unix://", "tcp://", "https://")):
            raise ValueError(f"Unsupported SANDBOX_DOCKER_HOST scheme: {host}")

        if host and host.startswith(("tcp://", "https://")):
            if not settings.sandbox_docker_tls_verify:
                if settings.app_env == "production":
                    raise ValueError("Production TCP Docker hosts must enforce TLS verification.")
                scheme = "http"
                verify: bool | ssl.SSLContext = False
            else:
                scheme = "https"
                ca_cert = (settings.sandbox_docker_tls_ca_cert or "").strip()
                client_cert = (settings.sandbox_docker_tls_client_cert or "").strip()
                client_key = (settings.sandbox_docker_tls_client_key or "").strip()
                if not ca_cert or not client_cert or not client_key:
                    raise ValueError(
                        "Remote Docker TLS verification requires SANDBOX_DOCKER_TLS_CA_CERT, "
                        "SANDBOX_DOCKER_TLS_CLIENT_CERT, and SANDBOX_DOCKER_TLS_CLIENT_KEY."
                    )
                for label, path_str in (
                    ("SANDBOX_DOCKER_TLS_CA_CERT", ca_cert),
                    ("SANDBOX_DOCKER_TLS_CLIENT_CERT", client_cert),
                    ("SANDBOX_DOCKER_TLS_CLIENT_KEY", client_key),
                ):
                    p = Path(path_str)
                    if not p.is_file() or not os.access(p, os.R_OK):
                        raise ValueError(f"Readable file required for {label}: {p}")

                ctx = ssl.create_default_context(cafile=ca_cert)
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ctx.load_cert_chain(certfile=client_cert, keyfile=client_key)
                verify = ctx

            netloc = host.split("://", 1)[1].rstrip("/")
            base_url = f"{scheme}://{netloc}{_DOCKER_API_PREFIX}"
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

    async def stream_logs(
        self,
        container_id: str,
        *,
        max_stream_bytes: int,
        max_total_bytes: int | None = None,
        max_raw_read_bytes: int | None = None,
        follow: bool = True,
        read_timeout_seconds: float = 15.0,
    ) -> DockerLogStreamResult:
        """Incrementally stream Docker multiplexed logs with strict O(1) memory bounds."""
        demuxer = IncrementalDockerLogDemuxer(
            max_stream_bytes=max_stream_bytes,
            max_total_bytes=max_total_bytes
            if max_total_bytes is not None
            else self._settings.sandbox_max_total_output_bytes,
            max_raw_read_bytes=max_raw_read_bytes
            if max_raw_read_bytes is not None
            else self._settings.sandbox_log_stream_read_cap_bytes,
        )
        timeout = httpx.Timeout(
            connect=5.0,
            read=max(2.0, float(read_timeout_seconds)),
            write=5.0,
            pool=5.0,
        )
        try:
            async with self._client.stream(
                "GET",
                f"/containers/{container_id}/logs",
                params={
                    "stdout": "true",
                    "stderr": "true",
                    "follow": "true" if follow else "false",
                    "timestamps": "false",
                },
                timeout=timeout,
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    msg = body.decode("utf-8", errors="replace")[:300] or resp.reason_phrase
                    demuxer.stream_error = f"Docker log HTTP {resp.status_code}: {scrub_secrets(msg)}"
                    return demuxer.finalize()

                async for chunk in resp.aiter_bytes():
                    should_continue = demuxer.feed(chunk)
                    if not should_continue:
                        demuxer.stream_error = (
                            demuxer.stream_error
                            or f"Docker log stream stopped after reaching {demuxer.max_raw_read_bytes}B raw safety cap."
                        )
                        break
        except asyncio.CancelledError:
            result = demuxer.finalize()
            result.stream_error = result.stream_error or "Log stream collection cancelled after container teardown."
            return result
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            demuxer.stream_error = f"Docker log stream interrupted: {scrub_secrets(str(exc))}"
            logger.warning(
                "Docker log stream interrupted [container=%s]: %s",
                hash_container_id(container_id),
                demuxer.stream_error,
            )

        return demuxer.finalize()

    async def fetch_logs(
        self,
        container_id: str,
        *,
        max_stream_bytes: int,
    ) -> tuple[str, str, int, int, bool, bool]:
        """Streaming backward-compatible log fetch (returns legacy 6-tuple)."""
        res = await self.stream_logs(
            container_id,
            max_stream_bytes=max_stream_bytes,
            follow=False,
        )
        if res.stream_error and not res.stdout and not res.stderr and "HTTP" in res.stream_error:
            raise DockerEngineError(500, res.stream_error)
        return res.as_legacy_tuple()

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
