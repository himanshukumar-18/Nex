"""
NEX Agent Runtime — Workflow Execution Context.

Encapsulates validated execution parameters, correlation tracing, and cooperative
cancellation tokens passed to workflow implementations.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any


@dataclass
class WorkflowContext:
    """Execution context provided to workflow execution handlers."""

    run_id: str
    command: str
    task_description: str = ""
    target_path: str = ""
    repository_id: str | None = None
    commit_sha: str | None = None
    user_id: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    correlation_id: str = ""
    attempt_id: str = ""
    resume: bool = False
    cancellation_event: asyncio.Event = field(default_factory=asyncio.Event)

    def is_cancelled(self) -> bool:
        """Check whether cancellation has been requested for this workflow."""
        return self.cancellation_event.is_set()

    def check_cancelled(self) -> None:
        """
        Raise asyncio.CancelledError if cancellation was requested.
        Call periodically in long-running cooperative loops.
        """
        if self.is_cancelled():
            raise asyncio.CancelledError(f"Workflow execution for run '{self.run_id}' was cancelled.")

