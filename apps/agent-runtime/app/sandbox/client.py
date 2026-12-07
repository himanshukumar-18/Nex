"""Internal HTTP client calling the isolated `sandbox-controller` service."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from app.core.config import settings
from app.core.logging import get_correlation_id
from app.sandbox.contracts import SandboxOutcome, SandboxRunSpec
from app.sandbox.exceptions import (
    SandboxControllerUnavailableError,
    SandboxRuntimeError,
)

logger = logging.getLogger("agent_runtime.sandbox.client")


class SandboxControllerClient:
    """Thin authenticated client communicating strictly with sandbox-controller over HTTP."""

    def __init__(self, base_url: str | None = None, service_key: str | None = None) -> None:
        self._base_url = (base_url or settings.sandbox_controller_url).rstrip("/")
        self._service_key = service_key or settings.internal_service_secret

    def _headers(self, correlation_id: str = "") -> dict[str, str]:
        cid = correlation_id or get_correlation_id() or ""
        headers = {
            "X-Internal-Service-Key": self._service_key,
            "Accept": "application/json",
            "User-Agent": "NEX-Agent-Runtime-SandboxClient/1.0",
        }
        if cid and cid != "-":
            headers["X-Correlation-Id"] = cid
        return headers

    async def get_capabilities(self, correlation_id: str = "") -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=10.0) as client:
                resp = await client.get(
                    "/api/v1/sandbox/capabilities",
                    headers=self._headers(correlation_id),
                )
        except httpx.RequestError as exc:
            raise SandboxControllerUnavailableError(
                f"Sandbox controller unreachable at {self._base_url}: {exc}"
            ) from exc
        if resp.status_code != 200:
            raise SandboxRuntimeError(
                "SANDBOX_CONTROLLER_ERROR",
                f"Sandbox capability check failed ({resp.status_code}).",
                status_code=resp.status_code,
            )
        return dict(resp.json())

    async def start_execution(self, spec: SandboxRunSpec) -> SandboxOutcome:
        payload = spec.model_dump(mode="json")
        timeout = float(min(spec.timeout_seconds, settings.sandbox_max_timeout_seconds)) + 20.0
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(timeout, connect=5.0),
            ) as client:
                resp = await client.post(
                    "/api/v1/sandbox/executions",
                    json=payload,
                    headers=self._headers(spec.correlation_id),
                )
        except httpx.RequestError as exc:
            raise SandboxControllerUnavailableError(
                f"Sandbox controller unreachable during execution: {exc}"
            ) from exc

        if resp.status_code not in (200, 201):
            detail = self._parse_error_detail(resp)
            raise SandboxRuntimeError(
                detail[0],
                detail[1],
                status_code=resp.status_code,
            )
        return SandboxOutcome.model_validate(resp.json())

    async def get_execution(self, execution_id: str, *, correlation_id: str = "") -> SandboxOutcome:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=10.0) as client:
                resp = await client.get(
                    f"/api/v1/sandbox/executions/{execution_id}",
                    headers=self._headers(correlation_id),
                )
        except httpx.RequestError as exc:
            raise SandboxControllerUnavailableError(
                f"Sandbox controller unreachable polling execution: {exc}"
            ) from exc
        if resp.status_code != 200:
            code, msg = self._parse_error_detail(resp)
            raise SandboxRuntimeError(code, msg, status_code=resp.status_code)
        return SandboxOutcome.model_validate(resp.json())

    async def cancel_execution(self, execution_id: str, *, correlation_id: str = "") -> SandboxOutcome:
        try:
            async with httpx.AsyncClient(base_url=self._base_url, timeout=10.0) as client:
                resp = await client.post(
                    f"/api/v1/sandbox/executions/{execution_id}/cancel",
                    headers=self._headers(correlation_id),
                )
        except httpx.RequestError as exc:
            raise SandboxControllerUnavailableError(
                f"Sandbox controller unreachable cancelling execution: {exc}"
            ) from exc
        if resp.status_code != 200:
            code, msg = self._parse_error_detail(resp)
            raise SandboxRuntimeError(code, msg, status_code=resp.status_code)
        return SandboxOutcome.model_validate(resp.json())

    @staticmethod
    def _parse_error_detail(resp: httpx.Response) -> tuple[str, str]:
        try:
            data = resp.json()
            if isinstance(data, dict):
                detail = data.get("detail") or data.get("error") or data
                if isinstance(detail, dict):
                    return (
                        str(detail.get("code") or "SANDBOX_ERROR"),
                        str(detail.get("message") or resp.text[:300]),
                    )
        except Exception:
            pass
        return ("SANDBOX_ERROR", resp.text[:300] or resp.reason_phrase)
