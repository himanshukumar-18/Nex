"""
NEX Agent Runtime — Redis Distributed Execution Claims & Fencing.

Guarantees distributed single-execution semantics across workers and restarts:
  - Atomic claim acquisition using Lua scripts in Redis DB 1.
  - Active lease renewal with owner token fencing protection.
  - Safe release preventing stale workers from deleting newer claims.
  - Ephemeral cancellation signals.
  - Fail-closed policy: execution requests are rejected if Redis is unavailable.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import redis.asyncio as aioredis
from app.core.config import settings
from app.core.exceptions import DependencyUnavailableError, NexRuntimeError
from redis.exceptions import RedisError

logger = logging.getLogger("agent_runtime.claims")

# ---------------------------------------------------------------------------
# Lua Scripts (executed atomically on Redis server)
# ---------------------------------------------------------------------------

# Acquire execution claim: checks terminal cache first, then sets claim key atomically NX EX
ACQUIRE_CLAIM_LUA = """
if redis.call('EXISTS', KEYS[2]) == 1 then
    local term_status = redis.call('GET', KEYS[2])
    return {0, 'TERMINAL', term_status or 'terminal'}
end
local acquired = redis.call('SET', KEYS[1], ARGV[3], 'NX', 'EX', ARGV[2])
if acquired then
    return {1, 'ACQUIRED', ''}
else
    local current = redis.call('GET', KEYS[1])
    return {0, 'ACTIVE', current or ''}
end
"""

# Renew active claim: checks owner token fencing before extending TTL
RENEW_CLAIM_LUA = """
local current = redis.call('GET', KEYS[1])
if current and string.find(current, ARGV[1], 1, true) then
    redis.call('EXPIRE', KEYS[1], ARGV[2])
    return 1
else
    return 0
end
"""

# Release active claim: checks owner token fencing, deletes claim, caches terminal state
RELEASE_CLAIM_LUA = """
local current = redis.call('GET', KEYS[1])
if current and string.find(current, ARGV[1], 1, true) then
    redis.call('DEL', KEYS[1])
    if ARGV[2] ~= '' and ARGV[2] ~= 'waiting_approval' then
        redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
    end
    return 1
else
    return 0
end
"""


class ExecutionClaimError(NexRuntimeError):
    """Raised when distributed claim coordination fails."""

    def __init__(self, message: str, code: str = "CLAIM_ERROR", status_code: int = 500, detail: Any = None) -> None:
        super().__init__(message=message, code=code, status_code=status_code, detail=detail)


class ClaimAlreadyActiveError(ExecutionClaimError):
    """Raised when an agent run is already executing."""

    def __init__(self, run_id: str, current_data: dict[str, Any] | None = None) -> None:
        super().__init__(
            message=f"Agent run '{run_id}' is already actively executing.",
            code="ALREADY_ACTIVE",
            status_code=409,
            detail={"run_id": run_id, "active_claim": current_data or {}},
        )
        self.run_id = run_id
        self.current_data = current_data or {}


class ClaimTerminalError(ExecutionClaimError):
    """Raised when attempting to execute a run that has already finished."""

    def __init__(self, run_id: str, terminal_status: str) -> None:
        super().__init__(
            message=f"Agent run '{run_id}' has already reached terminal state '{terminal_status}'.",
            code="RUN_TERMINAL",
            status_code=409,
            detail={"run_id": run_id, "terminal_status": terminal_status},
        )
        self.run_id = run_id
        self.terminal_status = terminal_status


class ExecutionClaimManager:
    """
    Manages atomic Redis DB 1 execution claims, lease renewals, and cancellations.
    """

    def __init__(self, redis_client: aioredis.Redis) -> None:
        self.redis = redis_client
        self._acquire_script = self.redis.register_script(ACQUIRE_CLAIM_LUA)
        self._renew_script = self.redis.register_script(RENEW_CLAIM_LUA)
        self._release_script = self.redis.register_script(RELEASE_CLAIM_LUA)

    @staticmethod
    def claim_key(run_id: str) -> str:
        return f"nex:run:{run_id}:claim"

    @staticmethod
    def cancel_key(run_id: str) -> str:
        return f"nex:run:{run_id}:cancel"

    @staticmethod
    def terminal_key(run_id: str) -> str:
        return f"nex:run:{run_id}:terminal"

    async def acquire_claim(
        self,
        *,
        run_id: str,
        command: str,
        attempt_id: str,
        owner_token: str,
        correlation_id: str = "",
        lease_ttl: int | None = None,
    ) -> dict[str, Any]:
        """
        Acquire an atomic execution claim for the specified run.

        Raises:
            ClaimAlreadyActiveError: if the run is currently running.
            ClaimTerminalError: if the run has already completed/failed.
            DependencyUnavailableError: if Redis is unreachable (fail-closed).
        """
        ttl = lease_ttl or settings.execution_lease_ttl_seconds
        started_at = time.time()
        payload = {
            "run_id": run_id,
            "attempt_id": attempt_id,
            "owner_token": owner_token,
            "command": command,
            "status": "running",
            "started_at": started_at,
            "lease_ttl": ttl,
            "correlation_id": correlation_id,
        }
        payload_json = json.dumps(payload)

        try:
            result = await self._acquire_script(
                keys=[self.claim_key(run_id), self.terminal_key(run_id)],
                args=[owner_token, ttl, payload_json],
            )
        except (RedisError, OSError) as exc:
            logger.error("Redis failure during claim acquisition for run '%s': %s", run_id, exc)
            raise DependencyUnavailableError(
                message="Execution claim service is unavailable. Fail-closed policy enforced.",
                detail=str(exc),
            ) from exc

        success, reason, extra = result[0], result[1], result[2]

        if reason == "TERMINAL":
            logger.warning("Execution rejected for terminal run '%s' (status=%s)", run_id, extra)
            raise ClaimTerminalError(run_id=run_id, terminal_status=str(extra))

        if not success:
            logger.warning("Duplicate execution claim rejected for run '%s' (already active)", run_id)
            current_data = {}
            if extra:
                try:
                    current_data = json.loads(extra)
                except Exception:
                    pass
            raise ClaimAlreadyActiveError(run_id=run_id, current_data=current_data)

        logger.info(
            "Acquired execution claim for run '%s' [attempt_id=%s, owner=%s, ttl=%ds]",
            run_id,
            attempt_id,
            owner_token[:16],
            ttl,
        )
        return payload

    async def renew_claim(
        self,
        *,
        run_id: str,
        owner_token: str,
        lease_ttl: int | None = None,
    ) -> bool:
        """
        Extend the active lease TTL if the caller owns the claim.
        Returns True if renewed, False if claim was lost/stolen.
        """
        ttl = lease_ttl or settings.execution_lease_ttl_seconds
        try:
            res = await self._renew_script(
                keys=[self.claim_key(run_id)],
                args=[owner_token, ttl],
            )
            return bool(res == 1)
        except (RedisError, OSError) as exc:
            logger.warning("Failed to renew execution claim for run '%s': %s", run_id, exc)
            return False

    async def release_claim(
        self,
        *,
        run_id: str,
        owner_token: str,
        terminal_status: str = "",
        terminal_ttl: int | None = None,
    ) -> bool:
        """
        Atomically release the execution claim if the caller owns it.
        Optionally caches terminal status to prevent future duplicate dispatches.
        """
        t_ttl = terminal_ttl or settings.terminal_cache_ttl_seconds
        try:
            res = await self._release_script(
                keys=[self.claim_key(run_id), self.terminal_key(run_id)],
                args=[owner_token, terminal_status, t_ttl],
            )
            released = bool(res == 1)
            if released:
                logger.info(
                    "Released execution claim for run '%s' [terminal_status=%s]",
                    run_id,
                    terminal_status or "none",
                )
            else:
                logger.warning(
                    "Release claim skipped for run '%s': owner token mismatch or already expired",
                    run_id,
                )
            return released
        except (RedisError, OSError) as exc:
            logger.error("Error releasing execution claim for run '%s': %s", run_id, exc)
            return False

    async def get_claim(self, run_id: str) -> dict[str, Any] | None:
        """Fetch active claim data from Redis if present."""
        try:
            raw = await self.redis.get(self.claim_key(run_id))
            if raw:
                return json.loads(raw)
            return None
        except (RedisError, OSError) as exc:
            logger.warning("Error fetching claim for run '%s': %s", run_id, exc)
            return None

    async def set_cancellation_signal(self, run_id: str, ttl: int = 300) -> None:
        """Set ephemeral cancellation flag in Redis for cross-worker visibility."""
        try:
            await self.redis.set(self.cancel_key(run_id), "1", ex=ttl)
            logger.info("Set Redis cancellation signal for run '%s' [ttl=%ds]", run_id, ttl)
        except (RedisError, OSError) as exc:
            logger.warning("Failed to set Redis cancellation signal for run '%s': %s", run_id, exc)

    async def is_cancellation_signaled(self, run_id: str) -> bool:
        """Check whether cancellation signal is present in Redis."""
        try:
            val = await self.redis.get(self.cancel_key(run_id))
            return val is not None
        except (RedisError, OSError):
            return False

    async def clear_cancellation_signal(self, run_id: str) -> None:
        """Clear ephemeral cancellation signal from Redis."""
        try:
            await self.redis.delete(self.cancel_key(run_id))
        except (RedisError, OSError):
            pass
