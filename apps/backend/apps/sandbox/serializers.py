"""NEX Backend — Sandbox Serializers (Step 17)."""

from __future__ import annotations

from rest_framework import serializers

from apps.sandbox.models import SandboxExecution


class SandboxExecutionSerializer(serializers.ModelSerializer[SandboxExecution]):
    """Read-only serializer for user and frontend consumption."""

    repository_full_name = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = SandboxExecution
        fields = [
            "id",
            "execution_id",
            "repository",
            "repository_full_name",
            "agent_run",
            "runtime_profile",
            "command_profile",
            "argv",
            "image_ref",
            "workspace_mode",
            "network_mode",
            "status",
            "cleanup_status",
            "container_id_hash",
            "exit_code",
            "timed_out",
            "oom_killed",
            "stdout_excerpt",
            "stderr_excerpt",
            "stdout_bytes",
            "stderr_bytes",
            "truncated_stdout",
            "truncated_stderr",
            "staged_files",
            "staged_bytes",
            "skipped_files",
            "duration_ms",
            "test_report",
            "security_profile",
            "error_code",
            "error_message",
            "correlation_id",
            "is_active",
            "started_at",
            "completed_at",
            "cleaned_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_repository_full_name(self, obj: SandboxExecution) -> str | None:
        if obj.repository_id and obj.repository is not None:
            return obj.repository.full_name
        return None
