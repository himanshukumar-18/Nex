"""
NEX Agent Runs — Controlled Event Catalog, Schemas & Sanitization (Phase 5).

Provides centralized, versioned event type definitions, validation, and payload
sanitization for the real-time agent observability system.
"""

from __future__ import annotations

import json
from typing import Any

# ---------------------------------------------------------------------------
# Schema version
# ---------------------------------------------------------------------------
EVENT_SCHEMA_VERSION = "1.0"
MAX_EVENT_DATA_BYTES = 64 * 1024  # 64 KB payload boundary

# ---------------------------------------------------------------------------
# Event Catalog Constants
# ---------------------------------------------------------------------------

# Run lifecycle
RUN_CREATED = "run.created"
RUN_QUEUED = "run.queued"
RUN_STARTED = "run.started"
RUN_WAITING_APPROVAL = "run.waiting_approval"
RUN_APPROVAL_GRANTED = "run.approval.granted"
RUN_APPROVAL_REJECTED = "run.approval.rejected"
RUN_COMPLETED = "run.completed"
RUN_FAILED = "run.failed"
RUN_CANCELLED = "run.cancelled"

# Workflow progress
WORKFLOW_STARTED = "workflow.started"
WORKFLOW_STAGE_STARTED = "workflow.stage.started"
WORKFLOW_STAGE_COMPLETED = "workflow.stage.completed"
WORKFLOW_STAGE_FAILED = "workflow.stage.failed"
WORKFLOW_COMPLETED = "workflow.completed"

# Node activity
WORKFLOW_NODE_STARTED = "workflow.node.started"
WORKFLOW_NODE_COMPLETED = "workflow.node.completed"
WORKFLOW_NODE_FAILED = "workflow.node.failed"
WORKFLOW_NODE_RETRYING = "workflow.node.retrying"
WORKFLOW_NODE_INTERRUPTED = "workflow.node.interrupted"

# Tool activity
TOOL_STARTED = "tool.started"
TOOL_COMPLETED = "tool.completed"
TOOL_FAILED = "tool.failed"

# MCP governance & discovery activity
MCP_DISCOVERY_COMPLETED = "mcp.discovery.completed"
MCP_POLICY_DENIED = "mcp.policy.denied"
MCP_APPROVAL_REQUESTED = "mcp.approval.requested"
MCP_APPROVAL_RESOLVED = "mcp.approval.resolved"

# Isolated Docker code sandbox lifecycle (Step 17)
SANDBOX_QUEUED = "sandbox.queued"
SANDBOX_CREATING = "sandbox.creating"
SANDBOX_STARTED = "sandbox.started"
SANDBOX_COMPLETED = "sandbox.completed"
SANDBOX_FAILED = "sandbox.failed"
SANDBOX_TIMED_OUT = "sandbox.timed_out"
SANDBOX_CANCELLED = "sandbox.cancelled"
SANDBOX_CLEANED = "sandbox.cleaned"
SANDBOX_CLEANUP_FAILED = "sandbox.cleanup_failed"
SANDBOX_DENIED = "sandbox.denied"

# LLM activity
LLM_REQUEST_STARTED = "llm.request.started"
LLM_REQUEST_COMPLETED = "llm.request.completed"
LLM_REQUEST_FAILED = "llm.request.failed"
LLM_USAGE = "llm.usage"

# Execution telemetry
EXECUTION_PROGRESS = "execution.progress"
EXECUTION_WARNING = "execution.warning"
EXECUTION_LOG = "execution.log"
EXECUTION_METRIC = "execution.metric"

# Cancellation
RUN_CANCELLATION_REQUESTED = "run.cancellation.requested"
RUN_CANCELLATION_ACKNOWLEDGED = "run.cancellation.acknowledged"

# Backward compatibility legacy event types from Phase 1
LEGACY_CREATED = "created"
LEGACY_STARTED = "started"
LEGACY_APPROVAL_REQUIRED = "approval_required"
LEGACY_COMPLETED = "completed"
LEGACY_FAILED = "failed"
LEGACY_CANCELLATION_REQUESTED = "cancellation_requested"
LEGACY_CANCELLED = "cancelled"

LEGACY_TO_CATALOG_MAP: dict[str, str] = {
    LEGACY_CREATED: RUN_CREATED,
    LEGACY_STARTED: RUN_STARTED,
    LEGACY_APPROVAL_REQUIRED: EXECUTION_WARNING,
    LEGACY_COMPLETED: RUN_COMPLETED,
    LEGACY_FAILED: RUN_FAILED,
    LEGACY_CANCELLATION_REQUESTED: RUN_CANCELLATION_REQUESTED,
    LEGACY_CANCELLED: RUN_CANCELLED,
}

CATALOG_EVENTS: frozenset[str] = frozenset(
    {
        RUN_CREATED,
        RUN_QUEUED,
        RUN_STARTED,
        RUN_WAITING_APPROVAL,
        RUN_APPROVAL_GRANTED,
        RUN_APPROVAL_REJECTED,
        RUN_COMPLETED,
        RUN_FAILED,
        RUN_CANCELLED,
        WORKFLOW_STARTED,
        WORKFLOW_STAGE_STARTED,
        WORKFLOW_STAGE_COMPLETED,
        WORKFLOW_STAGE_FAILED,
        WORKFLOW_COMPLETED,
        WORKFLOW_NODE_STARTED,
        WORKFLOW_NODE_COMPLETED,
        WORKFLOW_NODE_FAILED,
        WORKFLOW_NODE_RETRYING,
        WORKFLOW_NODE_INTERRUPTED,
        TOOL_STARTED,
        TOOL_COMPLETED,
        TOOL_FAILED,
        MCP_DISCOVERY_COMPLETED,
        MCP_POLICY_DENIED,
        MCP_APPROVAL_REQUESTED,
        MCP_APPROVAL_RESOLVED,
        SANDBOX_QUEUED,
        SANDBOX_CREATING,
        SANDBOX_STARTED,
        SANDBOX_COMPLETED,
        SANDBOX_FAILED,
        SANDBOX_TIMED_OUT,
        SANDBOX_CANCELLED,
        SANDBOX_CLEANED,
        SANDBOX_CLEANUP_FAILED,
        SANDBOX_DENIED,
        LLM_REQUEST_STARTED,
        LLM_REQUEST_COMPLETED,
        LLM_REQUEST_FAILED,
        LLM_USAGE,
        EXECUTION_PROGRESS,
        EXECUTION_WARNING,
        EXECUTION_LOG,
        EXECUTION_METRIC,
        RUN_CANCELLATION_REQUESTED,
        RUN_CANCELLATION_ACKNOWLEDGED,
    }
)

ALL_ALLOWED_EVENTS: frozenset[str] = CATALOG_EVENTS | frozenset(LEGACY_TO_CATALOG_MAP.keys())

VALID_SEVERITIES: frozenset[str] = frozenset(
    {"debug", "info", "warning", "error", "critical"}
)

SENSITIVE_KEY_PATTERNS: frozenset[str] = frozenset(
    {
        "password",
        "secret",
        "token",
        "key",
        "auth",
        "authorization",
        "credentials",
        "private_key",
        "api_key",
        "internal_service_secret",
        "service_account",
    }
)


def normalize_event_type(raw_type: str) -> str:
    """Normalize legacy or dot-notated event type to canonical catalog string."""
    cleaned = raw_type.strip().lower()
    return LEGACY_TO_CATALOG_MAP.get(cleaned, cleaned)


def sanitize_event_data(data: Any) -> Any:
    """
    Recursively sanitize event data dictionary.

    Masks sensitive values whose keys match SENSITIVE_KEY_PATTERNS.
    Truncates strings exceeding 8192 characters.
    """
    if isinstance(data, dict):
        sanitized = {}
        for k, v in data.items():
            k_lower = str(k).lower()
            if any(p in k_lower for p in SENSITIVE_KEY_PATTERNS):
                if (
                    k_lower.endswith("_tokens")
                    or k_lower == "tokens"
                    or k_lower in ("key_components", "primary_key")
                ):
                    sanitized[k] = sanitize_event_data(v)
                else:
                    sanitized[k] = "[REDACTED]"
            else:
                sanitized[k] = sanitize_event_data(v)
        return sanitized
    elif isinstance(data, list):
        return [sanitize_event_data(item) for item in data]
    elif isinstance(data, str) and len(data) > 8192:
        return data[:8192] + " [TRUNCATED]"
    return data


def validate_event_payload(
    event_type: str,
    data: dict[str, Any] | None,
    severity: str = "info",
) -> tuple[str, dict[str, Any], str]:
    """
    Validate and sanitize event fields before persistence.

    Raises:
        ValueError: if event_type or severity is not permitted, or payload exceeds size limit.
    """
    normalized_type = normalize_event_type(event_type)
    if normalized_type not in CATALOG_EVENTS:
        raise ValueError(f"Unknown event type: '{event_type}'. Must be one of controlled catalog.")

    sev = severity.strip().lower()
    if sev not in VALID_SEVERITIES:
        sev = "info"

    clean_data = sanitize_event_data(data or {})

    # Check payload byte size
    try:
        encoded = json.dumps(clean_data).encode("utf-8")
        if len(encoded) > MAX_EVENT_DATA_BYTES:
            raise ValueError(
                f"Event payload size ({len(encoded)} bytes) exceeds maximum allowable limit of {MAX_EVENT_DATA_BYTES} bytes."
            )
    except (TypeError, ValueError) as exc:
        if "exceeds maximum" in str(exc):
            raise
        raise ValueError(f"Event payload data is not JSON serializable: {exc}") from exc

    return normalized_type, clean_data, sev
