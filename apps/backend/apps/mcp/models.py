"""NEX MCP Tool System — Persistent Models (Step 16).

Stores MCP server configurations, non-plaintext credential references,
discovered tool metadata, RBAC/project-scoped permissions, human approval
requests, and immutable tool execution audit records.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone as django_timezone

from apps.core.models import BaseModel


class MCPServer(BaseModel):
    """Registered external or built-in MCP server configuration."""

    class Transport(models.TextChoices):
        STREAMABLE_HTTP = "streamable_http", "Streamable HTTP"
        STDIO = "stdio", "STDIO Subprocess"
        INTERNAL_ADAPTER = "internal_adapter", "Internal NEX Adapter"

    class Status(models.TextChoices):
        DISCONNECTED = "disconnected", "Disconnected"
        CONNECTING = "connecting", "Connecting"
        CONNECTED = "connected", "Connected"
        DEGRADED = "degraded", "Degraded"
        ERROR = "error", "Error"
        DISABLED = "disabled", "Disabled"

    class RiskLevel(models.TextChoices):
        READ = "read", "Read-Only"
        WRITE = "write", "Write"
        SENSITIVE = "sensitive", "Sensitive / Destructive"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="mcp_servers",
        help_text="Authenticated NEX user who registered this MCP server.",
    )
    repository = models.ForeignKey(
        "repositories.Repository",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mcp_servers",
        help_text="Optional Repository (project scope) restricting this server.",
    )
    name = models.CharField(
        max_length=128,
        help_text="Human-readable server display name.",
    )
    slug = models.SlugField(
        max_length=64,
        unique=True,
        db_index=True,
        help_text="Stable lowercase identifier used to namespace discovered tools.",
    )
    description = models.TextField(
        blank=True,
        default="",
        help_text="Administrator description of this MCP server's purpose.",
    )
    transport = models.CharField(
        max_length=32,
        choices=Transport.choices,
        default=Transport.STREAMABLE_HTTP,
        db_index=True,
        help_text="Official MCP transport mode.",
    )
    endpoint_url = models.CharField(
        max_length=2048,
        blank=True,
        default="",
        help_text="Remote Streamable HTTP endpoint URL.",
    )
    command = models.CharField(
        max_length=256,
        blank=True,
        default="",
        help_text="Allowlisted executable for STDIO transport (no shell strings).",
    )
    args = models.JSONField(
        default=list,
        blank=True,
        help_text="Static argument list passed to STDIO command.",
    )
    working_dir = models.CharField(
        max_length=1024,
        blank=True,
        default="",
        help_text="Explicit working directory for STDIO server if applicable.",
    )
    adapter_name = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Built-in NEX adapter identifier for internal_adapter servers.",
    )
    is_enabled = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Whether this server is active for connection and tool invocation.",
    )
    is_builtin = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True for NEX-managed built-in capability adapters.",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.DISCONNECTED,
        db_index=True,
        help_text="Most recently observed connection status.",
    )
    default_risk_level = models.CharField(
        max_length=16,
        choices=RiskLevel.choices,
        default=RiskLevel.READ,
        help_text="Default risk classification applied to newly discovered tools.",
    )
    allowed_domains = models.JSONField(
        default=list,
        blank=True,
        help_text="Optional domain allowlist enforced by browser/HTTP adapters.",
    )
    capabilities = models.JSONField(
        default=dict,
        blank=True,
        help_text="Negotiated MCP server capabilities summary.",
    )
    metadata_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="SHA-256 fingerprint of discovered server tool catalog.",
    )
    connect_timeout_seconds = models.FloatField(
        default=10.0,
        help_text="Handshake timeout in seconds.",
    )
    tool_timeout_seconds = models.FloatField(
        default=30.0,
        help_text="Per-tool execution timeout in seconds.",
    )
    last_connected_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of last successful MCP session initialization.",
    )
    last_error = models.TextField(
        blank=True,
        default="",
        help_text="Sanitized diagnostic message from the latest connection error.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "MCP Server"
        verbose_name_plural = "MCP Servers"
        indexes = [
            models.Index(fields=["owner", "is_enabled"], name="mcp_srv_owner_en_idx"),
            models.Index(fields=["transport", "status"], name="mcp_srv_trans_stat_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.slug}) [{self.transport}]"


class MCPServerCredentialReference(BaseModel):
    """Non-plaintext credential reference bound to an MCP server."""

    class AuthType(models.TextChoices):
        NONE = "none", "None"
        BEARER_ENV = "bearer_env", "Bearer Token (Env Var)"
        HEADER_ENV = "header_env", "Custom Header (Env Var)"
        SECRET_FILE = "secret_file", "Mounted Secret File"
        GITHUB_APP = "github_app", "Reused NEX GitHub App Token"
        ENCRYPTED_TOKEN = "encrypted_token", "Encrypted Token (Fernet)"

    server = models.OneToOneField(
        MCPServer,
        on_delete=models.CASCADE,
        related_name="credential_ref",
        help_text="MCP server owning this credential reference.",
    )
    auth_type = models.CharField(
        max_length=32,
        choices=AuthType.choices,
        default=AuthType.NONE,
        help_text="Mechanism used to resolve credentials at connection time.",
    )
    header_name = models.CharField(
        max_length=128,
        blank=True,
        default="Authorization",
        help_text="HTTP header name for bearer/custom header authentication.",
    )
    env_var_name = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="Environment variable name holding external credential.",
    )
    secret_path = models.CharField(
        max_length=512,
        blank=True,
        default="",
        help_text="Path within MCP_SECRETS_DIR containing external secret.",
    )
    encrypted_secret = models.TextField(
        blank=True,
        default="",
        help_text="Fernet-encrypted ciphertext when encrypted_token auth is selected.",
    )
    env_var_mappings = models.JSONField(
        default=dict,
        blank=True,
        help_text="Mapping of STDIO child env var names to host env var references.",
    )
    secret_fingerprint = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Non-reversible masked fingerprint for rotation tracking.",
    )
    rotated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of most recent credential update or rotation.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "MCP Credential Reference"
        verbose_name_plural = "MCP Credential References"

    def __str__(self) -> str:
        return f"CredentialRef({self.server.slug}: {self.auth_type})"


class MCPTool(BaseModel):
    """Discovered MCP tool definition persisted for governance and UI inspection."""

    server = models.ForeignKey(
        MCPServer,
        on_delete=models.CASCADE,
        related_name="tools",
        help_text="Parent MCP server advertising this tool.",
    )
    name = models.CharField(
        max_length=128,
        db_index=True,
        help_text="Original tool name reported by MCP server.",
    )
    namespaced_name = models.CharField(
        max_length=255,
        unique=True,
        db_index=True,
        help_text="Canonical namespaced identifier (mcp.<server_slug>.<tool_name>).",
    )
    description = models.TextField(
        blank=True,
        default="",
        help_text="Sanitized untrusted description reported by MCP server.",
    )
    input_schema = models.JSONField(
        default=dict,
        blank=True,
        help_text="Validated JSON Schema governing tool arguments.",
    )
    schema_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Canonical SHA-256 fingerprint for tampering detection.",
    )
    risk_level = models.CharField(
        max_length=16,
        choices=MCPServer.RiskLevel.choices,
        default=MCPServer.RiskLevel.READ,
        db_index=True,
        help_text="Policy risk tier governing approval and RBAC rules.",
    )
    requires_approval = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Whether invocations require explicit human approval.",
    )
    is_enabled = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Administrator/owner toggle enabling or disabling this tool.",
    )
    is_available = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Whether this tool was present on the latest server refresh.",
    )
    discovered_at = models.DateTimeField(
        default=django_timezone.now,
        help_text="Timestamp when this tool definition was last discovered.",
    )
    annotations = models.JSONField(
        default=dict,
        blank=True,
        help_text="Raw untrusted MCP tool annotations metadata.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "MCP Tool"
        verbose_name_plural = "MCP Tools"
        constraints = [
            models.UniqueConstraint(
                fields=["server", "name"],
                name="unique_mcp_server_tool",
            ),
        ]
        indexes = [
            models.Index(fields=["server", "is_enabled"], name="mcp_tool_srv_en_idx"),
            models.Index(fields=["risk_level", "is_enabled"], name="mcp_tool_risk_en_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.namespaced_name} ({self.risk_level})"


class MCPPermission(BaseModel):
    """Fine-grained permission rule across server, tool, user/role, and repository."""

    class AccessLevel(models.TextChoices):
        DENY = "deny", "Deny"
        READ = "read", "Read"
        WRITE = "write", "Write"
        ADMIN = "admin", "Admin"

    server = models.ForeignKey(
        MCPServer,
        on_delete=models.CASCADE,
        related_name="permissions",
        help_text="Target MCP server.",
    )
    tool = models.ForeignKey(
        MCPTool,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="permissions",
        help_text="Optional specific tool; null applies rule across the whole server.",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="mcp_permissions",
        help_text="Optional specific user; null applies via role or global rule.",
    )
    role = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_index=True,
        help_text="Optional user role scope (member, developer, admin).",
    )
    repository = models.ForeignKey(
        "repositories.Repository",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="mcp_permissions",
        help_text="Optional Repository (project) restriction.",
    )
    access_level = models.CharField(
        max_length=16,
        choices=AccessLevel.choices,
        default=AccessLevel.READ,
        db_index=True,
        help_text="Maximum permitted risk tier (or explicit deny).",
    )
    require_approval = models.BooleanField(
        null=True,
        blank=True,
        help_text="Explicit approval override (null inherits tool risk default; sensitive always requires approval).",
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Whether this permission rule is active.",
    )
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="granted_mcp_permissions",
        help_text="Administrator or owner who created this permission rule.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "MCP Permission"
        verbose_name_plural = "MCP Permissions"
        indexes = [
            models.Index(fields=["server", "user", "is_active"], name="mcp_perm_srv_usr_idx"),
            models.Index(fields=["server", "role", "is_active"], name="mcp_perm_srv_role_idx"),
            models.Index(fields=["repository", "is_active"], name="mcp_perm_repo_act_idx"),
        ]

    def __str__(self) -> str:
        target = self.tool.namespaced_name if self.tool_id else self.server.slug
        subject = self.user.email if self.user_id else (self.role or "all")
        return f"{subject} -> {target} [{self.access_level}]"


class MCPApprovalRequest(BaseModel):
    """Explicit human authorization request for sensitive or write MCP tool calls."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        EXPIRED = "expired", "Expired"
        CONSUMED = "consumed", "Consumed"
        CANCELLED = "cancelled", "Cancelled"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="mcp_approval_requests",
        help_text="User whose workflow requested this MCP tool execution.",
    )
    repository = models.ForeignKey(
        "repositories.Repository",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mcp_approval_requests",
        help_text="Associated Repository (project scope), if applicable.",
    )
    agent_run = models.ForeignKey(
        "agent_runs.AgentRun",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="mcp_approval_requests",
        help_text="AgentRun paused awaiting this MCP approval decision.",
    )
    server = models.ForeignKey(
        MCPServer,
        on_delete=models.CASCADE,
        related_name="approval_requests",
        help_text="Target MCP server.",
    )
    tool = models.ForeignKey(
        MCPTool,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approval_requests",
        help_text="Target MCP tool record.",
    )
    tool_name = models.CharField(
        max_length=255,
        db_index=True,
        help_text="Canonical namespaced tool identifier at time of request.",
    )
    arguments_sanitized = models.JSONField(
        default=dict,
        blank=True,
        help_text="Secret-scrubbed tool arguments presented to human reviewer.",
    )
    arguments_hash = models.CharField(
        max_length=64,
        db_index=True,
        help_text="SHA-256 digest binding approval strictly to exact arguments.",
    )
    schema_fingerprint = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="SHA-256 digest binding approval to tool schema snapshot.",
    )
    risk_level = models.CharField(
        max_length=16,
        choices=MCPServer.RiskLevel.choices,
        default=MCPServer.RiskLevel.SENSITIVE,
        help_text="Risk tier of the requested tool call.",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
        help_text="Current lifecycle state of this approval request.",
    )
    reason = models.TextField(
        blank=True,
        default="",
        help_text="Policy explanation describing why approval is required.",
    )
    expires_at = models.DateTimeField(
        db_index=True,
        help_text="Expiration timestamp after which pending/approved request becomes invalid.",
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decided_mcp_approvals",
        help_text="Authorized user who approved or rejected this request.",
    )
    decided_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when approval decision was recorded.",
    )
    decision_reason = models.TextField(
        blank=True,
        default="",
        help_text="Reviewer comment explaining approval or rejection.",
    )
    correlation_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Correlation ID tracing this approval across services.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "MCP Approval Request"
        verbose_name_plural = "MCP Approval Requests"
        indexes = [
            models.Index(fields=["user", "status"], name="mcp_appr_user_stat_idx"),
            models.Index(fields=["agent_run", "status"], name="mcp_appr_run_stat_idx"),
            models.Index(fields=["status", "expires_at"], name="mcp_appr_stat_exp_idx"),
        ]

    def __str__(self) -> str:
        return f"Approval({self.tool_name} [{self.status}] run={self.agent_run_id})"

    @property
    def is_expired(self) -> bool:
        return django_timezone.now() >= self.expires_at


class MCPExecutionRecord(BaseModel):
    """Immutable audit & observability log of an MCP tool policy/execution outcome."""

    class Status(models.TextChoices):
        ALLOWED = "allowed", "Allowed"
        BLOCKED = "blocked", "Blocked"
        AWAITING_APPROVAL = "awaiting_approval", "Awaiting Approval"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        TIMEOUT = "timeout", "Timeout"
        CANCELLED = "cancelled", "Cancelled"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="mcp_executions",
        help_text="Authenticated user whose run triggered the MCP call.",
    )
    repository = models.ForeignKey(
        "repositories.Repository",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mcp_executions",
        help_text="Target Repository (project scope), if any.",
    )
    agent_run = models.ForeignKey(
        "agent_runs.AgentRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mcp_executions",
        help_text="AgentRun executing this MCP call.",
    )
    server = models.ForeignKey(
        MCPServer,
        on_delete=models.CASCADE,
        related_name="executions",
        help_text="Target MCP server.",
    )
    tool = models.ForeignKey(
        MCPTool,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="executions",
        help_text="Target MCP tool.",
    )
    tool_name = models.CharField(
        max_length=255,
        db_index=True,
        help_text="Namespaced MCP tool name.",
    )
    approval_request = models.ForeignKey(
        MCPApprovalRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="executions",
        help_text="Consumed approval request authorizing this execution, if any.",
    )
    execution_id = models.CharField(
        max_length=64,
        db_index=True,
        help_text="Unique execution correlation UUID/hex from FastAPI runtime.",
    )
    status = models.CharField(
        max_length=32,
        choices=Status.choices,
        default=Status.ALLOWED,
        db_index=True,
        help_text="Final policy or execution status.",
    )
    error_category = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Normalized failure category if unsuccessful.",
    )
    error_message = models.TextField(
        blank=True,
        default="",
        help_text="Sanitized error message without secrets or stack traces.",
    )
    started_at = models.DateTimeField(
        default=django_timezone.now,
        help_text="Timestamp when execution began.",
    )
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when execution finished.",
    )
    duration_ms = models.FloatField(
        null=True,
        blank=True,
        help_text="Execution duration in milliseconds.",
    )
    request_bytes = models.PositiveIntegerField(
        default=0,
        help_text="Serialized size of tool request arguments.",
    )
    response_bytes = models.PositiveIntegerField(
        default=0,
        help_text="Serialized size of tool output.",
    )
    correlation_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Distributed request correlation ID.",
    )

    class Meta(BaseModel.Meta):
        verbose_name = "MCP Execution Record"
        verbose_name_plural = "MCP Execution Records"
        indexes = [
            models.Index(fields=["user", "created_at"], name="mcp_exec_user_time_idx"),
            models.Index(fields=["agent_run", "created_at"], name="mcp_exec_run_time_idx"),
            models.Index(fields=["server", "status"], name="mcp_exec_srv_stat_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.tool_name} [{self.status}] ({self.execution_id})"
