"""NEX Coding Agent — Explicit Task Lifecycle & Ownership Validation (Step 18.1)."""

from __future__ import annotations

from datetime import UTC, datetime

from app.agents.coding.contracts import CodingAgentState, CodingTask, CodingTaskStatus
from app.core.exceptions import NexRuntimeError

TERMINAL_TASK_STATUSES: frozenset[CodingTaskStatus] = frozenset(
    {
        CodingTaskStatus.COMPLETED,
        CodingTaskStatus.FAILED,
        CodingTaskStatus.CANCELLED,
        CodingTaskStatus.REJECTED,
    }
)

ALLOWED_TASK_TRANSITIONS: dict[CodingTaskStatus, frozenset[CodingTaskStatus]] = {
    CodingTaskStatus.SUBMITTED: frozenset(
        {
            CodingTaskStatus.UNDERSTANDING,
            CodingTaskStatus.CANCELLED,
            CodingTaskStatus.FAILED,
        }
    ),
    CodingTaskStatus.UNDERSTANDING: frozenset(
        {
            CodingTaskStatus.PLANNING,
            CodingTaskStatus.AWAITING_APPROVAL,
            CodingTaskStatus.REJECTED,
            CodingTaskStatus.CANCELLED,
            CodingTaskStatus.FAILED,
        }
    ),
    CodingTaskStatus.PLANNING: frozenset(
        {
            CodingTaskStatus.AWAITING_APPROVAL,
            CodingTaskStatus.IMPLEMENTING,
            CodingTaskStatus.REJECTED,
            CodingTaskStatus.CANCELLED,
            CodingTaskStatus.FAILED,
        }
    ),
    CodingTaskStatus.AWAITING_APPROVAL: frozenset(
        {
            CodingTaskStatus.IMPLEMENTING,
            CodingTaskStatus.REVIEWING,
            CodingTaskStatus.COMPLETED,
            CodingTaskStatus.REJECTED,
            CodingTaskStatus.CANCELLED,
            CodingTaskStatus.FAILED,
        }
    ),
    CodingTaskStatus.IMPLEMENTING: frozenset(
        {
            CodingTaskStatus.TESTING,
            CodingTaskStatus.REVIEWING,
            CodingTaskStatus.COMPLETED,
            CodingTaskStatus.REJECTED,
            CodingTaskStatus.FAILED,
            CodingTaskStatus.CANCELLED,
        }
    ),
    CodingTaskStatus.TESTING: frozenset(
        {
            CodingTaskStatus.REVIEWING,
            CodingTaskStatus.IMPLEMENTING,
            CodingTaskStatus.AWAITING_APPROVAL,
            CodingTaskStatus.COMPLETED,
            CodingTaskStatus.REJECTED,
            CodingTaskStatus.FAILED,
            CodingTaskStatus.CANCELLED,
        }
    ),
    CodingTaskStatus.REVIEWING: frozenset(
        {
            CodingTaskStatus.COMPLETED,
            CodingTaskStatus.IMPLEMENTING,
            CodingTaskStatus.AWAITING_APPROVAL,
            CodingTaskStatus.REJECTED,
            CodingTaskStatus.FAILED,
            CodingTaskStatus.CANCELLED,
        }
    ),
    CodingTaskStatus.COMPLETED: frozenset(
        {
            CodingTaskStatus.REVIEWING,
        }
    ),
    CodingTaskStatus.FAILED: frozenset(),
    CodingTaskStatus.CANCELLED: frozenset(),
    CodingTaskStatus.REJECTED: frozenset(),
}


class InvalidTaskTransitionError(NexRuntimeError):
    """Raised on an illegal CodingTask lifecycle state transition."""

    def __init__(self, current: CodingTaskStatus, target: CodingTaskStatus) -> None:
        super().__init__(
            message=f"Invalid coding task transition from '{current.value}' to '{target.value}'.",
            code="INVALID_CODING_TASK_TRANSITION",
            status_code=409,
            detail={"current_status": current.value, "target_status": target.value},
        )


class TaskOwnershipError(NexRuntimeError):
    """Raised when user or repository ownership context is missing or mismatched."""

    def __init__(self, message: str, *, code: str = "CODING_TASK_OWNERSHIP_DENIED") -> None:
        super().__init__(
            message=message,
            code=code,
            status_code=403,
        )


class IterationLimitExceededError(NexRuntimeError):
    """Raised when a coding task attempts to exceed its bounded retry/debug iteration limit."""

    def __init__(self, iteration_count: int, max_iterations: int) -> None:
        super().__init__(
            message=f"Coding task exceeded max iteration limit ({iteration_count}/{max_iterations}).",
            code="CODING_TASK_ITERATION_LIMIT",
            status_code=422,
            detail={"iteration_count": iteration_count, "max_iterations": max_iterations},
        )


def validate_task_transition(current: CodingTaskStatus, target: CodingTaskStatus) -> None:
    """Enforce the explicit CodingTask state machine."""
    allowed = ALLOWED_TASK_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidTaskTransitionError(current, target)


def transition_task_status(task: CodingTask, target: CodingTaskStatus) -> CodingTask:
    """Return a copy of CodingTask transitioned cleanly to `target`."""
    validate_task_transition(task.task_status, target)
    return task.model_copy(
        update={
            "task_status": target,
            "updated_at": datetime.now(UTC),
        }
    )


def advance_coding_state_status(
    state: CodingAgentState,
    target: CodingTaskStatus,
    *,
    increment_iteration: bool = False,
) -> CodingAgentState:
    """Transition CodingAgentState monotonically while enforcing bounded retry iterations."""
    next_iteration = state.iteration_count + (1 if increment_iteration else 0)
    if next_iteration > state.max_iterations:
        raise IterationLimitExceededError(next_iteration, state.max_iterations)

    updated_task = transition_task_status(state.task, target)
    return state.model_copy(
        update={
            "task": updated_task,
            "current_stage": target,
            "iteration_count": next_iteration,
        }
    )


def validate_task_ownership(
    *,
    task: CodingTask,
    actor_user_id: str | None,
    expected_repository_id: str | None = None,
) -> None:
    """Fail closed if user_id or repository_id does not match authorized CodingTask scope."""
    clean_actor = (actor_user_id or "").strip()
    if not clean_actor:
        raise TaskOwnershipError(
            "Authenticated user_id is required to execute or resume a coding task.",
            code="CODING_USER_REQUIRED",
        )
    if clean_actor != task.user_id:
        raise TaskOwnershipError(
            "Actor user_id does not match CodingTask owner.",
            code="CODING_USER_MISMATCH",
        )
    if expected_repository_id is not None:
        clean_repo = expected_repository_id.strip().lower()
        if clean_repo != task.repository_id.lower():
            raise TaskOwnershipError(
                "Repository scope does not match CodingTask repository_id.",
                code="CODING_REPOSITORY_MISMATCH",
            )
