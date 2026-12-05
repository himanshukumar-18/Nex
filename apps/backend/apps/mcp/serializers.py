"""NEX MCP Public API Serializers (Step 16).

Strictly omits plaintext/encrypted secrets from all serialized output while
accepting non-plaintext credential references or encrypted tokens on write.
"""

from __future__ import annotations

from typing import Any

from rest_framework import serializers

from apps.mcp.models import (
    MCPApprovalRequest,
    MCPExecutionRecord,
    MCPPermission,
    MCPServer,
    MCPServerCredentialReference,
    MCPTool,
)


class MCPCredentialInputSerializer(serializers.Serializer):
    auth_type = serializers.ChoiceField(
        choices=MCPServerCredentialReference.AuthType.choices,
        default=MCPServerCredentialReference.AuthType.NONE,
    )
    header_name = serializers.CharField(max_length=128, required=False, default="Authorization", allow_blank=True)
    env_var_name = serializers.CharField(max_length=128, required=False, default="", allow_blank=True)
    secret_path = serializers.CharField(max_length=512, required=False, default="", allow_blank=True)
    raw_secret = serializers.CharField(
        max_length=4096,
        required=False,
        default="",
        allow_blank=True,
        write_only=True,
    )
    env_var_mappings = serializers.DictField(
        child=serializers.CharField(max_length=128),
        required=False,
        default=dict,
    )


class MCPServerSerializer(serializers.ModelSerializer):
    owner_email = serializers.EmailField(source="owner.email", read_only=True)
    repository_name = serializers.CharField(source="repository.full_name", read_only=True, default=None)
    tool_count = serializers.SerializerMethodField()
    credential_summary = serializers.SerializerMethodField()

    class Meta:
        model = MCPServer
        fields = [
            "id",
            "owner_id",
            "owner_email",
            "repository_id",
            "repository_name",
            "name",
            "slug",
            "description",
            "transport",
            "endpoint_url",
            "command",
            "args",
            "working_dir",
            "adapter_name",
            "is_enabled",
            "is_builtin",
            "status",
            "default_risk_level",
            "allowed_domains",
            "capabilities",
            "metadata_fingerprint",
            "connect_timeout_seconds",
            "tool_timeout_seconds",
            "last_connected_at",
            "last_error",
            "tool_count",
            "credential_summary",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_tool_count(self, obj: MCPServer) -> int:
        if hasattr(obj, "annotated_tool_count"):
            return int(obj.annotated_tool_count)
        return obj.tools.filter(is_available=True).count()

    def get_credential_summary(self, obj: MCPServer) -> dict[str, Any]:
        try:
            ref = obj.credential_ref
        except MCPServerCredentialReference.DoesNotExist:
            return {
                "auth_type": MCPServerCredentialReference.AuthType.NONE,
                "has_credentials": False,
                "secret_fingerprint": "",
                "rotated_at": None,
            }
        return {
            "auth_type": ref.auth_type,
            "header_name": ref.header_name,
            "env_var_name": ref.env_var_name,
            "secret_path": ref.secret_path,
            "env_var_mappings": dict(ref.env_var_mappings or {}),
            "secret_fingerprint": ref.secret_fingerprint,
            "rotated_at": ref.rotated_at,
            "has_credentials": ref.auth_type != MCPServerCredentialReference.AuthType.NONE,
        }


class MCPServerCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=128)
    slug = serializers.RegexField(regex=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$", max_length=64)
    description = serializers.CharField(max_length=2000, required=False, default="", allow_blank=True)
    transport = serializers.ChoiceField(choices=MCPServer.Transport.choices)
    repository_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    endpoint_url = serializers.CharField(max_length=2048, required=False, default="", allow_blank=True)
    command = serializers.CharField(max_length=256, required=False, default="", allow_blank=True)
    args = serializers.ListField(
        child=serializers.CharField(max_length=512),
        max_length=32,
        required=False,
        default=list,
    )
    working_dir = serializers.CharField(max_length=1024, required=False, default="", allow_blank=True)
    adapter_name = serializers.CharField(max_length=64, required=False, default="", allow_blank=True)
    default_risk_level = serializers.ChoiceField(
        choices=MCPServer.RiskLevel.choices,
        default=MCPServer.RiskLevel.READ,
    )
    allowed_domains = serializers.ListField(
        child=serializers.CharField(max_length=255),
        max_length=64,
        required=False,
        default=list,
    )
    connect_timeout_seconds = serializers.FloatField(min_value=1.0, max_value=120.0, default=10.0)
    tool_timeout_seconds = serializers.FloatField(min_value=1.0, max_value=300.0, default=30.0)
    credential = MCPCredentialInputSerializer(required=False)


class MCPServerUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=128, required=False)
    description = serializers.CharField(max_length=2000, required=False, allow_blank=True)
    endpoint_url = serializers.CharField(max_length=2048, required=False, allow_blank=True)
    command = serializers.CharField(max_length=256, required=False, allow_blank=True)
    args = serializers.ListField(
        child=serializers.CharField(max_length=512),
        max_length=32,
        required=False,
    )
    working_dir = serializers.CharField(max_length=1024, required=False, allow_blank=True)
    is_enabled = serializers.BooleanField(required=False)
    default_risk_level = serializers.ChoiceField(choices=MCPServer.RiskLevel.choices, required=False)
    allowed_domains = serializers.ListField(
        child=serializers.CharField(max_length=255),
        max_length=64,
        required=False,
    )
    connect_timeout_seconds = serializers.FloatField(min_value=1.0, max_value=120.0, required=False)
    tool_timeout_seconds = serializers.FloatField(min_value=1.0, max_value=300.0, required=False)
    credential = MCPCredentialInputSerializer(required=False)


class MCPToolSerializer(serializers.ModelSerializer):
    server_slug = serializers.CharField(source="server.slug", read_only=True)
    server_name = serializers.CharField(source="server.name", read_only=True)

    class Meta:
        model = MCPTool
        fields = [
            "id",
            "server_id",
            "server_slug",
            "server_name",
            "name",
            "namespaced_name",
            "description",
            "input_schema",
            "schema_fingerprint",
            "risk_level",
            "requires_approval",
            "is_enabled",
            "is_available",
            "discovered_at",
            "annotations",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class MCPToolUpdateSerializer(serializers.Serializer):
    is_enabled = serializers.BooleanField(required=False)
    requires_approval = serializers.BooleanField(required=False)
    risk_level = serializers.ChoiceField(choices=MCPServer.RiskLevel.choices, required=False)


class MCPPermissionSerializer(serializers.ModelSerializer):
    server_slug = serializers.CharField(source="server.slug", read_only=True)
    tool_name = serializers.CharField(source="tool.namespaced_name", read_only=True, default=None)
    user_email = serializers.EmailField(source="user.email", read_only=True, default=None)
    repository_name = serializers.CharField(source="repository.full_name", read_only=True, default=None)

    class Meta:
        model = MCPPermission
        fields = [
            "id",
            "server_id",
            "server_slug",
            "tool_id",
            "tool_name",
            "user_id",
            "user_email",
            "role",
            "repository_id",
            "repository_name",
            "access_level",
            "require_approval",
            "is_active",
            "granted_by_id",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class MCPPermissionCreateSerializer(serializers.Serializer):
    server_id = serializers.UUIDField()
    tool_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    user_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    role = serializers.ChoiceField(
        choices=[("", "Any"), ("member", "Member"), ("developer", "Developer"), ("admin", "Admin")],
        required=False,
        default="",
    )
    repository_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    access_level = serializers.ChoiceField(choices=MCPPermission.AccessLevel.choices)
    require_approval = serializers.BooleanField(required=False, allow_null=True, default=None)


class MCPApprovalRequestSerializer(serializers.ModelSerializer):
    server_slug = serializers.CharField(source="server.slug", read_only=True)
    user_email = serializers.EmailField(source="user.email", read_only=True)
    repository_name = serializers.CharField(source="repository.full_name", read_only=True, default=None)

    class Meta:
        model = MCPApprovalRequest
        fields = [
            "id",
            "user_id",
            "user_email",
            "repository_id",
            "repository_name",
            "agent_run_id",
            "server_id",
            "server_slug",
            "tool_id",
            "tool_name",
            "arguments_sanitized",
            "arguments_hash",
            "schema_fingerprint",
            "risk_level",
            "status",
            "reason",
            "expires_at",
            "decided_by_id",
            "decided_at",
            "decision_reason",
            "correlation_id",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class MCPApprovalDecisionSerializer(serializers.Serializer):
    approved = serializers.BooleanField()
    reason = serializers.CharField(max_length=1024, required=False, default="", allow_blank=True)


class MCPExecutionRecordSerializer(serializers.ModelSerializer):
    server_slug = serializers.CharField(source="server.slug", read_only=True)
    user_email = serializers.EmailField(source="user.email", read_only=True)

    class Meta:
        model = MCPExecutionRecord
        fields = [
            "id",
            "user_id",
            "user_email",
            "repository_id",
            "agent_run_id",
            "server_id",
            "server_slug",
            "tool_id",
            "tool_name",
            "approval_request_id",
            "execution_id",
            "status",
            "error_category",
            "error_message",
            "started_at",
            "completed_at",
            "duration_ms",
            "request_bytes",
            "response_bytes",
            "correlation_id",
            "created_at",
        ]
        read_only_fields = fields
