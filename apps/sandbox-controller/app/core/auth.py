"""NEX Sandbox Controller — Internal Service Authentication (Step 17).

Rejects every non-health HTTP request unless `X-Internal-Service-Key` matches
`INTERNAL_SERVICE_KEY` (or the previous rotation key) in constant time.
Never accepts user-supplied credentials or unauthenticated browser requests.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import Settings, get_settings

_EXEMPT_PATHS: frozenset[str] = frozenset(
    {"/health", "/health/", "/health/live", "/health/live/", "/health/ready", "/health/ready/"}
)


def _hash_digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


class InternalServiceAuthMiddleware(BaseHTTPMiddleware):
    """Constant-time shared-secret authentication for internal endpoints."""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if request.url.path in _EXEMPT_PATHS:
            return await call_next(request)

        cfg: Settings = getattr(request.app.state, "settings", None) or get_settings()
        supplied = request.headers.get("X-Internal-Service-Key", "")
        if not supplied:
            return JSONResponse(
                status_code=401,
                content={
                    "error": {
                        "code": "SANDBOX_AUTH_REQUIRED",
                        "message": "Internal service authentication key is required.",
                    }
                },
            )

        primary = cfg.internal_service_key.get_secret_value()
        matches_primary = hmac.compare_digest(_hash_digest(supplied), _hash_digest(primary))

        matches_prev = False
        if cfg.internal_service_key_previous is not None:
            prev = cfg.internal_service_key_previous.get_secret_value()
            if prev:
                matches_prev = hmac.compare_digest(_hash_digest(supplied), _hash_digest(prev))

        if not (matches_primary or matches_prev):
            return JSONResponse(
                status_code=403,
                content={
                    "error": {
                        "code": "SANDBOX_AUTH_INVALID",
                        "message": "Invalid internal service authentication key.",
                    }
                },
            )

        return await call_next(request)
