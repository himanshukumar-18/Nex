"""
NEX Agent Runtime — Workflow Registry.

Extensible registry mapping command identifiers (inspect, review, fix, test, security)
to workflow implementations.
"""

from __future__ import annotations

import logging

from app.core.exceptions import NexRuntimeError
from app.workflows.base import BaseWorkflow

logger = logging.getLogger("agent_runtime.workflows")

# Explicit allowlist of recognized workflow commands
ALLOWED_COMMANDS: set[str] = {
    "inspect",
    "review",
    "fix",
    "test",
    "security",
    "coding",
}


class WorkflowNotImplementedError(NexRuntimeError):
    """Raised when a valid command is requested but no workflow handler is registered."""

    def __init__(self, command: str) -> None:
        super().__init__(
            message=f"Workflow '{command}' is recognized but not yet registered. Phase 3 LangGraph engine is installed — register a workflow implementation.",
            code="WORKFLOW_NOT_IMPLEMENTED",
            status_code=501,
            detail={"command": command, "phase": "Phase 3 LangGraph Foundation"},
        )
        self.command = command


class InvalidWorkflowCommandError(NexRuntimeError):
    """Raised when an unrecognized command identifier is supplied."""

    def __init__(self, command: str) -> None:
        super().__init__(
            message=f"Command '{command}' is not supported. Allowed: {sorted(ALLOWED_COMMANDS)}",
            code="UNSUPPORTED_COMMAND",
            status_code=422,
            detail={"command": command, "allowed": sorted(ALLOWED_COMMANDS)},
        )
        self.command = command


class WorkflowRegistry:
    """Registry maintaining active workflow implementations."""

    def __init__(self) -> None:
        self._registry: dict[str, BaseWorkflow] = {}

    def register(self, command: str, workflow: BaseWorkflow) -> None:
        """Register a workflow handler for a recognized command."""
        cmd = command.strip().lower()
        if cmd not in ALLOWED_COMMANDS:
            raise InvalidWorkflowCommandError(cmd)
        self._registry[cmd] = workflow
        logger.info("Registered workflow handler for '%s' (%s)", cmd, type(workflow).__name__)

    def unregister(self, command: str) -> None:
        """Remove a workflow handler."""
        cmd = command.strip().lower()
        self._registry.pop(cmd, None)

    def get(self, command: str) -> BaseWorkflow:
        """
        Resolve a workflow handler.

        Raises:
            InvalidWorkflowCommandError: if command is unrecognized.
            WorkflowNotImplementedError: if command is valid but has no registered handler.
        """
        cmd = command.strip().lower()
        if cmd not in ALLOWED_COMMANDS:
            raise InvalidWorkflowCommandError(cmd)
        workflow = self._registry.get(cmd)
        if workflow is None:
            raise WorkflowNotImplementedError(cmd)
        return workflow

    def has(self, command: str) -> bool:
        """Check whether a workflow handler is registered for the command."""
        return command.strip().lower() in self._registry

    def clear(self) -> None:
        """Clear all registered handlers (used in test teardown)."""
        self._registry.clear()


# Global workflow registry instance
workflow_registry = WorkflowRegistry()

