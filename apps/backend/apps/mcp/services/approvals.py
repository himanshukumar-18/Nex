"""NEX MCP — Approval Decision Service (Step 16).

Resolves pending MCPApprovalRequests atomically with strict ownership checks,
expiration handling, SecurityAuditEvent logging, and optional AgentRun resumption.
"""

from __future__ import annotations

import logging
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.agent_runs.models import AgentRun
from apps.agent_runs.services import AgentRunLifecycleError, AgentRunLifecycleService
from apps.audit_logs.models import SecurityAuditEvent
from apps.mcp.models import MCPApprovalRequest

logger = logging.getLogger(__name__)


class MCPApprovalError(Exception):
    """Raised when an MCP approval transition cannot be performed."""


class MCPApprovalService:
    """Authoritative service for resolving MCP human approval requests."""

    @classmethod
    def decide(
        cls,
        *,
        approval: MCPApprovalRequest,
        actor: Any,
        approved: bool,
        reason: str = "",
        correlation_id: str = "",
        request: Any = None,
    ) -> MCPApprovalRequest:
        """Approve or reject a pending MCPApprovalRequest atomically."""
        now = timezone.now()
        cid = correlation_id or getattr(request, "correlation_id", "") or "system-event"

        expired_error = False
        with transaction.atomic():
            locked = MCPApprovalRequest.objects.select_for_update().get(pk=approval.pk)
            if locked.user_id != actor.id and not getattr(actor, "is_admin", False):
                raise MCPApprovalError("You are not authorized to decide this MCP approval request.")

            if locked.status != MCPApprovalRequest.Status.PENDING:
                raise MCPApprovalError(
                    f"MCP approval request is already in status '{locked.status}'."
                )

            if locked.is_expired:
                locked.status = MCPApprovalRequest.Status.EXPIRED
                locked.decided_by = actor
                locked.decided_at = now
                locked.decision_reason = "Expired prior to decision."
                locked.save(
                    update_fields=[
                        "status",
                        "decided_by",
                        "decided_at",
                        "decision_reason",
                        "updated_at",
                    ]
                )
                expired_error = True
            else:
                locked.status = (
                    MCPApprovalRequest.Status.APPROVED
                    if approved
                    else MCPApprovalRequest.Status.REJECTED
                )
                locked.decided_by = actor
                locked.decided_at = now
                locked.decision_reason = (reason or "").strip()[:1024]
                locked.save(
                    update_fields=[
                        "status",
                        "decided_by",
                        "decided_at",
                        "decision_reason",
                        "updated_at",
                    ]
                )

        if expired_error:
            raise MCPApprovalError("MCP approval request has expired.")

        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.MCP_APPROVAL_DECIDED,
            user=actor,
            request=request,
            correlation_id=cid,
            metadata={
                "approval_id": str(locked.id),
                "tool_name": locked.tool_name,
                "approved": approved,
                "status": locked.status,
                "run_id": str(locked.agent_run_id) if locked.agent_run_id else "",
            },
        )

        # If linked to a paused AgentRun awaiting approval, propagate decision cleanly
        if locked.agent_run_id:
            try:
                run = AgentRun.objects.get(pk=locked.agent_run_id)
                if run.status == AgentRun.Status.WAITING_APPROVAL:
                    AgentRunLifecycleService.resolve_approval(
                        run=run,
                        actor=actor,
                        approved=approved,
                        reason=locked.decision_reason or (
                            f"MCP tool '{locked.tool_name}' {'approved' if approved else 'rejected'}"
                        ),
                        correlation_id=cid,
                        request=request,
                    )
            except (AgentRun.DoesNotExist, AgentRunLifecycleError) as exc:
                logger.warning(
                    "Notice: Linked AgentRun %s not resumed on MCP approval %s: %s",
                    locked.agent_run_id,
                    locked.id,
                    exc,
                )

        return locked
