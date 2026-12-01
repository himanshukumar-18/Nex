"""
NEX Agent Runtime — Graph Node Interface & Utilities (Phase 3 LangGraph Engine).

Provides the abstract BaseNode interface that all NEX workflow nodes must
implement, plus ready-made utility nodes for common patterns such as
cancellation checks.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Any, ClassVar

from app.agents.state import AgentState

logger = logging.getLogger("agent_runtime.agents.nodes")


class BaseNode(ABC):
    """
    Abstract base for all NEX graph nodes.

    Each node receives the full AgentState and returns a partial state
    update dict. LangGraph merges the returned dict into the current state
    using the field-level reducers defined on AgentState.

    Implementations MUST:
    - Be async (use `async def __call__`)
    - Return a dict (may be partial — only updated fields needed)
    - Check `state["is_cancelled"]` between expensive operations
    - Never raise exceptions directly — catch and return error state instead

    Example subclass::

        class MyNode(BaseNode):
            name = "my_node"

            async def __call__(self, state: AgentState) -> dict[str, Any]:
                check_cancelled(state)
                # ... do work ...
                return {"result": {"answer": 42}}
    """

    #: Unique identifier for this node. Used as the graph node name.
    name: ClassVar[str]
    #: High-level workflow stage this node belongs to.
    stage: ClassVar[str] = ""
    #: Human-readable title for UI progress display.
    title: ClassVar[str] = ""

    @abstractmethod
    async def __call__(self, state: AgentState) -> dict[str, Any]:
        """
        Execute node logic and return a partial state update.

        Args:
            state: Current immutable graph state snapshot.

        Returns:
            Partial state update dict. Only include fields that change.
            Return {} to leave state unchanged.
        """
        raise NotImplementedError


def check_cancelled(state: AgentState) -> None:
    """
    Raise asyncio.CancelledError if the cancellation flag is set in state.

    Call this between expensive operations inside node __call__ to cooperate
    with the Phase 2 ExecutionCoordinator cancellation mechanism.

    Args:
        state: Current AgentState snapshot.

    Raises:
        asyncio.CancelledError: if state["is_cancelled"] is True.
    """
    if state.get("is_cancelled", False):
        run_id = state.get("run_id", "<unknown>")
        raise asyncio.CancelledError(
            f"Graph execution for run '{run_id}' was cancelled."
        )


class CancellationCheckNode(BaseNode):
    """
    Ready-made node that immediately checks the cancellation flag.

    Insert this node at the start of a graph (or between expensive nodes)
    to provide cooperative cancellation checkpoints without duplicating
    the cancellation check in every node.

    If `is_cancelled` is True, it sets an error payload and returns;
    the graph should route to END after this node when cancelled.
    """

    name: ClassVar[str] = "cancellation_check"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        if state.get("is_cancelled", False):
            run_id = state.get("run_id", "<unknown>")
            logger.info("Cancellation checkpoint triggered for run '%s'", run_id)
            return {
                "error": {
                    "code": "cancelled",
                    "message": f"Execution for run '{run_id}' was cancelled before graph entry.",
                }
            }
        return {}


class HumanApprovalGateNode(BaseNode):
    """
    Guards sensitive or high-risk operations (e.g. PR publishing, code mutations).

    Interruption semantics:
    - If no approval decision has been made, sets pending_approval in state and pauses.
    - If approval decision is approved=True, clears pending_approval and allows workflow to advance.
    - If approval decision is approved=False, terminates workflow with APPROVAL_REJECTED.
    """

    name: ClassVar[str] = "human_approval_gate"
    stage: ClassVar[str] = "approval_gate"
    title: ClassVar[str] = "Human Authorization Gate"

    def __init__(
        self,
        action: str = "high_risk_operation",
        description: str = "Human review required before proceeding with this action.",
        risk_level: str = "high",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.action = action
        self.description = description
        self.risk_level = risk_level
        self.details = details or {}

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        decision = state.get("approval_decision")

        # 1. Decision already rendered
        if decision:
            if decision.get("approved"):
                logger.info(
                    "Human approval granted for action '%s' by actor '%s'",
                    self.action,
                    decision.get("actor_id", "unknown"),
                )
                return {"pending_approval": None}

            # Rejected by user
            reason = decision.get("reason", "Operation rejected by reviewer.")
            logger.warning("Human approval rejected for action '%s': %s", self.action, reason)
            return {
                "error": {
                    "code": "APPROVAL_REJECTED",
                    "message": f"Operation '{self.action}' was rejected by human reviewer. Reason: {reason}",
                    "detail": {"action": self.action, "reason": reason},
                },
                "is_cancelled": True,
            }

        # 2. No decision yet -> set pending_approval to trigger LangGraph pause
        logger.info(
            "Halting workflow for run '%s' awaiting human approval for '%s'",
            state.get("run_id"),
            self.action,
        )
        return {
            "pending_approval": {
                "action": self.action,
                "description": self.description,
                "risk_level": self.risk_level,
                "details": self.details,
            }
        }
