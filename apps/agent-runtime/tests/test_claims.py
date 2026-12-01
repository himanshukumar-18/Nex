"""
NEX Agent Runtime — Execution Claims & Fencing Unit Tests.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from app.core.claims import (
    ClaimAlreadyActiveError,
    ClaimTerminalError,
    ExecutionClaimManager,
)
from app.core.exceptions import DependencyUnavailableError
from redis.exceptions import ConnectionError as RedisConnectionError


@pytest.fixture
def mock_redis():
    client = MagicMock()
    # Mock register_script to return an AsyncMock
    client.register_script = MagicMock(return_value=AsyncMock())
    client.get = AsyncMock()
    client.set = AsyncMock()
    client.delete = AsyncMock()
    return client


@pytest.fixture
def claim_manager(mock_redis):
    return ExecutionClaimManager(mock_redis)


@pytest.mark.asyncio
async def test_acquire_claim_success(claim_manager):
    # Mock acquire script returning [1, 'ACQUIRED', '']
    claim_manager._acquire_script = AsyncMock(return_value=[1, "ACQUIRED", ""])

    result = await claim_manager.acquire_claim(
        run_id="run-1234",
        command="inspect",
        attempt_id="att-1",
        owner_token="worker-1:att-1:timestamp",
        correlation_id="corr-1",
    )

    assert result["run_id"] == "run-1234"
    assert result["command"] == "inspect"
    assert result["status"] == "running"
    assert result["attempt_id"] == "att-1"
    claim_manager._acquire_script.assert_awaited_once()


@pytest.mark.asyncio
async def test_acquire_claim_already_active_raises(claim_manager):
    # Mock acquire script returning [0, 'ACTIVE', '{"run_id": "run-1234"}']
    claim_manager._acquire_script = AsyncMock(
        return_value=[0, "ACTIVE", '{"run_id": "run-1234", "attempt_id": "existing"}']
    )

    with pytest.raises(ClaimAlreadyActiveError) as exc_info:
        await claim_manager.acquire_claim(
            run_id="run-1234",
            command="inspect",
            attempt_id="att-2",
            owner_token="worker-2:att-2:timestamp",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "ALREADY_ACTIVE"
    assert exc_info.value.run_id == "run-1234"


@pytest.mark.asyncio
async def test_acquire_claim_terminal_raises(claim_manager):
    # Mock acquire script returning [0, 'TERMINAL', 'completed']
    claim_manager._acquire_script = AsyncMock(
        return_value=[0, "TERMINAL", "completed"]
    )

    with pytest.raises(ClaimTerminalError) as exc_info:
        await claim_manager.acquire_claim(
            run_id="run-1234",
            command="inspect",
            attempt_id="att-3",
            owner_token="worker-3:att-3:timestamp",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "RUN_TERMINAL"
    assert exc_info.value.terminal_status == "completed"


@pytest.mark.asyncio
async def test_acquire_claim_redis_down_fail_closed(claim_manager):
    claim_manager._acquire_script = AsyncMock(
        side_effect=RedisConnectionError("Cannot connect to Redis DB 1")
    )

    with pytest.raises(DependencyUnavailableError) as exc_info:
        await claim_manager.acquire_claim(
            run_id="run-1234",
            command="inspect",
            attempt_id="att-4",
            owner_token="worker-4:att-4:timestamp",
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "SERVICE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_renew_claim_success(claim_manager):
    claim_manager._renew_script = AsyncMock(return_value=1)

    renewed = await claim_manager.renew_claim(
        run_id="run-1234",
        owner_token="worker-1:att-1:timestamp",
    )
    assert renewed is True
    claim_manager._renew_script.assert_awaited_once()


@pytest.mark.asyncio
async def test_renew_claim_stale_or_lost(claim_manager):
    claim_manager._renew_script = AsyncMock(return_value=0)

    renewed = await claim_manager.renew_claim(
        run_id="run-1234",
        owner_token="stale-worker:att-old:timestamp",
    )
    assert renewed is False


@pytest.mark.asyncio
async def test_release_claim_success_with_terminal_status(claim_manager):
    claim_manager._release_script = AsyncMock(return_value=1)

    released = await claim_manager.release_claim(
        run_id="run-1234",
        owner_token="worker-1:att-1:timestamp",
        terminal_status="completed",
    )
    assert released is True
    claim_manager._release_script.assert_awaited_once()


@pytest.mark.asyncio
async def test_release_claim_mismatched_token_rejected(claim_manager):
    claim_manager._release_script = AsyncMock(return_value=0)

    released = await claim_manager.release_claim(
        run_id="run-1234",
        owner_token="wrong-worker:att-other:timestamp",
        terminal_status="failed",
    )
    assert released is False


@pytest.mark.asyncio
async def test_cancellation_signals(claim_manager, mock_redis):
    # Set cancellation signal
    await claim_manager.set_cancellation_signal("run-999", ttl=60)
    mock_redis.set.assert_awaited_once_with("nex:run:run-999:cancel", "1", ex=60)

    # Check cancellation signaled True
    mock_redis.get.return_value = b"1"
    assert await claim_manager.is_cancellation_signaled("run-999") is True

    # Check cancellation signaled False
    mock_redis.get.return_value = None
    assert await claim_manager.is_cancellation_signaled("run-999") is False

    # Clear cancellation signal
    await claim_manager.clear_cancellation_signal("run-999")
    mock_redis.delete.assert_awaited_once_with("nex:run:run-999:cancel")
