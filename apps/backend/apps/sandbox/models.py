"""NEX Backend — SandboxExecution Persistent Audit Model (Step 17)."""

from __future__ import annotations

import re
from typing import Any

from django.conf import settings
from django.db import models

from apps.core.models import BaseModel

_SECRET_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(authorization|bearer|token|api[-_]?key|secret|password)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{16,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"sk-[A-Za-z0-9\-_]{16,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+ PRIVATE KEY-----"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----[\s\S]*$"),
)


def scrub_sandbox_text(text: str, *, max_chars: int = 65536) -> str:
    """Redact potential credentials and bound length before DB persistence."""
    if not text:
        return ""
    cleaned = text
    for pat in _SECRET_REDACT_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    return cleaned[:max_chars]


_VALID_REPORT_STATUSES: frozenset[str] = frozenset(
    {"parsed", "missing", "malformed", "oversized", "unavailable"}
)


def _clean_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _clean_nonneg_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return round(float(value), 4)
    return None


def sanitize_test_report(raw: Any) -> dict[str, Any]:
    """Scrub secrets and enforce size bounds on persisted structured test reports."""
    if not isinstance(raw, dict) or not raw:
        return {}

    raw_status = str(raw.get("report_status") or "unavailable").strip().lower()[:32]
    report_status = raw_status if raw_status in _VALID_REPORT_STATUSES else "unavailable"

    raw_failures = raw.get("failures")
    failures_out: list[dict[str, str]] = []
    truncated = bool(raw.get("truncated", False))
    if isinstance(raw_failures, list):
        if len(raw_failures) > 25:
            truncated = True
        for item in raw_failures[:25]:
            if not isinstance(item, dict):
                continue
            failures_out.append(
                {
                    "test_name": scrub_sandbox_text(str(item.get("test_name") or ""), max_chars=256),
                    "test_file": scrub_sandbox_text(str(item.get("test_file") or ""), max_chars=256),
                    "error_type": scrub_sandbox_text(str(item.get("error_type") or ""), max_chars=128),
                    "message": scrub_sandbox_text(str(item.get("message") or ""), max_chars=512),
                    "traceback": scrub_sandbox_text(str(item.get("traceback") or ""), max_chars=2048),
                }
            )

    return {
        "report_status": report_status,
        "report_format": scrub_sandbox_text(str(raw.get("report_format") or "none"), max_chars=32),
        "framework": scrub_sandbox_text(str(raw.get("framework") or ""), max_chars=64),
        "total_tests": _clean_nonneg_int(raw.get("total_tests")),
        "passed_tests": _clean_nonneg_int(raw.get("passed_tests")),
        "failed_tests": _clean_nonneg_int(raw.get("failed_tests")),
        "skipped_tests": _clean_nonneg_int(raw.get("skipped_tests")),
        "error_count": _clean_nonneg_int(raw.get("error_count")),
        "duration_seconds": _clean_nonneg_float(raw.get("duration_seconds")),
        "failures": failures_out,
        "truncated": truncated,
        "parse_error": scrub_sandbox_text(str(raw.get("parse_error") or ""), max_chars=512),
    }


class SandboxExecution(BaseModel):
    """Persistent execution and isolation audit record for each disposable sandbox container."""

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        CREATING = "creating", "Creating"
        RUNNING = "running", "Running"
        CANCELLING = "cancelling", "Cancelling"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        TIMED_OUT = "timed_out", "Timed Out"
        CANCELLED = "cancelled", "Cancelled"

    class CleanupStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        CLEANED = "cleaned", "Cleaned"
        CLEANUP_FAILED = "cleanup_failed", "Cleanup Failed"

    class WorkspaceMode(models.TextChoices):
        READ_ONLY = "read_only", "Read-Only"
        ISOLATED_RW = "isolated_rw", "Isolated Read-Write Copy"

    execution_id = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        help_text="Unique sandbox execution ID shared with sandbox-controller.",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sandbox_executions",
        help_text="User owning this sandbox execution.",
    )
    repository = models.ForeignKey(
        "repositories.Repository",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sandbox_executions",
        help_text="Authorized repository scoped into this sandbox.",
    )
    agent_run = models.ForeignKey(
        "agent_runs.AgentRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sandbox_executions",
        help_text="Parent AgentRun triggering this sandbox execution.",
    )
    runtime_profile = models.CharField(
        max_length=32,
        default="python",
        db_index=True,
        help_text="Allowlisted runtime profile (e.g. python, node).",
    )
    command_profile = models.CharField(
        max_length=64,
        default="pytest",
        help_text="Validated command profile executed inside the container.",
    )
    argv = models.JSONField(
        default=list,
        blank=True,
        help_text="Structured shell=False argv command vector.",
    )
    image_ref = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Allowlisted immutable sandbox container image reference.",
    )
    workspace_mode = models.CharField(
        max_length=32,
        choices=WorkspaceMode.choices,
        default=WorkspaceMode.READ_ONLY,
        help_text="Clean-room workspace mount mode.",
    )
    network_mode = models.CharField(
        max_length=64,
        default="none",
        help_text="Enforced container network mode (default 'none').",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.QUEUED,
        db_index=True,
        help_text="Current lifecycle state of the sandbox execution.",
    )
    cleanup_status = models.CharField(
        max_length=32,
        choices=CleanupStatus.choices,
        default=CleanupStatus.PENDING,
        db_index=True,
        help_text="Cleanup status of ephemeral container and staged workspace.",
    )
    container_id_hash = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Non-reversible SHA-256 prefix of container ID.",
    )
    exit_code = models.IntegerField(
        null=True,
        blank=True,
        help_text="Process exit code inside container, if terminated normally.",
    )
    timed_out = models.BooleanField(default=False)
    oom_killed = models.BooleanField(default=False)
    stdout_excerpt = models.TextField(blank=True, default="")
    stderr_excerpt = models.TextField(blank=True, default="")
    stdout_bytes = models.PositiveIntegerField(default=0)
    stderr_bytes = models.PositiveIntegerField(default=0)
    truncated_stdout = models.BooleanField(default=False)
    truncated_stderr = models.BooleanField(default=False)
    staged_files = models.PositiveIntegerField(default=0)
    staged_bytes = models.BigIntegerField(default=0)
    skipped_files = models.PositiveIntegerField(default=0)
    duration_ms = models.FloatField(null=True, blank=True)
    test_report = models.JSONField(
        default=dict,
        blank=True,
        help_text="Structured test counts and bounded failure details parsed alongside stdout/stderr (Step 17.4).",
    )
    security_profile = models.JSONField(
        default=dict,
        blank=True,
        help_text="Audited container security posture (non-root, cap_drop, seccomp, etc.).",
    )
    error_code = models.CharField(max_length=64, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    correlation_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    cleaned_at = models.DateTimeField(null=True, blank=True)

    ACTIVE_STATUSES = (Status.QUEUED, Status.CREATING, Status.RUNNING, Status.CANCELLING)

    class Meta(BaseModel.Meta):
        verbose_name = "Sandbox Execution"
        verbose_name_plural = "Sandbox Executions"
        indexes = [
            models.Index(fields=["user", "created_at"], name="sbx_exec_user_time_idx"),
            models.Index(fields=["agent_run", "created_at"], name="sbx_exec_run_time_idx"),
            models.Index(fields=["repository", "status"], name="sbx_exec_repo_stat_idx"),
        ]

    def __str__(self) -> str:
        return f"SandboxExecution({self.execution_id}, {self.command_profile}, {self.status})"

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES
