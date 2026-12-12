"""
NEX Agent Runtime — FastAPI Application Entry Point.

Bootstraps the dedicated internal AI execution runtime with:
  - Modern async lifespan management (Redis, HTTP client, LangGraph checkpointer)
  - Structured JSON logging to stdout with correlation ID tracking
  - Correlation ID and request size limit middlewares
  - Centralized exception handlers for consistent normalized error envelopes
  - Liveness (/health, /health/live) and Readiness (/health/ready) health probes
  - Versioned API routing (/api/v1/)
  - Controlled security headers and disabled public documentation
  - Phase 3: LangGraph checkpointer setup and stub workflow registration

The agent-runtime is an internal service. It is reachable only within the
Docker internal network and communicates with the Django backend.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.api import api_v1_router, health_router
from app.core.auth import InternalServiceAuthMiddleware
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.core.exceptions import register_exception_handlers
from app.core.http_client import close_http_client, init_http_client
from app.core.logging import setup_logging
from app.core.middleware import CorrelationIdMiddleware, RequestBodyLimitMiddleware
from app.core.redis import close_redis_pool, init_redis_pool
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

logger = logging.getLogger("agent_runtime")


def _register_workflows() -> None:
    """
    Register active workflows into the global WorkflowRegistry.

    Phase 4 registers the real InspectWorkflow for 'inspect'.
    Remaining commands are registered with their Phase 3 stubs.
    """
    from app.agents.coding import CodingAgentWorkflow
    from app.agents.execution import STUB_WORKFLOWS
    from app.agents.inspect_workflow import InspectWorkflow
    from app.agents.test_workflow import TestWorkflow
    from app.workflows.registry import workflow_registry

    # Register real workflows
    workflow_registry.register("inspect", InspectWorkflow())
    workflow_registry.register("test", TestWorkflow())
    workflow_registry.register("coding", CodingAgentWorkflow())

    # Register remaining stub workflows for review, fix, security
    for command, workflow in STUB_WORKFLOWS.items():
        if command not in ("inspect", "test", "coding"):
            workflow_registry.register(command, workflow)
            logger.info("Registered stub workflow for '%s' (Phase 3 placeholder)", command)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    Manage application lifecycle startup and shutdown events.

    Startup order:
    1. Logging setup
    2. Redis connection pool
    3. HTTP client pool
    4. LangGraph checkpointer (Phase 3)
    5. Stub workflow registration (Phase 3)

    Shutdown order (reverse):
    1. HTTP client pool
    2. Redis connection pool
    3. LangGraph checkpointer connection
    """
    cfg: Settings = getattr(app.state, "settings", global_settings)
    log_level = "DEBUG" if cfg.app_debug else "INFO"
    setup_logging(log_level=log_level, app_env=cfg.app_env)

    logger.info("Agent runtime starting up [env=%s, version=%s]", cfg.app_env, cfg.app_version)

    # Initialize connection pools
    await init_redis_pool()
    await init_http_client()

    # Phase 3: Initialize LangGraph PostgreSQL checkpointer
    from app.agents.checkpointer import checkpointer_manager

    checkpoint_dsn: str | None = None
    if cfg.checkpoint_database_url:
        checkpoint_dsn = cfg.checkpoint_database_url.get_secret_value()

    await checkpointer_manager.setup(
        dsn=checkpoint_dsn,
        checkpoint_enabled=cfg.checkpoint_enabled,
        table_prefix=cfg.checkpoint_table_prefix,
    )

    # Phase 4: Register workflows into the WorkflowRegistry
    _register_workflows()

    yield

    # Clean up connection pools gracefully
    logger.info("Agent runtime shutting down")
    from app.mcp.manager import mcp_connection_manager

    await mcp_connection_manager.shutdown()
    await close_http_client()
    await close_redis_pool()

    # Phase 3: Close LangGraph checkpointer connection
    await checkpointer_manager.close()


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    """
    Application factory for the NEX Agent Runtime.
    Allows injecting custom configuration for unit testing.
    """
    cfg = custom_settings or global_settings

    app = FastAPI(
        title=cfg.app_name,
        version=cfg.app_version,
        docs_url="/docs" if cfg.docs_enabled else None,
        redoc_url="/redoc" if cfg.docs_enabled else None,
        openapi_url="/openapi.json" if cfg.docs_enabled else None,
        lifespan=lifespan,
    )

    # Store settings in application state
    app.state.settings = cfg

    # -----------------------------------------------------------------------
    # Middlewares (ordered: outer-most executes first)
    # -----------------------------------------------------------------------

    # CORS middleware (restricted to explicitly configured origins)
    if cfg.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["*"],
        )

    # Internal service authentication (Django -> FastAPI)
    app.add_middleware(InternalServiceAuthMiddleware)

    # Request body size boundary (HTTP 413)
    app.add_middleware(RequestBodyLimitMiddleware, max_bytes=cfg.max_request_body_size_bytes)

    # Correlation ID tracking and header injection
    app.add_middleware(CorrelationIdMiddleware)

    # -----------------------------------------------------------------------
    # Centralized Exception Handlers
    # -----------------------------------------------------------------------
    register_exception_handlers(app)

    # -----------------------------------------------------------------------
    # Routers
    # -----------------------------------------------------------------------
    app.include_router(health_router)
    app.include_router(api_v1_router)

    return app


# Default ASGI application instance for Uvicorn
app = create_app()
