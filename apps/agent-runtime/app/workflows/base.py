"""
NEX Agent Runtime — Base Workflow Interface & Execution Contracts.

Establishes provider-independent contracts for AI workflow execution.
Future LangGraph workflows (Phase 3) will subclass BaseWorkflow.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from app.workflows.context import WorkflowContext


@dataclass
class WorkflowResult:
    """Standardized output returned by workflow execution."""

    success: bool
    status: str = "completed"  # 'completed', 'failed', 'cancelled'
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    @classmethod
    def completed(cls, result: dict[str, Any] | None = None) -> WorkflowResult:
        return cls(success=True, status="completed", result=result or {})

    @classmethod
    def failed(cls, code: str, message: str, detail: Any = None) -> WorkflowResult:
        return cls(
            success=False,
            status="failed",
            error={"code": code, "message": message, "detail": detail},
        )

    @classmethod
    def cancelled(cls, message: str = "Execution was cancelled.") -> WorkflowResult:
        return cls(
            success=False,
            status="cancelled",
            error={"code": "cancelled", "message": message},
        )

    @classmethod
    def waiting_approval(cls, pending_approval: dict[str, Any]) -> WorkflowResult:
        return cls(
            success=True,
            status="waiting_approval",
            result={"pending_approval": pending_approval},
        )


class BaseWorkflow(ABC):
    """
    Abstract interface for all NEX agent workflows.
    Decouples workflow coordination from specific AI reasoning or graph implementation.
    """

    @abstractmethod
    async def execute(self, ctx: WorkflowContext) -> WorkflowResult:
        """
        Execute the workflow with cooperative cancellation support.

        Args:
            ctx: Execution context and cooperative cancellation token.

        Returns:
            WorkflowResult: Structured success or failure payload.
        """
        raise NotImplementedError

