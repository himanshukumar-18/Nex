"""NEX Sandbox Controller — Health & Host Security Capability Probes."""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from app.engine.contracts import HostSecurityCapabilities
from app.engine.manager import SandboxExecutionManager

health_router = APIRouter(tags=["Health"])


@health_router.get("/health", status_code=status.HTTP_200_OK)
@health_router.get("/health/live", status_code=status.HTTP_200_OK)
async def liveness() -> dict[str, str]:
    return {"status": "alive", "service": "sandbox-controller"}


@health_router.get("/health/ready")
async def readiness(request: Request) -> JSONResponse:
    manager = getattr(request.app.state, "manager", None)
    if manager is None:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "reason": "manager_uninitialized"},
        )
    caps: HostSecurityCapabilities = await manager.probe_capabilities()
    code = status.HTTP_200_OK if (caps.docker_reachable and caps.policy_ready) else status.HTTP_503_SERVICE_UNAVAILABLE
    return JSONResponse(
        status_code=code,
        content={
            "status": "ready" if code == status.HTTP_200_OK else "degraded",
            "capabilities": caps.model_dump(),
        },
    )


@health_router.get("/api/v1/sandbox/capabilities", response_model=HostSecurityCapabilities)
async def capabilities(request: Request) -> HostSecurityCapabilities:
    manager = cast(SandboxExecutionManager, request.app.state.manager)
    return await manager.probe_capabilities()
