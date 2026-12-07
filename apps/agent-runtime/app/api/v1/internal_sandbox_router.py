"""NEX Agent Runtime — Internal Sandbox Proxy Endpoints (Step 17).

Authenticated exclusively by InternalServiceAuthMiddleware so Django can request
host capability inspection or cancel active sandbox executions via Agent Runtime
without ever contacting Sandbox Controller or Docker directly.
"""

from __future__ import annotations

from typing import Any

from app.core.redis import get_redis_client
from app.sandbox.client import SandboxControllerClient
from app.sandbox.exceptions import SandboxRuntimeError
from app.sandbox.quota import SandboxQuotaCoordinator
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

internal_sandbox_router = APIRouter(
    prefix="/internal/sandbox",
    tags=["Internal Sandbox"],
)


@internal_sandbox_router.get("/capabilities/", include_in_schema=False)
@internal_sandbox_router.get("/capabilities", include_in_schema=False)
async def sandbox_capabilities() -> dict[str, Any]:
    client = SandboxControllerClient()
    try:
        return await client.get_capabilities()
    except SandboxRuntimeError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


@internal_sandbox_router.post("/executions/{execution_id}/cancel/", include_in_schema=False)
@internal_sandbox_router.post("/executions/{execution_id}/cancel", include_in_schema=False)
async def cancel_sandbox_execution(execution_id: str) -> JSONResponse:
    client = SandboxControllerClient()
    try:
        outcome = await client.cancel_execution(execution_id)
    except SandboxRuntimeError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
    return JSONResponse(status_code=200, content=outcome.model_dump(mode="json"))


@internal_sandbox_router.get("/leases/{execution_id}/", include_in_schema=False)
@internal_sandbox_router.get("/leases/{execution_id}", include_in_schema=False)
async def sandbox_lease_status(execution_id: str) -> JSONResponse:
    """Verify whether a Redis sandbox execution lease is currently active."""
    try:
        redis_client = await get_redis_client()
        quota = SandboxQuotaCoordinator(redis_client)
        active = await quota.is_lease_active(execution_id.strip().lower())
        return JSONResponse(
            status_code=200,
            content={"execution_id": execution_id.strip().lower(), "active": active},
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "SANDBOX_LEASE_CHECK_UNAVAILABLE",
                "message": f"Unable to verify execution lease: {exc}",
            },
        ) from exc
