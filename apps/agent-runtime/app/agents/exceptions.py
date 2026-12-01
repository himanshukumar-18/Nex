"""
NEX Agent Runtime — Graph-Specific Exceptions (Phase 3 LangGraph Engine).

Defines domain exceptions for graph construction, node execution,
checkpointing, and LLM provider configuration failures.
All exceptions extend NexRuntimeError for consistent HTTP error envelope handling.
"""

from __future__ import annotations

from app.core.exceptions import NexRuntimeError


class GraphBuildError(NexRuntimeError):
    """Raised when a LangGraph StateGraph fails to build or compile."""

    def __init__(self, message: str, detail: object = None) -> None:
        super().__init__(
            message=message,
            code="GRAPH_BUILD_ERROR",
            status_code=500,
            detail=detail,
        )


class GraphExecutionError(NexRuntimeError):
    """Raised when graph execution encounters an unrecoverable error."""

    def __init__(self, message: str, detail: object = None) -> None:
        super().__init__(
            message=message,
            code="GRAPH_EXECUTION_ERROR",
            status_code=500,
            detail=detail,
        )


class CheckpointerNotReadyError(NexRuntimeError):
    """Raised when the checkpointer is accessed before setup() completes."""

    def __init__(self) -> None:
        super().__init__(
            message="LangGraph checkpointer is not initialized. Call setup() during application startup.",
            code="CHECKPOINTER_NOT_READY",
            status_code=503,
        )


class CheckpointerSetupError(NexRuntimeError):
    """Raised when PostgreSQL checkpointer setup (table creation) fails."""

    def __init__(self, message: str, detail: object = None) -> None:
        super().__init__(
            message=message,
            code="CHECKPOINTER_SETUP_ERROR",
            status_code=503,
            detail=detail,
        )


class LLMProviderError(NexRuntimeError):
    """Raised when LLM provider configuration is invalid or the provider is unavailable."""

    def __init__(self, message: str, detail: object = None, code: str = "LLM_PROVIDER_ERROR", status_code: int = 503) -> None:
        super().__init__(
            message=message,
            code=code,
            status_code=status_code,
            detail=detail,
        )


class LLMProviderNotConfiguredError(LLMProviderError):
    """Raised when a real LLM provider is selected but its API key is missing."""

    def __init__(self, provider: str) -> None:
        super().__init__(
            message=f"LLM provider '{provider}' requires an API key that is not configured.",
            detail={"provider": provider, "hint": f"Set the {provider.upper()}_API_KEY environment variable."},
            code="LLM_PROVIDER_NOT_CONFIGURED",
            status_code=503,
        )


class LLMAuthenticationError(LLMProviderError):
    """Raised when LLM provider rejects the API key or authorization credentials."""

    def __init__(self, message: str = "LLM provider authentication failed. Check API key.", detail: object = None) -> None:
        super().__init__(
            message=message,
            code="LLM_AUTH_ERROR",
            status_code=401,
            detail=detail,
        )


class LLMRateLimitError(LLMProviderError):
    """Raised when LLM provider rate limit or quota has been exceeded."""

    def __init__(self, message: str = "LLM provider rate limit exceeded.", retry_after: float | None = None, detail: object = None) -> None:
        d = detail if isinstance(detail, dict) else {}
        if retry_after is not None:
            d["retry_after_seconds"] = retry_after
        super().__init__(
            message=message,
            code="LLM_RATE_LIMIT",
            status_code=429,
            detail=d or None,
        )
        self.retry_after = retry_after


class LLMTimeoutError(LLMProviderError):
    """Raised when an LLM generation request exceeds timeout limits."""

    def __init__(self, message: str = "LLM request timed out.", timeout_seconds: float | None = None, detail: object = None) -> None:
        d = detail if isinstance(detail, dict) else {}
        if timeout_seconds is not None:
            d["timeout_seconds"] = timeout_seconds
        super().__init__(
            message=message,
            code="LLM_TIMEOUT",
            status_code=504,
            detail=d or None,
        )


class LLMInvalidRequestError(LLMProviderError):
    """Raised when the LLM request is malformed, context length is exceeded, or structured output fails."""

    def __init__(self, message: str, detail: object = None) -> None:
        super().__init__(
            message=message,
            code="LLM_INVALID_REQUEST",
            status_code=422,
            detail=detail,
        )


class LLMProviderUnavailableError(LLMProviderError):
    """Raised when the LLM provider service is temporarily unavailable (502/503)."""

    def __init__(self, message: str = "LLM provider service is temporarily unavailable.", detail: object = None) -> None:
        super().__init__(
            message=message,
            code="LLM_UNAVAILABLE",
            status_code=503,
            detail=detail,
        )


class LLMConfigurationError(LLMProviderError):
    """Raised when model configuration or fallback configuration is invalid."""

    def __init__(self, message: str, detail: object = None) -> None:
        super().__init__(
            message=message,
            code="LLM_CONFIG_ERROR",
            status_code=500,
            detail=detail,
        )


class ApprovalInterruption(NexRuntimeError):
    """Raised when graph execution is interrupted to await human authorization."""

    def __init__(self, action: str, description: str, pending_approval: dict[str, object]) -> None:
        super().__init__(
            message=f"Execution paused awaiting approval for '{action}': {description}",
            code="APPROVAL_REQUIRED",
            status_code=200,
            detail=pending_approval,
        )
        self.action = action
        self.description = description
        self.pending_approval = pending_approval


class ApprovalRejectedError(NexRuntimeError):
    """Raised when human reviewer explicitly rejects an approval request."""

    def __init__(self, action: str, reason: str = "") -> None:
        msg = f"Operation '{action}' was rejected by human reviewer."
        if reason:
            msg += f" Reason: {reason}"
        super().__init__(
            message=msg,
            code="APPROVAL_REJECTED",
            status_code=403,
            detail={"action": action, "reason": reason},
        )
        self.action = action
        self.reason = reason


class StateSafetyError(NexRuntimeError):
    """Raised when graph state contains unauthorized credentials, secrets, or oversized payload."""

    def __init__(self, message: str, detail: object = None) -> None:
        super().__init__(
            message=message,
            code="STATE_SAFETY_VIOLATION",
            status_code=400,
            detail=detail,
        )


class NodeExecutionError(NexRuntimeError):
    """Raised when a graph node encounters an unrecoverable execution error."""

    def __init__(self, node_name: str, message: str, detail: object = None) -> None:
        super().__init__(
            message=f"Node '{node_name}' execution failed: {message}",
            code="NODE_EXECUTION_ERROR",
            status_code=500,
            detail=detail,
        )
        self.node_name = node_name
