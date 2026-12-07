"""NEX Sandbox Controller — FastAPI Application Entry Point (Step 17)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.health import health_router
from app.api.v1_router import sandbox_v1_router
from app.core.auth import InternalServiceAuthMiddleware
from app.core.config import Settings, get_settings
from app.core.logging import setup_logging
from app.engine.docker_client import DockerEngineClient
from app.engine.manager import SandboxExecutionManager
from app.engine.policy import load_compact_seccomp_profile

logger = logging.getLogger("sandbox_controller")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    cfg: Settings = getattr(app.state, "settings", None) or get_settings()
    setup_logging("DEBUG" if cfg.app_debug else "INFO")
    if cfg.sandbox_require_seccomp:
        load_compact_seccomp_profile()
    docker_client = getattr(app.state, "docker_client", None) or DockerEngineClient(cfg)
    manager = SandboxExecutionManager(cfg, docker_client)
    app.state.settings = cfg
    app.state.docker_client = docker_client
    app.state.manager = manager

    caps = await manager.probe_capabilities()
    logger.info(
        "Sandbox controller initialized [docker_reachable=%s, policy_ready=%s, seccomp=%s, apparmor=%s, rootless=%s]",
        caps.docker_reachable,
        caps.policy_ready,
        caps.seccomp_supported,
        caps.apparmor_supported,
        caps.rootless_supported,
    )
    if caps.docker_reachable:
        reconcile = await manager.reconcile_orphans(force_all=False)
        logger.info(
            "Startup orphan reconciliation [preserved_active=%d, removed_containers=%d, removed_staging=%d]",
            reconcile.preserved_active_containers,
            reconcile.removed_orphan_containers,
            reconcile.removed_staging_dirs,
        )

    try:
        yield
    finally:
        await manager.close()
        await docker_client.close()


def create_app(settings_override: Settings | None = None) -> FastAPI:
    cfg = settings_override or get_settings()
    app = FastAPI(
        title=cfg.app_name,
        version=cfg.app_version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.add_middleware(InternalServiceAuthMiddleware)
    app.include_router(health_router)
    app.include_router(sandbox_v1_router)
    return app


app = create_app()
