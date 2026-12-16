"""
NEX Agent Runtime — Internal Agent Runs Execution Router.

Provides authenticated internal endpoints for Django Backend to dispatch,
inspect, and cancel execution runs:
  - POST /api/v1/internal/agent-runs/{run_id}/execute/
  - GET  /api/v1/internal/agent-runs/{run_id}/status/
  - POST /api/v1/internal/agent-runs/{run_id}/cancel/
"""

from __future__ import annotations

import logging
from uuid import UUID

from app.api.v1.schemas import (
    ExecutionCancelResponseSchema,
    ExecutionRequestSchema,
    ExecutionResponseSchema,
    ExecutionResumeRequestSchema,
    ExecutionResumeResponseSchema,
    ExecutionStatusSchema,
)
from app.services.coordinator import coordinator
from fastapi import APIRouter, HTTPException, Path, status
from fastapi.responses import JSONResponse

logger = logging.getLogger("agent_runtime.api.internal")

internal_router = APIRouter(prefix="/internal/agent-runs", tags=["Internal Execution"])


def _validate_run_uuid(run_id: str) -> None:
    try:
        UUID(run_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid run_id format '{run_id}'. Must be a valid UUIDv4.",
        ) from exc


@internal_router.post(
    "/{run_id}/execute/",
    response_model=ExecutionResponseSchema,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Dispatch agent run execution",
)
@internal_router.post(
    "/{run_id}/execute",
    response_model=ExecutionResponseSchema,
    status_code=status.HTTP_202_ACCEPTED,
    include_in_schema=False,
)
async def execute_agent_run(
    payload: ExecutionRequestSchema,
    run_id: str = Path(..., description="Agent run UUID"),
) -> JSONResponse:
    """
    Initiate execution of an agent run.
    Acquires atomic Redis claim and coordinates execution in background.
    """
    _validate_run_uuid(run_id)
    if payload.run_id and payload.run_id != run_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Mismatched run_id in path ('{run_id}') and body ('{payload.run_id}').",
        )
    target_run_id = payload.run_id or run_id

    res = await coordinator.request_execution(
        run_id=target_run_id,
        command=payload.command,
        task_description=payload.task_description,
        target_path=payload.target_path,
        repository_id=payload.repository_id,
        commit_sha=payload.commit_sha,
        config=payload.config,
        timeout_seconds=payload.timeout_seconds,
        dispatch_id=payload.dispatch_id,
    )
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=res)


@internal_router.get(
    "/{run_id}/status/",
    response_model=ExecutionStatusSchema,
    summary="Get active execution status",
)
@internal_router.get(
    "/{run_id}/status",
    response_model=ExecutionStatusSchema,
    include_in_schema=False,
)
async def get_execution_status(
    run_id: str = Path(..., description="Agent run UUID"),
) -> JSONResponse:
    """
    Retrieve active execution telemetry from Redis DB 1.
    """
    _validate_run_uuid(run_id)
    stat = await coordinator.get_execution_status(run_id)
    if not stat:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No active execution found for run '{run_id}'.",
        )
    return JSONResponse(status_code=status.HTTP_200_OK, content=stat)


@internal_router.post(
    "/{run_id}/cancel/",
    response_model=ExecutionCancelResponseSchema,
    status_code=status.HTTP_200_OK,
    summary="Cancel active execution",
)
@internal_router.post(
    "/{run_id}/cancel",
    response_model=ExecutionCancelResponseSchema,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def cancel_agent_run(
    run_id: str = Path(..., description="Agent run UUID"),
) -> JSONResponse:
    """
    Deliver cooperative cancellation signal to active execution. Idempotent.
    """
    _validate_run_uuid(run_id)
    res = await coordinator.cancel_execution(run_id)
    return JSONResponse(status_code=status.HTTP_200_OK, content=res)


@internal_router.post(
    "/{run_id}/resume/",
    response_model=ExecutionResumeResponseSchema,
    status_code=status.HTTP_200_OK,
    summary="Resume execution after human approval decision",
)
@internal_router.post(
    "/{run_id}/resume",
    response_model=ExecutionResumeResponseSchema,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def resume_agent_run(
    payload: ExecutionResumeRequestSchema,
    run_id: str = Path(..., description="Agent run UUID"),
) -> JSONResponse:
    """
    Resume an execution that paused in 'waiting_approval' status.
    """
    _validate_run_uuid(run_id)
    res = await coordinator.resume_execution(
        run_id=run_id,
        approved=payload.approved,
        reason=payload.reason,
        actor_id=payload.actor_id,
        command=payload.command,
        explicit_risk_acknowledged=payload.explicit_risk_acknowledged,
        allow_deletions=payload.allow_deletions,
        extra_decision=payload.extra_decision,
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=res)
