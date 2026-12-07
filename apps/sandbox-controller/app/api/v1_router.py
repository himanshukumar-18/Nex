"""NEX Sandbox Controller — Authenticated Internal v1 Router."""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, HTTPException, Request, status

from app.engine.contracts import (
    ReconcileReport,
    SandboxExecutionRequest,
    SandboxExecutionResult,
)
from app.engine.manager import SandboxExecutionManager, SandboxManagerError

sandbox_v1_router = APIRouter(prefix="/api/v1/sandbox", tags=["Sandbox"])


def _get_manager(request: Request) -> SandboxExecutionManager:
    manager = getattr(request.app.state, "manager", None)
    if manager is None or not isinstance(manager, SandboxExecutionManager):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "SANDBOX_UNAVAILABLE", "message": "Sandbox manager not initialized."},
        )
    return cast(SandboxExecutionManager, manager)


@sandbox_v1_router.post(
    "/executions",
    response_model=SandboxExecutionResult,
    status_code=status.HTTP_201_CREATED,
)
async def create_execution(
    req: SandboxExecutionRequest,
    request: Request,
) -> SandboxExecutionResult:
    manager = _get_manager(request)
    try:
        return await manager.submit_execution(req)
    except SandboxManagerError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


@sandbox_v1_router.get(
    "/executions/{execution_id}",
    response_model=SandboxExecutionResult,
)
async def get_execution(execution_id: str, request: Request) -> SandboxExecutionResult:
    manager = _get_manager(request)
    res = await manager.get_execution(execution_id)
    if res is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SANDBOX_NOT_FOUND", "message": f"Sandbox execution '{execution_id}' not found."},
        )
    return res


@sandbox_v1_router.post(
    "/executions/{execution_id}/cancel",
    response_model=SandboxExecutionResult,
)
async def cancel_execution(execution_id: str, request: Request) -> SandboxExecutionResult:
    manager = _get_manager(request)
    res = await manager.cancel_execution(execution_id)
    if res is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SANDBOX_NOT_FOUND", "message": f"Sandbox execution '{execution_id}' not found."},
        )
    return res


@sandbox_v1_router.post("/reconcile", response_model=ReconcileReport)
async def reconcile_orphans(request: Request, force_all: bool = False) -> ReconcileReport:
    manager = _get_manager(request)
    return await manager.reconcile_orphans(force_all=force_all)
