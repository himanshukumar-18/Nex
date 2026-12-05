"""
NEX Agent Runtime — Shared Agent State (Step 13 Production Hardening).

Defines the typed state structure shared across all NEX workflow graphs.
AgentState flows through every node in a StateGraph, with field-level
reducers controlling how concurrent updates are merged.

Security & Safety Contracts:
- No API keys, JWTs, private keys, or passwords may be stored in state.
- Bounded state growth prevents database checkpoint bloat.
- Human approval interruptions are tracked via pending_approval and approval_decision.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from app.agents.exceptions import StateSafetyError
from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict

logger = logging.getLogger("agent_runtime.agents.state")

SENSITIVE_KEY_PATTERNS = {
    "api_key",
    "secret",
    "password",
    "token",
    "access_token",
    "private_key",
    "auth",
}


class AgentState(TypedDict):
    """
    Shared mutable state flowing through all NEX workflow graphs.

    Field update semantics:
    - messages: append-only via add_messages reducer (never overwritten)
    - all other fields: last-write-wins (default LangGraph behaviour)
    """

    # Run identity — set once at graph entry, never modified by nodes
    run_id: str
    command: str
    task_description: str
    target_path: str
    repository_id: str | None
    commit_sha: str | None
    correlation_id: str
    user_id: str | None

    # LangChain message history — reduced with add_messages (append semantics)
    messages: Annotated[list[BaseMessage], add_messages]

    # Workflow output — set by terminal node
    result: dict[str, Any] | None
    error: dict[str, Any] | None

    # Cooperative cancellation flag — checked by nodes between units of work
    is_cancelled: bool

    # Human-in-the-loop approval tracking (Step 13)
    pending_approval: dict[str, Any] | None
    approval_decision: dict[str, Any] | None

    # MCP execution tracking (Step 16, non-secret telemetry only)
    mcp_tool_calls: list[dict[str, Any]]
    mcp_tool_results: list[dict[str, Any]]

    # Arbitrary per-run metadata (safe, non-secret values only)
    metadata: dict[str, Any]


def make_initial_state(
    *,
    run_id: str,
    command: str,
    task_description: str = "",
    target_path: str = "",
    repository_id: str | None = None,
    commit_sha: str | None = None,
    correlation_id: str = "",
    user_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> AgentState:
    """
    Construct a minimal initial AgentState for graph entry.

    All optional fields default to safe empty values.
    Never pre-populate result, error, or messages here.
    """
    return AgentState(
        run_id=run_id,
        command=command,
        task_description=task_description,
        target_path=target_path,
        repository_id=repository_id,
        commit_sha=commit_sha,
        correlation_id=correlation_id,
        user_id=user_id,
        messages=[],
        result=None,
        error=None,
        is_cancelled=False,
        pending_approval=None,
        approval_decision=None,
        mcp_tool_calls=[],
        mcp_tool_results=[],
        metadata=metadata or {},
    )


def validate_state_safety(state: AgentState, max_bytes: int = 512 * 1024) -> None:
    """
    Verify that state adheres to security contracts before persisting or checkpointing:
    1. Checks total payload size does not exceed max_bytes.
    2. Scans metadata and result dictionaries for dangerous secret keys or token values.

    Raises:
        StateSafetyError: if validation fails.
    """
    # 1. Secret scanning in metadata and result dictionaries
    def _scan_dict(d: dict[str, Any], path: str = "") -> None:
        for k, v in d.items():
            k_lower = str(k).lower()
            current_path = f"{path}.{k}" if path else str(k)

            # Check key name
            if any(pattern in k_lower for pattern in SENSITIVE_KEY_PATTERNS):
                if v and not str(v).startswith("masked_"):
                    raise StateSafetyError(
                        f"State safety violation: sensitive key '{current_path}' detected in graph state.",
                        detail={"field": current_path},
                    )

            # Check value patterns for common token prefixes
            if isinstance(v, str):
                if (
                    v.startswith("sk-")
                    or v.startswith("ghp_")
                    or v.startswith("gho_")
                    or v.startswith("nex_cli_")
                    or "BEGIN RSA PRIVATE KEY" in v
                    or "BEGIN PRIVATE KEY" in v
                ):
                    raise StateSafetyError(
                        f"State safety violation: raw credential pattern detected in '{current_path}'.",
                        detail={"field": current_path},
                    )
            elif isinstance(v, dict):
                _scan_dict(v, current_path)
            elif isinstance(v, list):
                _scan_list(v, current_path)

    def _scan_list(items: list[Any], path: str) -> None:
        for idx, item in enumerate(items):
            item_path = f"{path}[{idx}]"
            if isinstance(item, dict):
                _scan_dict(item, item_path)
            elif isinstance(item, list):
                _scan_list(item, item_path)
            elif isinstance(item, str):
                if (
                    item.startswith("sk-")
                    or item.startswith("ghp_")
                    or item.startswith("gho_")
                    or item.startswith("nex_cli_")
                    or "BEGIN RSA PRIVATE KEY" in item
                ):
                    raise StateSafetyError(
                        f"State safety violation: raw credential pattern detected in '{item_path}'.",
                        detail={"field": item_path},
                    )

    meta = state.get("metadata")
    if isinstance(meta, dict):
        _scan_dict(meta, "metadata")
    res = state.get("result")
    if isinstance(res, dict):
        _scan_dict(res, "result")
    mcp_calls = state.get("mcp_tool_calls")
    if isinstance(mcp_calls, list):
        _scan_list(mcp_calls, "mcp_tool_calls")
    mcp_results = state.get("mcp_tool_results")
    if isinstance(mcp_results, list):
        _scan_list(mcp_results, "mcp_tool_results")

    # 2. Size bounding check
    try:
        # Approximate size of state excluding messages (which are managed by LangChain)
        state_repr = json.dumps(
            {
                "run_id": state.get("run_id"),
                "result": state.get("result"),
                "error": state.get("error"),
                "metadata": state.get("metadata"),
                "mcp_tool_calls": state.get("mcp_tool_calls"),
                "mcp_tool_results": state.get("mcp_tool_results"),
            },
            default=str,
        )
        if len(state_repr.encode("utf-8")) > max_bytes:
            raise StateSafetyError(
                f"State safety violation: graph state size exceeds maximum limit of {max_bytes} bytes.",
                detail={"size_bytes": len(state_repr.encode("utf-8")), "max_bytes": max_bytes},
            )
    except (TypeError, ValueError):
        pass
