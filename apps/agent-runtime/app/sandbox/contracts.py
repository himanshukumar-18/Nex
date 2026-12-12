"""Typed contracts for communicating between Agent Runtime and Sandbox Controller."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class RuntimeProfile(StrEnum):
    PYTHON = "python"
    NODE = "node"


class CommandProfile(StrEnum):
    PYTEST = "pytest"
    PYTHON_UNITTEST = "python_unittest"
    RUFF_CHECK = "ruff_check"
    NODE_TEST = "node_test"
    VITEST = "vitest"


class WorkspaceMode(StrEnum):
    READ_ONLY = "read_only"
    ISOLATED_RW = "isolated_rw"


class StructuredTestFailure(BaseModel):
    """Bounded, secret-scrubbed failure details for one failed/errored test case."""

    model_config = ConfigDict(extra="ignore")

    test_name: str
    test_file: str = ""
    error_type: str = ""
    message: str = ""
    traceback: str = ""


class StructuredTestReport(BaseModel):
    """Structured test intelligence parsed alongside raw stdout/stderr."""

    model_config = ConfigDict(extra="ignore")

    report_status: str
    report_format: str = "none"
    framework: str = ""
    total_tests: int | None = None
    passed_tests: int | None = None
    failed_tests: int | None = None
    skipped_tests: int | None = None
    error_count: int | None = None
    duration_seconds: float | None = None
    failures: list[StructuredTestFailure] = Field(default_factory=list)
    truncated: bool = False
    parse_error: str = ""


class SandboxStatus(StrEnum):
    QUEUED = "queued"
    CREATING = "creating"
    RUNNING = "running"
    CANCELLING = "cancelling"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class CleanupStatus(StrEnum):
    PENDING = "pending"
    CLEANED = "cleaned"
    CLEANUP_FAILED = "cleanup_failed"


class SandboxRunSpec(BaseModel):
    """High-level execution request assembled inside Agent Runtime (zero raw Docker flags)."""

    model_config = ConfigDict(extra="forbid")

    execution_id: str | None = None
    run_id: str
    user_id: str
    repository_id: str
    correlation_id: str = ""
    runtime_profile: RuntimeProfile = RuntimeProfile.PYTHON
    command_profile: CommandProfile = CommandProfile.PYTEST
    extra_args: list[str] = Field(default_factory=list)
    target_path: str = ""
    workspace_mode: WorkspaceMode = WorkspaceMode.READ_ONLY
    timeout_seconds: int = 60
    memory_mb: int = 512
    cpu_cores: float = 1.0
    pids_limit: int = 64
    wait_for_completion: bool = True


class SandboxOutcome(BaseModel):
    """Structured outcome returned by sandbox-controller."""

    model_config = ConfigDict(extra="ignore")

    execution_id: str
    run_id: str
    user_id: str
    repository_id: str
    correlation_id: str = ""
    runtime_profile: str
    command_profile: str
    argv: list[str] = Field(default_factory=list)
    image_ref: str = ""
    workspace_mode: str = "read_only"
    status: str
    cleanup_status: str = "pending"
    container_id_hash: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    oom_killed: bool = False
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    truncated_stdout: bool = False
    truncated_stderr: bool = False
    log_stream_error: str = ""
    staged_files: int = 0
    staged_bytes: int = 0
    skipped_files: int = 0
    duration_ms: float | None = None
    test_report: StructuredTestReport | None = None
    security_profile: dict[str, Any] = Field(default_factory=dict)
    error_code: str = ""
    error_message: str = ""
    started_at: datetime | None = None
    completed_at: datetime | None = None
    cleaned_at: datetime | None = None
