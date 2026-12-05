"""NEX MCP — Centralized Policy & Authorization Engine (Step 16).

Evaluates least-privilege authorization across:
  - Server & tool enablement/availability
  - User identity & RBAC role
  - Repository (project) ownership & scope
  - AgentRun ownership & cross-run isolation
  - MCPPermission rules (explicit DENY always wins)
  - Schema fingerprint integrity
  - Single-use bound MCPApprovalRequest verification
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.audit_logs.models import SecurityAuditEvent
from apps.mcp.models import (
    MCPApprovalRequest,
    MCPExecutionRecord,
    MCPPermission,
    MCPServer,
    MCPTool,
)
from apps.mcp.services.credentials import resolve_runtime_credential_payload

_ACCESS_RANK = {
    MCPPermission.AccessLevel.DENY: 0,
    MCPPermission.AccessLevel.READ: 1,
    MCPPermission.AccessLevel.WRITE: 2,
    MCPPermission.AccessLevel.ADMIN: 3,
}

_REQUIRED_RANK = {
    MCPServer.RiskLevel.READ: 1,
    MCPServer.RiskLevel.WRITE: 2,
    MCPServer.RiskLevel.SENSITIVE: 2,
}

_SENSITIVE_ARG_KEYS = ("token", "secret", "password", "api_key", "private_key", "authorization")


def compute_arguments_hash(arguments: dict[str, Any] | None) -> str:
    """Compute canonical SHA-256 digest of invocation arguments."""
    raw = json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sanitize_arguments_for_storage(arguments: Any) -> Any:
    """Scrub sensitive keys from tool arguments before storing approval previews."""
    if isinstance(arguments, dict):
        cleaned: dict[str, Any] = {}
        for k, v in arguments.items():
            kl = str(k).lower()
            if any(pat in kl for pat in _SENSITIVE_ARG_KEYS):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = sanitize_arguments_for_storage(v)
        return cleaned
    if isinstance(arguments, list):
        return [sanitize_arguments_for_storage(x) for x in arguments[:50]]
    if isinstance(arguments, str) and len(arguments) > 1024:
        return arguments[:1024] + "... [TRUNCATED]"
    return arguments


class MCPPolicyService:
    """Authoritative Django policy evaluator for MCP tool authorizations."""

    @classmethod
    def _resolve_permission_rule(
        cls,
        *,
        user: Any,
        server: MCPServer,
        tool: MCPTool,
        repository: Any = None,
    ) -> tuple[str, bool | None]:
        """Resolve effective (access_level, require_approval_override) using least privilege."""
        qs = MCPPermission.objects.filter(
            server=server,
            is_active=True,
        ).filter(
            Q(tool=tool) | Q(tool__isnull=True)
        ).filter(
            Q(user=user) | Q(user__isnull=True, role=getattr(user, "role", "")) | Q(user__isnull=True, role="")
        )

        if repository is not None:
            qs = qs.filter(Q(repository=repository) | Q(repository__isnull=True))
        else:
            qs = qs.filter(repository__isnull=True)

        rules = list(qs)
        if not rules:
            # Default policy when no explicit rule exists:
            # Server owner or admin gets write access; built-in servers grant
            # least-privilege READ to members and WRITE to developers/admins;
            # everyone else is denied by default.
            if server.owner_id == user.id or getattr(user, "is_admin", False):
                return MCPPermission.AccessLevel.WRITE, None
            if server.is_builtin:
                if getattr(user, "is_developer", False):
                    return MCPPermission.AccessLevel.WRITE, None
                return MCPPermission.AccessLevel.READ, None
            return MCPPermission.AccessLevel.DENY, True

        def _specificity(rule: MCPPermission) -> tuple[int, int, int, int]:
            return (
                1 if rule.tool_id == tool.id else 0,
                2 if rule.user_id == user.id else (1 if rule.role else 0),
                1 if rule.repository_id is not None else 0,
                # Explicit DENY wins at equal specificity
                1 if rule.access_level == MCPPermission.AccessLevel.DENY else 0,
            )

        best = max(rules, key=_specificity)
        return best.access_level, best.require_approval

    @classmethod
    def authorize_execution(
        cls,
        *,
        user: Any,
        namespaced_tool_name: str,
        arguments: dict[str, Any] | None = None,
        repository_id: str | None = None,
        agent_run_id: str | None = None,
        approval_id: str | None = None,
        schema_fingerprint: str = "",
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """Evaluate permissions, scope isolation, and human approval requirements."""
        args_dict = arguments or {}
        args_hash = compute_arguments_hash(args_dict)

        if not getattr(settings, "MCP_ENABLED", True):
            return cls._deny(
                user=user,
                tool_name=namespaced_tool_name,
                reason="MCP subsystem is disabled.",
                correlation_id=correlation_id,
            )

        if not user or not getattr(user, "is_active", False):
            return cls._deny(
                user=user,
                tool_name=namespaced_tool_name,
                reason="User account is inactive or unauthenticated.",
                correlation_id=correlation_id,
            )

        tool = MCPTool.objects.select_related("server", "server__owner", "server__repository").filter(
            namespaced_name=namespaced_tool_name
        ).first()
        if tool is None:
            return cls._deny(
                user=user,
                tool_name=namespaced_tool_name,
                reason=f"MCP tool '{namespaced_tool_name}' does not exist.",
                correlation_id=correlation_id,
            )

        server = tool.server
        if not server.is_enabled or not tool.is_enabled or not tool.is_available:
            return cls._deny(
                user=user,
                server=server,
                tool=tool,
                tool_name=namespaced_tool_name,
                reason=f"MCP tool '{namespaced_tool_name}' is disabled or unavailable.",
                correlation_id=correlation_id,
            )

        if schema_fingerprint and tool.schema_fingerprint and schema_fingerprint != tool.schema_fingerprint:
            return cls._deny(
                user=user,
                server=server,
                tool=tool,
                tool_name=namespaced_tool_name,
                reason="MCP tool schema fingerprint mismatch detected; refresh server before calling.",
                correlation_id=correlation_id,
            )

        # Repository (project) isolation & AgentRun isolation
        repository = None
        if repository_id:
            from apps.repositories.models import Repository

            repository = Repository.objects.filter(pk=repository_id, is_active=True).first()
            if repository is None:
                return cls._deny(
                    user=user,
                    server=server,
                    tool=tool,
                    tool_name=namespaced_tool_name,
                    reason="Target repository does not exist or is inactive.",
                    correlation_id=correlation_id,
                )
            if repository.owner_id != user.id and not getattr(user, "is_admin", False):
                return cls._deny(
                    user=user,
                    server=server,
                    tool=tool,
                    repository=repository,
                    tool_name=namespaced_tool_name,
                    reason="Cross-project access denied: user does not own repository.",
                    correlation_id=correlation_id,
                )

        agent_run = None
        if agent_run_id:
            from apps.agent_runs.models import AgentRun

            agent_run = AgentRun.objects.select_related("repository").filter(pk=agent_run_id).first()
            if agent_run is None or (agent_run.user_id != user.id and not getattr(user, "is_admin", False)):
                return cls._deny(
                    user=user,
                    server=server,
                    tool=tool,
                    repository=repository,
                    tool_name=namespaced_tool_name,
                    reason="Cross-run access denied: AgentRun does not belong to user.",
                    correlation_id=correlation_id,
                )
            if agent_run.repository_id is not None and repository is not None:
                if str(agent_run.repository_id) != str(repository.id):
                    return cls._deny(
                        user=user,
                        server=server,
                        tool=tool,
                        repository=repository,
                        agent_run=agent_run,
                        tool_name=namespaced_tool_name,
                        reason="AgentRun repository mismatch.",
                        correlation_id=correlation_id,
                    )
            if repository is None and agent_run.repository_id is not None:
                repository = agent_run.repository

        if server.repository_id is not None:
            if not repository or str(server.repository_id) != str(repository.id):
                return cls._deny(
                    user=user,
                    server=server,
                    tool=tool,
                    repository=repository,
                    agent_run=agent_run,
                    tool_name=namespaced_tool_name,
                    reason="MCP server is restricted to a different repository scope.",
                    correlation_id=correlation_id,
                )
        elif repository is None and server.transport == MCPServer.Transport.INTERNAL_ADAPTER:
            adapter_lower = (server.adapter_name or "").strip().lower()
            if adapter_lower in ("filesystem", "github") and (not server.is_builtin or agent_run is not None):
                return cls._deny(
                    user=user,
                    server=server,
                    tool=tool,
                    repository=repository,
                    agent_run=agent_run,
                    tool_name=namespaced_tool_name,
                    reason=f"Built-in '{adapter_lower}' MCP adapter requires an authorized repository context.",
                    correlation_id=correlation_id,
                )

        if (
            server.transport == MCPServer.Transport.INTERNAL_ADAPTER
            and (server.adapter_name or "").strip().lower() == "github"
            and tool.name == "get_repository_intelligence"
            and agent_run is None
        ):
            return cls._deny(
                user=user,
                server=server,
                tool=tool,
                repository=repository,
                agent_run=agent_run,
                tool_name=namespaced_tool_name,
                reason="GitHub repository intelligence MCP tool requires an authorized AgentRun context.",
                correlation_id=correlation_id,
            )

        # Evaluate permission rules
        access_level, rule_approval_override = cls._resolve_permission_rule(
            user=user,
            server=server,
            tool=tool,
            repository=repository,
        )
        effective_rank = _ACCESS_RANK.get(access_level, 0)
        required_rank = _REQUIRED_RANK.get(tool.risk_level, 2)

        if effective_rank < required_rank or access_level == MCPPermission.AccessLevel.DENY:
            return cls._deny(
                user=user,
                server=server,
                tool=tool,
                repository=repository,
                agent_run=agent_run,
                tool_name=namespaced_tool_name,
                reason=f"Insufficient MCP permission ('{access_level}') for '{tool.risk_level}' tool.",
                correlation_id=correlation_id,
            )

        # Determine whether human approval is required
        if tool.risk_level == MCPServer.RiskLevel.SENSITIVE:
            needs_approval = True
        elif tool.risk_level == MCPServer.RiskLevel.WRITE:
            needs_approval = True if rule_approval_override is None else bool(rule_approval_override)
        else:
            needs_approval = bool(tool.requires_approval) if rule_approval_override is None else bool(rule_approval_override)

        consumed_approval = None
        if needs_approval:
            if approval_id:
                consumed_approval, appr_err = cls._consume_approval(
                    approval_id=approval_id,
                    user=user,
                    server=server,
                    tool=tool,
                    agent_run=agent_run,
                    args_hash=args_hash,
                )
                if appr_err:
                    return cls._deny(
                        user=user,
                        server=server,
                        tool=tool,
                        repository=repository,
                        agent_run=agent_run,
                        tool_name=namespaced_tool_name,
                        reason=appr_err,
                        correlation_id=correlation_id,
                    )
            else:
                req = cls._create_or_reuse_pending_approval(
                    user=user,
                    repository=repository,
                    agent_run=agent_run,
                    server=server,
                    tool=tool,
                    arguments=args_dict,
                    args_hash=args_hash,
                    correlation_id=correlation_id,
                )
                return {
                    "allowed": False,
                    "requires_approval": True,
                    "approval_status": req.status,
                    "approval_id": str(req.id),
                    "reason": req.reason,
                    "effective_access_level": access_level,
                    "risk_level": tool.risk_level,
                    "server_id": str(server.id),
                    "tool_id": str(tool.id),
                }

        # Resolve runtime credentials strictly for internal execution
        from apps.mcp.services.credentials import MCPCredentialError

        try:
            credential_payload = resolve_runtime_credential_payload(
                server,
                user=user,
                repository=repository,
            )
        except MCPCredentialError as exc:
            return cls._deny(
                user=user,
                server=server,
                tool=tool,
                repository=repository,
                agent_run=agent_run,
                tool_name=namespaced_tool_name,
                reason=f"Credential resolution failed: {exc}",
                correlation_id=correlation_id,
            )

        return {
            "allowed": True,
            "requires_approval": needs_approval,
            "approval_status": "approved" if consumed_approval else "not_required",
            "approval_id": str(consumed_approval.id) if consumed_approval else None,
            "reason": "Authorized by MCP policy.",
            "effective_access_level": access_level,
            "risk_level": tool.risk_level,
            "server_id": str(server.id),
            "tool_id": str(tool.id),
            "authorized_context": {
                "user_id": str(user.id),
                "is_admin": bool(getattr(user, "is_admin", False)),
                "repository_id": str(repository.id) if repository else None,
                "repository_full_name": repository.full_name if repository else "",
                "run_id": str(agent_run.id) if agent_run else (str(agent_run_id) if agent_run_id else None),
            },
            "credential": credential_payload,
        }

    @classmethod
    def _consume_approval(
        cls,
        *,
        approval_id: str,
        user: Any,
        server: MCPServer,
        tool: MCPTool,
        agent_run: Any,
        args_hash: str,
    ) -> tuple[MCPApprovalRequest | None, str | None]:
        with transaction.atomic():
            req = MCPApprovalRequest.objects.select_for_update().filter(pk=approval_id).first()
            if req is None or req.user_id != user.id:
                return None, "MCP approval request not found for this user."
            if req.server_id != server.id or req.tool_name != tool.namespaced_name:
                return None, "MCP approval request does not match target server/tool."
            if agent_run is not None and req.agent_run_id is not None and req.agent_run_id != agent_run.id:
                return None, "MCP approval request belongs to a different AgentRun."
            if req.is_expired:
                if req.status in (MCPApprovalRequest.Status.PENDING, MCPApprovalRequest.Status.APPROVED):
                    req.status = MCPApprovalRequest.Status.EXPIRED
                    req.save(update_fields=["status", "updated_at"])
                return None, "MCP approval request has expired."
            if req.schema_fingerprint and tool.schema_fingerprint and req.schema_fingerprint != tool.schema_fingerprint:
                return None, "MCP tool schema changed since approval was granted."
            if req.arguments_hash != args_hash:
                return None, "MCP tool arguments do not match approved arguments hash."
            if req.status != MCPApprovalRequest.Status.APPROVED:
                return None, f"MCP approval request is in state '{req.status}', not 'approved'."

            req.status = MCPApprovalRequest.Status.CONSUMED
            req.save(update_fields=["status", "updated_at"])
            return req, None

    @classmethod
    def _create_or_reuse_pending_approval(
        cls,
        *,
        user: Any,
        repository: Any,
        agent_run: Any,
        server: MCPServer,
        tool: MCPTool,
        arguments: dict[str, Any],
        args_hash: str,
        correlation_id: str,
    ) -> MCPApprovalRequest:
        now = timezone.now()
        ttl = int(getattr(settings, "MCP_APPROVAL_TTL_SECONDS", 900) or 900)

        existing = MCPApprovalRequest.objects.filter(
            user=user,
            server=server,
            tool_name=tool.namespaced_name,
            agent_run=agent_run,
            arguments_hash=args_hash,
            status=MCPApprovalRequest.Status.PENDING,
            expires_at__gt=now,
        ).first()
        if existing is not None:
            return existing

        req = MCPApprovalRequest.objects.create(
            user=user,
            repository=repository,
            agent_run=agent_run,
            server=server,
            tool=tool,
            tool_name=tool.namespaced_name,
            arguments_sanitized=sanitize_arguments_for_storage(arguments),
            arguments_hash=args_hash,
            schema_fingerprint=tool.schema_fingerprint,
            risk_level=tool.risk_level,
            status=MCPApprovalRequest.Status.PENDING,
            reason=f"Explicit human authorization required for {tool.risk_level}-risk MCP tool '{tool.namespaced_name}'.",
            expires_at=now + timedelta(seconds=ttl),
            correlation_id=correlation_id or "system-event",
        )

        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.MCP_APPROVAL_REQUESTED,
            user=user,
            correlation_id=correlation_id or "system-event",
            metadata={
                "approval_id": str(req.id),
                "server_id": str(server.id),
                "tool_name": tool.namespaced_name,
                "risk_level": tool.risk_level,
                "run_id": str(agent_run.id) if agent_run else "",
            },
        )
        return req

    @classmethod
    def _deny(
        cls,
        *,
        user: Any,
        tool_name: str,
        reason: str,
        server: MCPServer | None = None,
        tool: MCPTool | None = None,
        repository: Any = None,
        agent_run: Any = None,
        correlation_id: str = "",
    ) -> dict[str, Any]:
        if server is not None and user is not None and getattr(user, "is_authenticated", False):
            MCPExecutionRecord.objects.create(
                user=user,
                repository=repository,
                agent_run=agent_run,
                server=server,
                tool=tool,
                tool_name=tool_name,
                execution_id=f"denied-{uuid.uuid4().hex[:16]}",
                status=MCPExecutionRecord.Status.BLOCKED,
                error_category="policy_denied",
                error_message=reason[:512],
                completed_at=timezone.now(),
                correlation_id=correlation_id or "system-event",
            )
            SecurityAuditEvent.record(
                SecurityAuditEvent.EventType.MCP_TOOL_DENIED,
                user=user,
                correlation_id=correlation_id or "system-event",
                metadata={
                    "server_id": str(server.id),
                    "tool_name": tool_name,
                    "reason": reason[:256],
                },
            )
        return {
            "allowed": False,
            "requires_approval": False,
            "approval_status": "denied",
            "approval_id": None,
            "reason": reason,
            "effective_access_level": MCPPermission.AccessLevel.DENY,
            "risk_level": tool.risk_level if tool else MCPServer.RiskLevel.READ,
            "server_id": str(server.id) if server else None,
            "tool_id": str(tool.id) if tool else None,
        }
