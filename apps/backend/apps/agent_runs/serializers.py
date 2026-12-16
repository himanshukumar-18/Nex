"""NEX Agent Runs — Serializers.

Provides read and write serializers for AgentRun and AgentRunEvent resources.

Design decisions:
  - AgentRunCreateSerializer: strict input validation for run creation.
  - AgentRunListSerializer: compact representation for paginated lists.
  - AgentRunDetailSerializer: full representation including events.
  - AgentRunEventSerializer: event list for timeline visualization.
  - target_path is validated to prevent directory traversal.
  - config is validated to only accept dict payloads.
  - repository is validated to enforce ownership.
"""

from __future__ import annotations

import re
from typing import Any

from rest_framework import serializers

from apps.agent_runs.models import AgentRun, AgentRunEvent


class AgentRunEventSerializer(serializers.ModelSerializer[AgentRunEvent]):
    """Serializer for run event entries in timeline/audit display."""

    actor_email = serializers.SerializerMethodField()
    metadata = serializers.JSONField(source="data", read_only=True)

    class Meta:
        model = AgentRunEvent
        fields = [
            "id",
            "sequence",
            "schema_version",
            "event_type",
            "source",
            "workflow",
            "stage",
            "node",
            "severity",
            "message",
            "data",
            "metadata",
            "actor_email",
            "correlation_id",
            "created_at",
        ]
        read_only_fields = fields

    def get_actor_email(self, obj: AgentRunEvent) -> str | None:
        if obj.actor_id:
            return obj.actor.email
        return None


class AgentRunRepositorySerializer(serializers.Serializer):
    """Compact repository reference embedded in run responses."""

    id = serializers.UUIDField()
    full_name = serializers.CharField()
    owner_login = serializers.CharField()
    html_url = serializers.URLField()


class AgentRunListSerializer(serializers.ModelSerializer[AgentRun]):
    """Compact serializer for paginated run list responses."""

    repository_full_name = serializers.SerializerMethodField()
    duration_seconds = serializers.FloatField(read_only=True)
    is_cancellable = serializers.BooleanField(read_only=True)

    class Meta:
        model = AgentRun
        fields = [
            "id",
            "command",
            "title",
            "task_description",
            "status",
            "source",
            "target_path",
            "repository_full_name",
            "is_cancellable",
            "duration_seconds",
            "created_at",
            "updated_at",
            "started_at",
            "completed_at",
            "cancelled_at",
        ]
        read_only_fields = fields

    def get_repository_full_name(self, obj: AgentRun) -> str | None:
        if obj.repository_id:
            return obj.repository.full_name
        return None


class AgentRunDetailSerializer(serializers.ModelSerializer[AgentRun]):
    """Full run representation including events, result, error, and metadata."""

    repository = serializers.SerializerMethodField()
    events = AgentRunEventSerializer(many=True, read_only=True)
    duration_seconds = serializers.FloatField(read_only=True)
    is_cancellable = serializers.BooleanField(read_only=True)
    is_terminal = serializers.BooleanField(read_only=True)

    class Meta:
        model = AgentRun
        fields = [
            "id",
            "command",
            "title",
            "task_description",
            "status",
            "source",
            "target_path",
            "commit_sha",
            "config",
            "repository",
            "result",
            "error",
            "execution_metadata",
            "is_cancellable",
            "is_terminal",
            "duration_seconds",
            "events",
            "created_at",
            "updated_at",
            "started_at",
            "completed_at",
            "cancelled_at",
        ]
        read_only_fields = fields

    def get_repository(self, obj: AgentRun) -> dict[str, Any] | None:
        if obj.repository_id:
            repo = obj.repository
            return {
                "id": str(repo.id),
                "full_name": repo.full_name,
                "owner_login": repo.owner_login,
                "html_url": repo.html_url,
            }
        return None


class AgentRunCreateSerializer(serializers.Serializer):
    """Validated input serializer for creating a new AgentRun."""

    command = serializers.ChoiceField(
        choices=AgentRun.Command.choices,
        help_text="Agent command type to execute.",
    )
    title = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        default="",
        help_text="Short human-readable title for this run.",
    )
    task_description = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=8192,
        help_text="User-provided task description or prompt.",
    )
    source = serializers.ChoiceField(
        choices=AgentRun.Source.choices,
        required=False,
        default=AgentRun.Source.WEB,
        help_text="Interface initiating the run (web or cli).",
    )
    repository = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text="UUID of the target repository (optional).",
    )
    target_path = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=1024,
        help_text="Repository-relative target path for scoped inspection.",
    )
    commit_sha = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=64,
        help_text="Git commit SHA at time of run initiation.",
    )
    config = serializers.DictField(
        required=False,
        default=dict,
        help_text="Execution configuration options.",
    )
    auto_dispatch = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Automatically dispatch execution to agent runtime upon creation.",
    )

    def validate_target_path(self, value: str) -> str:
        """Reject directory traversal patterns and normalize the path."""
        if not value:
            return value
        # Strip leading slashes
        value = value.lstrip("/")
        # Block traversal
        if ".." in value.split("/"):
            raise serializers.ValidationError(
                "target_path must not contain directory traversal sequences."
            )
        # Allow only safe path characters
        if not re.match(r"^[a-zA-Z0-9._\-/ ]+$", value):
            raise serializers.ValidationError(
                "target_path contains invalid characters."
            )
        return value

    def validate_commit_sha(self, value: str) -> str:
        """Validate commit SHA is a hex string if provided."""
        if value and not re.match(r"^[0-9a-fA-F]{7,64}$", value):
            raise serializers.ValidationError(
                "commit_sha must be a valid hex git commit SHA (7-64 characters)."
            )
        return value

    def validate_config(self, value: dict) -> dict:
        """Reject reserved internal keys and excessively large config payloads."""
        import json

        reserved_keys = [
            k for k in value if isinstance(k, str) and k.startswith("_nex_")
        ]
        if reserved_keys:
            raise serializers.ValidationError(
                "config payload must not contain reserved internal keys."
            )
        if len(json.dumps(value)) > 4096:
            raise serializers.ValidationError(
                "config payload exceeds maximum allowed size (4096 characters)."
            )
        return value

    def validate_repository(self, value: Any) -> Any:
        """Return the repository UUID for resolution in the view."""
        return value


class AgentRunCancelResponseSerializer(serializers.Serializer):
    """Response body for a successful run cancellation."""

    id = serializers.UUIDField()
    status = serializers.CharField()
    cancelled_at = serializers.DateTimeField()


_SENSITIVE_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.pkcs12",
    "*.pfx",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "*.secret",
    "credentials.json",
    "*service_account*.json",
    "*service-account*.json",
)


class AgentRunContextUploadSerializer(serializers.Serializer):
    """Serializer validating repository context upload from the CLI."""

    target_path = serializers.CharField(max_length=1024, required=False, default="")
    git_branch = serializers.CharField(max_length=255, required=False, default="")
    commit_sha = serializers.CharField(max_length=64, required=False, default="")
    is_dirty = serializers.BooleanField(required=False, default=False)
    total_files = serializers.IntegerField(required=False, default=0, min_value=0)
    total_bytes = serializers.IntegerField(required=False, default=0, min_value=0)
    file_inventory = serializers.ListField(
        child=serializers.CharField(max_length=1024),
        required=False,
        default=list,
    )
    manifests = serializers.DictField(
        child=serializers.CharField(allow_blank=True),
        required=False,
        default=dict,
    )
    file_samples = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
    )
    stats = serializers.DictField(required=False, default=dict)

    def validate_file_samples(self, samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Validate individual file samples for size, path traversal, and sensitive content."""
        import fnmatch

        if len(samples) > 500:
            raise serializers.ValidationError("Cannot upload more than 500 file samples in one context snapshot.")

        total_sample_bytes = 0
        max_file_bytes = 256 * 1024  # 256 KB max per file
        max_total_bytes = 5 * 1024 * 1024  # 5 MB max total sample content

        for sample in samples:
            path = sample.get("path", "")
            if not path or not isinstance(path, str):
                raise serializers.ValidationError("Each sample must have a non-empty string 'path'.")

            # Check for path traversal
            if ".." in path.split("/") or path.startswith("/"):
                raise serializers.ValidationError(f"Path traversal detected in file sample: '{path}'.")

            # Check for sensitive files
            filename = path.split("/")[-1]
            for pat in _SENSITIVE_PATTERNS:
                if fnmatch.fnmatch(filename, pat):
                    raise serializers.ValidationError(
                        f"Sensitive file pattern '{pat}' rejected in upload: '{path}'."
                    )

            content = sample.get("content", "")
            if not isinstance(content, str):
                raise serializers.ValidationError(f"Sample content for '{path}' must be text.")

            content_bytes = len(content.encode("utf-8"))
            if content_bytes > max_file_bytes:
                raise serializers.ValidationError(
                    f"Sample '{path}' exceeds max per-file size of {max_file_bytes} bytes."
                )

            total_sample_bytes += content_bytes

        if total_sample_bytes > max_total_bytes:
            raise serializers.ValidationError(
                f"Total file sample size ({total_sample_bytes} bytes) exceeds {max_total_bytes} bytes limit."
            )

        return samples


class AgentRunContextDetailSerializer(serializers.ModelSerializer):
    """Serializer representation of stored AgentRunContext."""

    class Meta:
        from apps.agent_runs.models import AgentRunContext
        model = AgentRunContext
        fields = [
            "id",
            "run_id",
            "target_path",
            "git_branch",
            "commit_sha",
            "is_dirty",
            "total_files",
            "total_bytes",
            "file_inventory",
            "manifests",
            "file_samples",
            "stats",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class AgentRunTelemetrySerializer(serializers.Serializer):
    """Aggregated execution telemetry metrics for an AgentRun."""

    run_id = serializers.UUIDField()
    status = serializers.CharField()
    duration_seconds = serializers.FloatField(allow_null=True)
    total_events = serializers.IntegerField()
    latest_sequence = serializers.IntegerField()
    current_stage = serializers.CharField(allow_blank=True)
    current_node = serializers.CharField(allow_blank=True)
    total_tokens = serializers.IntegerField()
    prompt_tokens = serializers.IntegerField()
    completion_tokens = serializers.IntegerField()
    models_used = serializers.ListField(child=serializers.CharField())
    stages = serializers.ListField(child=serializers.DictField())
    warning_count = serializers.IntegerField()
    error_count = serializers.IntegerField()


class AgentRunApprovalSerializer(serializers.Serializer):
    """Input serializer for approving or rejecting a run in WAITING_APPROVAL status."""

    approved = serializers.BooleanField(required=True)
    reason = serializers.CharField(required=False, default="", max_length=1000, allow_blank=True)
    explicit_risk_acknowledged = serializers.BooleanField(required=False, default=False)
    allow_deletions = serializers.BooleanField(required=False, default=False)



