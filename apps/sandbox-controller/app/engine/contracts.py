"""NEX Sandbox Controller — Strict API & Execution Contracts (Step 17).

Notice `ConfigDict(extra="forbid")` is used across inbound request schemas so
no caller can smuggle raw Docker Engine options (e.g. `privileged`, `binds`,
`cap_add`, `network_mode`, `env`, `image`) into the controller.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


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


class WorkspaceSource(StrEnum):
    """Selects canonical checkout (`/workspaces`) or Coding Agent run workspace (`/coding-workspaces`)."""

    CANONICAL = "canonical"
    CODING_WORKSPACE = "coding_workspace"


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


class TestReportStatus(StrEnum):
    """Availability and parsing outcome for structured test reports (Step 17.4)."""

    PARSED = "parsed"
    MISSING = "missing"
    MALFORMED = "malformed"
    OVERSIZED = "oversized"
    UNAVAILABLE = "unavailable"


class StructuredTestFailure(BaseModel):
    """Bounded, secret-scrubbed failure details for one failed/errored test case."""

    model_config = ConfigDict(extra="forbid")

    test_name: str
    test_file: str = ""
    error_type: str = ""
    message: str = ""
    traceback: str = ""


class StructuredTestReport(BaseModel):
    """Structured test intelligence parsed alongside raw sandbox stdout/stderr."""

    model_config = ConfigDict(extra="forbid")

    report_status: TestReportStatus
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


class SandboxExecutionRequest(BaseModel):
    """Typed, strictly bounded request sent by FastAPI agent-runtime only."""

    model_config = ConfigDict(extra="forbid")

    execution_id: str | None = Field(
        default=None,
        min_length=8,
        max_length=64,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{7,63}$",
        description="Idempotent execution identifier (alphanumeric, hyphen, underscore).",
    )
    run_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=1, max_length=64)
    correlation_id: str = Field(default="", max_length=64)
    runtime_profile: RuntimeProfile = Field(default=RuntimeProfile.PYTHON)
    command_profile: CommandProfile = Field(default=CommandProfile.PYTEST)
    extra_args: list[str] = Field(default_factory=list, max_length=16)
    target_path: str = Field(default="", max_length=256)
    workspace_mode: WorkspaceMode = Field(default=WorkspaceMode.READ_ONLY)
    workspace_source: WorkspaceSource = Field(default=WorkspaceSource.CANONICAL)
    coding_run_id: str = Field(default="", max_length=64)
    timeout_seconds: int = Field(default=60, ge=1, le=300)
    memory_mb: int = Field(default=512, ge=64, le=2048)
    cpu_cores: float = Field(default=1.0, gt=0.1, le=2.0)
    pids_limit: int = Field(default=64, ge=8, le=128)
    wait_for_completion: bool = Field(default=True)

    @field_validator("target_path", mode="before")
    @classmethod
    def sanitize_target_path(cls, v: Any) -> str:
        raw = str(v or "").strip()
        if not raw or raw == ".":
            return ""
        if raw.startswith("/") or "\\" in raw or "\x00" in raw:
            raise ValueError("target_path must be a safe relative POSIX path.")
        parts = [p for p in raw.split("/") if p]
        if any(p in (".", "..") for p in parts):
            raise ValueError("target_path must not contain traversal segments.")
        return "/".join(parts)

    @field_validator("coding_run_id", mode="before")
    @classmethod
    def sanitize_coding_run_id(cls, v: Any) -> str:
        raw = str(v or "").strip()
        if not raw:
            return ""
        if not _SAFE_RUN_ID_RE.fullmatch(raw):
            raise ValueError("coding_run_id must match safe identifier rules.")
        return raw

    @model_validator(mode="after")
    def validate_coding_workspace_binding(self) -> SandboxExecutionRequest:
        if self.workspace_source == WorkspaceSource.CODING_WORKSPACE:
            if not self.coding_run_id:
                raise ValueError(
                    "coding_run_id is required when workspace_source is 'coding_workspace'."
                )
            if self.coding_run_id != self.run_id.strip():
                raise ValueError(
                    "coding_run_id must match run_id for coding workspace execution."
                )
            if self.workspace_mode != WorkspaceMode.READ_ONLY:
                raise ValueError(
                    "workspace_mode must be 'read_only' when staging a coding workspace."
                )
        elif self.coding_run_id:
            raise ValueError(
                "coding_run_id is only allowed when workspace_source is 'coding_workspace'."
            )
        return self


class SecurityProfileSummary(BaseModel):
    """Auditable kernel and container isolation posture applied to an execution."""

    model_config = ConfigDict(extra="forbid")

    non_root_uid: int
    non_root_gid: int
    cap_drop_all: bool
    no_new_privileges: bool
    read_only_rootfs: bool
    network_disabled: bool
    network_mode: str
    seccomp_applied: bool
    seccomp_mode: str
    apparmor_applied: bool
    apparmor_profile: str | None = None
    rootless_daemon: bool
    pids_limit: int
    memory_mb: int
    cpu_cores: float


class SandboxExecutionResult(BaseModel):
    """Auditable execution state & bounded outputs returned to agent-runtime."""

    model_config = ConfigDict(extra="forbid")

    execution_id: str
    run_id: str
    user_id: str
    repository_id: str
    correlation_id: str = ""
    runtime_profile: RuntimeProfile
    command_profile: CommandProfile
    argv: list[str]
    image_ref: str
    workspace_mode: WorkspaceMode
    status: SandboxStatus
    cleanup_status: CleanupStatus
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
    security_profile: SecurityProfileSummary
    error_code: str = ""
    error_message: str = ""
    started_at: datetime | None = None
    completed_at: datetime | None = None
    cleaned_at: datetime | None = None


class HostSecurityCapabilities(BaseModel):
    """Explicit capability report queried from the Docker daemon."""

    model_config = ConfigDict(extra="forbid")

    docker_reachable: bool
    daemon_version: str = ""
    os_type: str = ""
    architecture: str = ""
    cgroup_driver: str = ""
    cgroup_version: str = ""
    seccomp_supported: bool = False
    apparmor_supported: bool = False
    rootless_supported: bool = False
    cgroupns_supported: bool = False
    security_options: list[str] = Field(default_factory=list)
    policy_ready: bool = False
    missing_required_controls: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    available_images: dict[str, bool] = Field(default_factory=dict)


class ReconcileReport(BaseModel):
    """Orphan container & staging directory reconciliation summary."""

    model_config = ConfigDict(extra="forbid")

    inspected_containers: int = 0
    preserved_active_containers: int = 0
    removed_orphan_containers: int = 0
    removed_staging_dirs: int = 0
    errors: list[str] = Field(default_factory=list)
