"""
Tests — LangGraph Checkpointer (Phase 3).

Covers: NexCheckpointerManager setup/get/close lifecycle, MemorySaver fallback,
error on uninitialized access, idempotent close.
All tests use MemorySaver (checkpoint_enabled=False) to avoid a live PostgreSQL
connection. The PostgreSQL path is integration-tested in the Docker environment.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from app.agents.checkpointer import NexCheckpointerManager
from app.agents.exceptions import CheckpointerNotReadyError, CheckpointerSetupError


class TestNexCheckpointerManagerMemory:
    """Tests using MemorySaver (checkpoint_enabled=False) — no DB required."""

    @pytest.mark.asyncio
    async def test_raises_before_setup(self) -> None:
        manager = NexCheckpointerManager()
        with pytest.raises(CheckpointerNotReadyError):
            manager.get()

    @pytest.mark.asyncio
    async def test_setup_memory_saver_when_disabled(self) -> None:
        manager = NexCheckpointerManager()
        await manager.setup(dsn=None, checkpoint_enabled=False)
        assert manager.is_ready
        assert manager.using_memory

    @pytest.mark.asyncio
    async def test_get_returns_memory_saver_when_disabled(self) -> None:
        from langgraph.checkpoint.memory import MemorySaver
        manager = NexCheckpointerManager()
        await manager.setup(dsn=None, checkpoint_enabled=False)
        checkpointer = manager.get()
        assert isinstance(checkpointer, MemorySaver)

    @pytest.mark.asyncio
    async def test_setup_memory_saver_when_no_dsn(self) -> None:
        """When enabled=True but no DSN provided, fall back to MemorySaver."""
        manager = NexCheckpointerManager()
        await manager.setup(dsn=None, checkpoint_enabled=True)
        assert manager.is_ready
        assert manager.using_memory

    @pytest.mark.asyncio
    async def test_close_is_idempotent(self) -> None:
        manager = NexCheckpointerManager()
        await manager.setup(dsn=None, checkpoint_enabled=False)
        await manager.close()
        assert not manager.is_ready
        # Second close should not raise
        await manager.close()
        assert not manager.is_ready

    @pytest.mark.asyncio
    async def test_close_resets_ready_state(self) -> None:
        manager = NexCheckpointerManager()
        await manager.setup(dsn=None, checkpoint_enabled=False)
        assert manager.is_ready
        await manager.close()
        assert not manager.is_ready
        with pytest.raises(CheckpointerNotReadyError):
            manager.get()

    @pytest.mark.asyncio
    async def test_get_checkpoint_tuple_returns_none_when_empty(self) -> None:
        manager = NexCheckpointerManager()
        await manager.setup(dsn=None, checkpoint_enabled=False)
        res = await manager.get_checkpoint_tuple("thread-does-not-exist")
        assert res is None

    @pytest.mark.asyncio
    async def test_checkpoint_isolation_between_distinct_runs(self) -> None:
        """Verifies checkpoints for distinct run IDs (thread_id) do not cross-contaminate."""
        from typing import TypedDict

        from langgraph.graph import StateGraph

        class SimpleState(TypedDict):
            run_tag: str
            data: str

        manager = NexCheckpointerManager()
        await manager.setup(dsn=None, checkpoint_enabled=False)
        saver = manager.get()

        builder = StateGraph(SimpleState)
        builder.add_node("process", lambda st: {"data": f"processed-{st['run_tag']}"})
        builder.set_entry_point("process")
        builder.set_finish_point("process")
        graph = builder.compile(checkpointer=saver)

        # Execute run alpha
        await graph.ainvoke(
            {"run_tag": "alpha", "data": "init"},
            config={"configurable": {"thread_id": "run-alpha-111"}},
        )

        # Execute run beta
        await graph.ainvoke(
            {"run_tag": "beta", "data": "init"},
            config={"configurable": {"thread_id": "run-beta-222"}},
        )

        # Verify run alpha checkpoint
        tuple_1 = await manager.get_checkpoint_tuple("run-alpha-111")
        assert tuple_1 is not None
        assert tuple_1.checkpoint["channel_values"]["run_tag"] == "alpha"
        assert tuple_1.checkpoint["channel_values"]["data"] == "processed-alpha"

        # Verify run beta checkpoint
        tuple_2 = await manager.get_checkpoint_tuple("run-beta-222")
        assert tuple_2 is not None
        assert tuple_2.checkpoint["channel_values"]["run_tag"] == "beta"
        assert tuple_2.checkpoint["channel_values"]["data"] == "processed-beta"

        # Verify non-existent run gamma
        tuple_3 = await manager.get_checkpoint_tuple("run-gamma-333")
        assert tuple_3 is None


class TestNexCheckpointerManagerPostgres:
    """Tests for the PostgreSQL path using mocked psycopg + AsyncPostgresSaver."""

    @pytest.mark.asyncio
    async def test_setup_with_mocked_postgres(self) -> None:
        """setup() with valid DSN calls AsyncPostgresSaver.setup() exactly once."""
        mock_conn = AsyncMock()
        mock_saver = AsyncMock()
        mock_saver.setup = AsyncMock()

        try:
            import langgraph.checkpoint.postgres.aio as _pg_aio
            import psycopg

            with (
                patch.object(psycopg.AsyncConnection, "connect", AsyncMock(return_value=mock_conn)),
                patch.object(_pg_aio, "AsyncPostgresSaver", return_value=mock_saver),
            ):
                manager = NexCheckpointerManager()
                await manager.setup(
                    dsn="postgres://nex:password@postgres:5432/nex",
                    checkpoint_enabled=True,
                )

                assert manager.is_ready
                assert not manager.using_memory
                mock_saver.setup.assert_awaited_once()
        except ImportError:
            pytest.skip("psycopg or langgraph-checkpoint-postgres not installed in this environment")

    @pytest.mark.asyncio
    async def test_setup_raises_on_connection_error(self) -> None:
        """setup() raises CheckpointerSetupError when psycopg fails to connect."""
        try:
            import psycopg

            with patch.object(psycopg.AsyncConnection, "connect", AsyncMock(side_effect=Exception("Connection refused"))):
                manager = NexCheckpointerManager()
                with pytest.raises(CheckpointerSetupError) as exc_info:
                    await manager.setup(
                        dsn="postgres://nex:bad@postgres:5432/nex",
                        checkpoint_enabled=True,
                    )
                assert "Connection refused" in exc_info.value.message
        except ImportError:
            pytest.skip("psycopg not installed in this environment")
