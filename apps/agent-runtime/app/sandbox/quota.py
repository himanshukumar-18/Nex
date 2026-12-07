"""NEX Agent Runtime — Atomic Redis Sandbox Concurrency Quotas & Fenced Leases.

Uses Redis DB 1 Lua scripts matching NEX's distributed claim fencing pattern:
  - Atomic per-user and global active execution caps (ZSET + score expiration).
  - Automatic pruning of expired crashed-worker leases before quota evaluation.
  - Owner-token lease fencing on renewal and release (prevents stale worker unlocks).
  - Fail-closed behavior when Redis coordination is unreachable.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import Awaitable
from typing import Any, cast

import redis.asyncio as aioredis
from app.core.config import settings
from app.sandbox.exceptions import SandboxRuntimeError
from redis.exceptions import RedisError

logger = logging.getLogger("agent_runtime.sandbox.quota")

ACQUIRE_SANDBOX_SLOTS_LUA = """
if redis.call('EXISTS', KEYS[3]) == 1 then
    return {0, 'DUPLICATE', ''}
end
local now = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)

local user_cnt = redis.call('ZCARD', KEYS[1])
if user_cnt >= tonumber(ARGV[6]) then
    return {0, 'USER_QUOTA_EXCEEDED', tostring(user_cnt)}
end

local global_cnt = redis.call('ZCARD', KEYS[2])
if global_cnt >= tonumber(ARGV[7]) then
    return {0, 'GLOBAL_QUOTA_EXCEEDED', tostring(global_cnt)}
end

redis.call('SET', KEYS[3], ARGV[8], 'EX', tonumber(ARGV[5]))
redis.call('SET', KEYS[4], ARGV[8], 'EX', tonumber(ARGV[4]))
redis.call('ZADD', KEYS[1], tonumber(ARGV[3]), ARGV[1])
redis.call('ZADD', KEYS[2], tonumber(ARGV[3]), ARGV[1])
local zttl = math.max(tonumber(ARGV[4]) + 120, 300)
redis.call('EXPIRE', KEYS[1], zttl)
redis.call('EXPIRE', KEYS[2], zttl)
return {1, 'ACQUIRED', tostring(user_cnt + 1)}
"""

RENEW_SANDBOX_SLOTS_LUA = """
local current = redis.call('GET', KEYS[3])
if not current or not string.find(current, ARGV[2], 1, true) then
    return 0
end
local lease_ttl = tonumber(ARGV[4])
local expires_at = tonumber(ARGV[3])
redis.call('SET', KEYS[3], ARGV[5], 'EX', lease_ttl)
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
    redis.call('ZADD', KEYS[1], expires_at, ARGV[1])
end
if redis.call('ZSCORE', KEYS[2], ARGV[1]) then
    redis.call('ZADD', KEYS[2], expires_at, ARGV[1])
end
local zttl = math.max(lease_ttl + 120, 300)
redis.call('EXPIRE', KEYS[1], zttl)
redis.call('EXPIRE', KEYS[2], zttl)
return 1
"""

RELEASE_SANDBOX_SLOTS_LUA = """
local current = redis.call('GET', KEYS[3])
if current and not string.find(current, ARGV[2], 1, true) then
    return 0
end
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
if current then
    redis.call('DEL', KEYS[3])
end
return 1
"""


def _decode_val(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw) if raw is not None else ""


class SandboxQuotaCoordinator:
    """Atomic Redis-backed per-user and global concurrency quota coordinator."""

    def __init__(self, redis_client: aioredis.Redis) -> None:
        self._redis = redis_client

    @staticmethod
    def user_slots_key(user_id: str) -> str:
        return f"nex:sandbox:slots:user:{user_id}"

    @staticmethod
    def global_slots_key() -> str:
        return "nex:sandbox:slots:global"

    @staticmethod
    def idemp_key(execution_id: str) -> str:
        return f"nex:sandbox:idemp:{execution_id}"

    @staticmethod
    def lease_key(execution_id: str) -> str:
        return f"nex:sandbox:lease:{execution_id}"

    async def acquire(
        self,
        *,
        execution_id: str,
        user_id: str,
        run_id: str,
        owner_token: str,
        max_per_user: int | None = None,
        max_global: int | None = None,
        lease_ttl: int | None = None,
        idemp_ttl: int = 600,
    ) -> dict[str, Any]:
        """Atomically acquire idempotency lock, fenced lease, and user+global slots."""
        user_limit = max_per_user if max_per_user is not None else settings.sandbox_max_concurrent_per_user
        global_limit = max_global if max_global is not None else settings.sandbox_max_concurrent_global
        ttl = lease_ttl if lease_ttl is not None else settings.sandbox_slot_lease_ttl_seconds
        now = time.time()
        expires_at = now + float(ttl)
        payload = {
            "execution_id": execution_id,
            "user_id": user_id,
            "run_id": run_id,
            "owner_token": owner_token,
            "expires_at": expires_at,
        }
        payload_json = json.dumps(payload)

        try:
            raw_call = self._redis.eval(
                ACQUIRE_SANDBOX_SLOTS_LUA,
                4,
                self.user_slots_key(user_id),
                self.global_slots_key(),
                self.idemp_key(execution_id),
                self.lease_key(execution_id),
                execution_id,
                f"{now:.6f}",
                f"{expires_at:.6f}",
                str(ttl),
                str(idemp_ttl),
                str(user_limit),
                str(global_limit),
                payload_json,
            )
            res = await cast(Awaitable[Any], raw_call) if inspect.isawaitable(raw_call) else raw_call
        except (RedisError, OSError) as exc:
            logger.error("Redis failure acquiring sandbox quota slot [exec=%s]: %s", execution_id, exc)
            raise SandboxRuntimeError(
                "SANDBOX_COORDINATION_UNAVAILABLE",
                "Sandbox concurrency coordination service is temporarily unavailable.",
                status_code=503,
            ) from exc

        ok = int(res[0]) if isinstance(res, (list, tuple)) and res else 0
        code = _decode_val(res[1]) if isinstance(res, (list, tuple)) and len(res) > 1 else "ERROR"
        extra = _decode_val(res[2]) if isinstance(res, (list, tuple)) and len(res) > 2 else ""

        if ok != 1:
            if code == "DUPLICATE":
                raise SandboxRuntimeError(
                    "SANDBOX_DUPLICATE_EXECUTION",
                    f"Duplicate sandbox execution ID '{execution_id}'.",
                    status_code=409,
                )
            if code == "USER_QUOTA_EXCEEDED":
                raise SandboxRuntimeError(
                    "SANDBOX_USER_QUOTA_EXCEEDED",
                    f"User concurrent sandbox execution limit ({user_limit}) reached (active={extra}).",
                    status_code=429,
                )
            if code == "GLOBAL_QUOTA_EXCEEDED":
                raise SandboxRuntimeError(
                    "SANDBOX_GLOBAL_QUOTA_EXCEEDED",
                    f"Global sandbox execution capacity limit ({global_limit}) reached (active={extra}).",
                    status_code=429,
                )
            raise SandboxRuntimeError(
                "SANDBOX_COORDINATION_ERROR",
                f"Failed to acquire sandbox execution slot ({code}).",
                status_code=503,
            )
        return payload

    async def renew(
        self,
        *,
        execution_id: str,
        user_id: str,
        run_id: str,
        owner_token: str,
        lease_ttl: int | None = None,
    ) -> bool:
        """Renew slot scores and lease TTL atomically if owner_token matches."""
        ttl = lease_ttl if lease_ttl is not None else settings.sandbox_slot_lease_ttl_seconds
        expires_at = time.time() + float(ttl)
        payload_json = json.dumps(
            {
                "execution_id": execution_id,
                "user_id": user_id,
                "run_id": run_id,
                "owner_token": owner_token,
                "expires_at": expires_at,
            }
        )
        try:
            raw_call = self._redis.eval(
                RENEW_SANDBOX_SLOTS_LUA,
                3,
                self.user_slots_key(user_id),
                self.global_slots_key(),
                self.lease_key(execution_id),
                execution_id,
                owner_token,
                f"{expires_at:.6f}",
                str(ttl),
                payload_json,
            )
            res = await cast(Awaitable[Any], raw_call) if inspect.isawaitable(raw_call) else raw_call
            return int(res) == 1
        except (RedisError, OSError) as exc:
            logger.warning("Failed renewing sandbox slot lease [exec=%s]: %s", execution_id, exc)
            return False

    async def release(
        self,
        *,
        execution_id: str,
        user_id: str,
        owner_token: str,
    ) -> bool:
        """Release user and global slots atomically if lease owner_token matches."""
        try:
            raw_call = self._redis.eval(
                RELEASE_SANDBOX_SLOTS_LUA,
                3,
                self.user_slots_key(user_id),
                self.global_slots_key(),
                self.lease_key(execution_id),
                execution_id,
                owner_token,
            )
            res = await cast(Awaitable[Any], raw_call) if inspect.isawaitable(raw_call) else raw_call
            return int(res) == 1
        except (RedisError, OSError) as exc:
            logger.warning("Failed releasing sandbox slot [exec=%s]: %s", execution_id, exc)
            return False

    async def is_lease_active(self, execution_id: str) -> bool:
        """Check whether an execution lease key currently exists in Redis DB 1."""
        val = await self._redis.get(self.lease_key(execution_id))
        return bool(val)
