"""Exceptions for Agent Runtime Sandbox Integration (Step 17)."""

from __future__ import annotations


class SandboxRuntimeError(RuntimeError):
    """Base error for sandbox orchestration inside Agent Runtime."""

    def __init__(self, code: str, message: str, *, status_code: int = 500) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class SandboxAuthorizationError(SandboxRuntimeError):
    """Raised when Django denies sandbox authorization (IDOR, quota, disabled)."""

    def __init__(self, message: str, *, code: str = "SANDBOX_AUTHORIZATION_DENIED") -> None:
        super().__init__(code=code, message=message, status_code=403)


class SandboxControllerUnavailableError(SandboxRuntimeError):
    """Raised when the isolated sandbox-controller service is unreachable or unhealthy."""

    def __init__(self, message: str, *, code: str = "SANDBOX_CONTROLLER_UNAVAILABLE") -> None:
        super().__init__(code=code, message=message, status_code=503)
