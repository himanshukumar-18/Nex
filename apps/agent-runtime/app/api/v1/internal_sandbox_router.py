"""NEX Agent Runtime — Internal Sandbox Proxy Endpoints (Step 17).

Authenticated exclusively by InternalServiceAuthMiddleware so Django can request
host capability inspection or cancel active sandbox executions via Agent Runtime
without ever contacting Sandbox Controller or Docker directly.
"""

from __future__ import annotations

from typing import Any

from app.sandbox.client import SandboxControllerClient
from app.sandbox.exceptions import SandboxRuntimeError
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
