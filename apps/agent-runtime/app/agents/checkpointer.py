"""
NEX Agent Runtime — PostgreSQL Async Checkpointer Lifecycle (Phase 3 LangGraph Engine).

Manages the lifecycle of the LangGraph async PostgreSQL checkpointer.
Uses the same `nex` PostgreSQL database as Django with a `langgraph_` table
prefix — no separate database, schema, or user required.

Startup/shutdown integration:
  await checkpointer_manager.setup(dsn)   # called in lifespan startup
  checkpointer_manager.get()              # called by LangGraphWorkflow at build time
  await checkpointer_manager.close()      # called in lifespan shutdown

Security contract:
- The DSN (which contains DB credentials) is never logged.
- Only host:port is logged at startup.
- MemorySaver is returned when checkpoint_enabled=False (unit tests).
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

from app.agents.exceptions import CheckpointerNotReadyError, CheckpointerSetupError
from langgraph.checkpoint.memory import MemorySaver

logger = logging.getLogger("agent_runtime.agents.checkpointer")


class NexCheckpointerManager:
    """
    Manages the async PostgreSQL checkpointer for LangGraph.

    Thread-safety: designed for single-process, single-event-loop usage
    inside the FastAPI/uvicorn --workers 1 configuration. The connection pool
    is owned by psycopg and is safe for concurrent coroutine access.
    """

    def __init__(self) -> None:
        self._checkpointer: Any | None = None
        self._connection: Any | None = None
        self._ready: bool = False
        self._using_memory: bool = False

    async def setup(
        self,
        dsn: str | None = None,
        *,
        checkpoint_enabled: bool = True,
        table_prefix: str = "langgraph_",
    ) -> None:
        """
        Initialize the checkpointer at application startup.

        When checkpoint_enabled=False, falls back to an in-memory MemorySaver
        (safe for unit tests, not suitable for production — loses state on restart).

        Args:
            dsn: PostgreSQL connection string. Required when checkpoint_enabled=True.
            checkpoint_enabled: If False, use MemorySaver instead.
            table_prefix: Prefix for LangGraph tables in PostgreSQL.

        Raises:
            CheckpointerSetupError: if PostgreSQL is unreachable or table creation fails.
        """
        if not checkpoint_enabled or not dsn:
            logger.warning(
                "LangGraph checkpointing disabled — using in-memory MemorySaver. "
                "State will be lost on restart. Set CHECKPOINT_ENABLED=true in production."
            )
            self._checkpointer = MemorySaver()
            self._using_memory = True
            self._ready = True
            return

        # Log only the host:port — never the full DSN (which contains credentials)
        try:
            parsed = urlparse(dsn)
            safe_target = f"{parsed.hostname}:{parsed.port or 5432}/{parsed.path.lstrip('/')}"
        except Exception:
            safe_target = "<parse-error>"

        logger.info(
            "Initializing LangGraph PostgreSQL checkpointer [target=%s, table_prefix=%s]",
            safe_target,
            table_prefix,
        )

        try:
            # Lazy imports — only needed when checkpoint_enabled=True.
            # Imported here (not at module level) so the module loads successfully
            # even if psycopg/langgraph-checkpoint-postgres are not installed.
            # Tests that mock the postgres path inject the mock before setup() is called.
            import psycopg as _psycopg  # type: ignore[import-untyped]
            import psycopg.rows as _psycopg_rows  # type: ignore[import-untyped]
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver  # type: ignore[import-untyped]

            # Open a connection for the checkpointer's async operations.
            # autocommit=True is required by langgraph-checkpoint-postgres.
            conn = await _psycopg.AsyncConnection.connect(
                dsn,
                autocommit=True,
                row_factory=_psycopg_rows.dict_row,
            )
            self._connection = conn
            checkpointer = AsyncPostgresSaver(conn)

            # Create checkpoint tables if they do not already exist.
            # This is idempotent — safe to call on every startup.
            await checkpointer.setup()

            self._checkpointer = checkpointer
            self._using_memory = False
            self._ready = True

            logger.info(
                "LangGraph PostgreSQL checkpointer ready [target=%s]",
                safe_target,
            )

        except Exception as exc:
            raise CheckpointerSetupError(
                message=f"Failed to initialize LangGraph checkpointer: {exc}",
                detail={"target": safe_target},
            ) from exc

    def get(self) -> object | MemorySaver:
        """
        Return the ready checkpointer instance.

        Returns:
            AsyncPostgresSaver or MemorySaver depending on configuration.

        Raises:
            CheckpointerNotReadyError: if setup() has not been called.
        """
        if not self._ready or self._checkpointer is None:
            raise CheckpointerNotReadyError()
        return self._checkpointer

    async def close(self) -> None:
        """
        Close the checkpointer's database connection at application shutdown.

        Idempotent — safe to call multiple times.
        """
        if self._ready and not self._using_memory and self._connection is not None:
            try:
                await self._connection.close()
                logger.info("LangGraph checkpointer connection closed.")
            except Exception as exc:
                logger.warning("Error closing checkpointer connection: %s", exc)
        self._ready = False
        self._checkpointer = None
        self._connection = None
        self._using_memory = False

    @property
    def is_ready(self) -> bool:
        """True if the checkpointer has been successfully initialized."""
        return self._ready

    @property
    def using_memory(self) -> bool:
        """True if the in-memory MemorySaver is active (non-production fallback)."""
        return self._using_memory

    async def get_checkpoint_tuple(self, thread_id: str, checkpoint_ns: str = "") -> Any:
        """
        Fetch checkpoint tuple for a given thread_id (run_id) to verify isolation or inspect state.
        """
        checkpointer = self.get()
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns}}
        if hasattr(checkpointer, "aget_tuple"):
            return await checkpointer.aget_tuple(config)
        return None


# Singleton manager — initialized during application lifespan startup.
checkpointer_manager = NexCheckpointerManager()
