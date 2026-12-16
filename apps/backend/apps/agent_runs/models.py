"""NEX Agent Runs — Models.

Defines the AgentRun and AgentRunEvent models for tracking autonomous AI
agent execution workflows through their full lifecycle.

Design decisions:
  - AgentRun is the authoritative record of a user-initiated AI task.
  - Status transitions are strictly validated in services/lifecycle.py —
    never scattered across views or serializers.
  - AgentRunEvent provides an ordered audit trail for timeline visualization.
  - Results and errors are structured JSON — extensible for future workflows.
  - No execution is started in Phase 1; runs begin as 'queued'.
"""

from typing import Any

from django.conf import settings
from django.db import models

from apps.core.models import BaseModel


class AgentRun(BaseModel):
    """
    Persistent record of an autonomous AI agent run.

    Lifecycle (Phase 1 — management only):
        QUEUED → RUNNING → COMPLETED
                         → FAILED
                         → WAITING_APPROVAL → RUNNING (future)
        QUEUED|RUNNING|WAITING_APPROVAL → CANCELLED

    Phase 2 will introduce actual dispatch to the FastAPI agent runtime.
    In Phase 1, all created runs remain in QUEUED status until Phase 2
    dispatches them to the execution engine.
    """

    class Command(models.TextChoices):
        INSPECT = "inspect", "Inspect"
        REVIEW = "review", "Review"
        FIX = "fix", "Fix"
        TEST = "test", "Test"
        SECURITY = "security", "Security"
        CODING = "coding", "Coding"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        WAITING_APPROVAL = "waiting_approval", "Waiting Approval"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    class Source(models.TextChoices):
        WEB = "web", "Web"
        CLI = "cli", "CLI"

    # ── Ownership ────────────────────────────────────────────────────────────
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="agent_runs",
        db_index=True,
        help_text="Authenticated NEX user who initiated this run.",
    )
    repository = models.ForeignKey(
        "repositories.Repository",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_runs",
        db_index=True,
        help_text="Target repository for this run (optional).",
    )

    # ── Run metadata ─────────────────────────────────────────────────────────
    command = models.CharField(
        max_length=32,
        choices=Command.choices,
        db_index=True,
        help_text="Agent command type (inspect, review, fix, test, security).",
    )
    title = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Short human-readable title for this run (optional).",
    )
    task_description = models.TextField(
        blank=True,
        default="",
        help_text="User-provided task description or prompt (untrusted input).",
    )
    source = models.CharField(
        max_length=16,
        choices=Source.choices,
        default=Source.WEB,
        help_text="Interface that initiated the run (web or CLI).",
    )
    config = models.JSONField(
        default=dict,
        blank=True,
        help_text="Validated execution configuration (model, scope, options).",
    )
    target_path = models.CharField(
        max_length=1024,
        blank=True,
        default="",
        help_text="Optional repository-relative target path for scoped inspection.",
    )
    commit_sha = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Git commit SHA at time of run initiation (optional).",
    )

    # ── Lifecycle ────────────────────────────────────────────────────────────
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
        help_text="Current lifecycle status of this run.",
    )

    # ── Results & errors ─────────────────────────────────────────────────────
    result = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Structured result data from the agent execution. "
            "Null until a terminal state is reached. "
            "Must never contain secrets, tokens, or sensitive credentials."
        ),
    )
    error = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Structured error information when run fails or is cancelled. "
            "Must never contain secrets or internal stack traces."
        ),
    )

    # ── Operational metadata ─────────────────────────────────────────────────
    execution_metadata = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "AI model/provider metadata, token usage, and execution metrics. "
            "Populated by Phase 2 execution engine — null in Phase 1."
        ),
    )

    # ── Additional timestamps ─────────────────────────────────────────────────
    started_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when execution began (Phase 2 sets this).",
    )
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when execution reached a terminal state.",
    )
    cancelled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when cancellation was applied.",
    )

    # ── Event Sequencing ──────────────────────────────────────────────────────
    next_sequence = models.PositiveIntegerField(
        default=1,
        db_index=True,
        help_text="Monotonically increasing sequence counter for events.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "Agent Run"
        verbose_name_plural = "Agent Runs"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "status"], name="agentrun_user_status_idx"),
            models.Index(fields=["user", "created_at"], name="agentrun_user_time_idx"),
            models.Index(fields=["user", "command"], name="agentrun_user_command_idx"),
            models.Index(fields=["repository", "status"], name="agentrun_repo_status_idx"),
            models.Index(fields=["status", "created_at"], name="agentrun_status_time_idx"),
        ]

    def __str__(self) -> str:
        return f"[{self.status.upper()}] {self.command} run by {self.user} ({self.id})"

    @property
    def is_terminal(self) -> bool:
        """Return True if this run has reached a terminal state."""
        return self.status in {
            self.Status.COMPLETED,
            self.Status.FAILED,
            self.Status.CANCELLED,
        }

    @property
    def is_cancellable(self) -> bool:
        """Return True if this run can still be cancelled."""
        return self.status in {
            self.Status.QUEUED,
            self.Status.RUNNING,
            self.Status.WAITING_APPROVAL,
        }

    @property
    def duration_seconds(self) -> float | None:
        """
        Return elapsed duration in seconds if both started and completed timestamps exist.
        Returns None if the run has not started or not yet completed.
        """
        if self.started_at and self.completed_at:
            return (self.completed_at - self.started_at).total_seconds()
        return None


class AgentRunEvent(BaseModel):
    """
    Ordered, sequenced event for an AgentRun.

    Records real-time workflow progression, node executions, tool invocations,
    LLM telemetry, and lifecycle state changes.
    Immutable once committed. Sequenced monotonically per run.
    """

    class EventType(models.TextChoices):
        # Legacy Phase 1 choices
        CREATED = "created", "Run Created"
        STARTED = "started", "Run Started"
        APPROVAL_REQUIRED = "approval_required", "Approval Required"
        COMPLETED = "completed", "Run Completed"
        FAILED = "failed", "Run Failed"
        CANCELLATION_REQUESTED = "cancellation_requested", "Cancellation Requested"
        CANCELLED = "cancelled", "Run Cancelled"

    run = models.ForeignKey(
        AgentRun,
        on_delete=models.CASCADE,
        related_name="events",
        db_index=True,
        help_text="Agent run this event belongs to.",
    )
    sequence = models.PositiveIntegerField(
        default=0,
        db_index=True,
        help_text="Monotonically increasing sequence number within the run.",
    )
    schema_version = models.CharField(
        max_length=16,
        default="1.0",
        help_text="Event schema version for forward/backward compatibility.",
    )
    event_type = models.CharField(
        max_length=64,
        db_index=True,
        help_text="Dot-notated catalog event type (e.g. workflow.node.completed) or legacy type.",
    )
    source = models.CharField(
        max_length=32,
        default="agent-runtime",
        db_index=True,
        help_text="Origin of the event (e.g. backend, agent-runtime, cli).",
    )
    workflow = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Workflow identifier (e.g. inspect, review).",
    )
    stage = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Current high-level workflow stage.",
    )
    node = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="LangGraph workflow node name if applicable.",
    )
    severity = models.CharField(
        max_length=16,
        default="info",
        db_index=True,
        help_text="Log severity level: debug, info, warning, error, critical.",
    )
    message = models.TextField(
        blank=True,
        default="",
        help_text="Human-readable event summary or log message.",
    )
    data = models.JSONField(
        default=dict,
        blank=True,
        help_text="Safe structured event payload (never secrets, tokens, or credentials).",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_run_events",
        help_text="User who triggered this event (null for system events).",
    )
    correlation_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Correlation ID tying this event to distributed request logs.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "Agent Run Event"
        verbose_name_plural = "Agent Run Events"
        ordering = ["sequence", "created_at"]
        indexes = [
            models.Index(fields=["run", "sequence"], name="agentevent_run_seq_idx"),
            models.Index(fields=["run", "event_type"], name="agentevent_run_type_idx"),
            models.Index(fields=["run", "created_at"], name="agentevent_run_time_idx"),
            models.Index(fields=["event_type", "created_at"], name="agentevent_type_time_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["run", "sequence"], name="agentevent_unique_run_seq"),
        ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if "metadata" in kwargs and "data" not in kwargs:
            kwargs["data"] = kwargs.pop("metadata")
        super().__init__(*args, **kwargs)

    @property
    def metadata(self) -> dict[str, Any]:
        """Backward compatibility property pointing to self.data."""
        return self.data

    @metadata.setter
    def metadata(self, val: dict[str, Any]) -> None:
        self.data = val

    def __str__(self) -> str:
        return f"[{self.sequence}] [{self.event_type}] run={self.run_id} at {self.created_at}"


class AgentRunContext(BaseModel):
    """
    Stores bounded repository context uploaded by the CLI for an AgentRun.

    Separating heavy file samples and manifests from AgentRun keeps the core
    AgentRun table compact, ensuring fast dashboard listing queries.
    File samples are purged when the run reaches a terminal state.
    """

    run = models.OneToOneField(
        AgentRun,
        on_delete=models.CASCADE,
        related_name="context",
        db_index=True,
        help_text="Agent run this context snapshot belongs to.",
    )
    target_path = models.CharField(
        max_length=1024,
        blank=True,
        default="",
        help_text="Target relative path inspected.",
    )
    git_branch = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Active Git branch when context was collected.",
    )
    commit_sha = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Git commit SHA at time of context collection.",
    )
    is_dirty = models.BooleanField(
        default=False,
        help_text="Whether working tree had uncommitted changes.",
    )
    total_files = models.IntegerField(
        default=0,
        help_text="Total files discovered in target workspace.",
    )
    total_bytes = models.BigIntegerField(
        default=0,
        help_text="Total bytes of discovered workspace files.",
    )
    file_inventory = models.JSONField(
        default=list,
        blank=True,
        help_text="Relative paths inventory of all discovered workspace files.",
    )
    manifests = models.JSONField(
        default=dict,
        blank=True,
        help_text="Discovered build/dependency manifests and contents.",
    )
    file_samples = models.JSONField(
        default=list,
        blank=True,
        help_text="Safe bounded file samples [{path, content, size, language, is_truncated}].",
    )
    stats = models.JSONField(
        default=dict,
        blank=True,
        help_text="Repository discovery statistics and detected language metrics.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "Agent Run Context"
        verbose_name_plural = "Agent Run Contexts"
        indexes = [
            models.Index(fields=["run", "created_at"], name="agentctx_run_time_idx"),
        ]

    def __str__(self) -> str:
        return f"Context for run {self.run_id} ({len(self.file_samples)} samples, {self.total_files} files)"


