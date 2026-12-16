"""NEX Backend — Internal Sandbox Authorization & Audit Views (Step 17).

Protected exclusively by HasInternalServiceKey (`X-Internal-Service-Key`) and
blocked at public Nginx ingress (`/api/v1/internal/*`).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.agent_runs.models import AgentRun
from apps.api.permissions import HasInternalServiceKey
from apps.audit_logs.models import SecurityAuditEvent
from apps.repositories.models import Repository
from apps.sandbox.models import (
    SandboxExecution,
    sanitize_test_report,
    scrub_sandbox_text,
)

logger = logging.getLogger(__name__)
User = get_user_model()


def _parse_iso_dt(value: Any):
    if not value:
        return None
    if isinstance(value, str):
        parsed = parse_datetime(value)
        if parsed is not None and timezone.is_naive(parsed):
            return timezone.make_aware(parsed)
        return parsed
    return None


class InternalSandboxAuthorizeView(APIView):
    """Fail-closed authorization gate before agent-runtime calls sandbox-controller."""

    authentication_classes = []
    permission_classes = [HasInternalServiceKey]

    def post(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        user_id = str(data.get("user_id", "")).strip()
        repo_id = str(data.get("repository_id", "")).strip()
        agent_run_id = str(data.get("agent_run_id", "") or "").strip()
        workspace_source = str(data.get("workspace_source", "canonical") or "canonical").strip().lower()
        coding_run_id = str(data.get("coding_run_id", "") or "").strip()
        workspace_mode = str(data.get("workspace_mode", "read_only") or "read_only").strip().lower()
        cid = str(data.get("correlation_id", "") or request.headers.get("X-Correlation-ID", "") or "internal-sandbox")[:64]

        if workspace_source not in {"canonical", "coding_workspace"}:
            return Response(
                {"allowed": False, "reason": "Unsupported sandbox workspace_source."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if workspace_source == "coding_workspace" and workspace_mode != "read_only":
            return Response(
                {"allowed": False, "reason": "Coding workspace sandbox verification must use read_only workspace_mode."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not getattr(settings, "SANDBOX_ENABLED", True):
            return Response(
                {"allowed": False, "reason": "Code sandbox execution is disabled by configuration."},
                status=status.HTTP_200_OK,
            )

        if not user_id or not repo_id:
            return Response(
                {"allowed": False, "reason": "user_id and repository_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(pk=user_id, is_active=True).first()
        if user is None:
            return Response(
                {"allowed": False, "reason": "Target user does not exist or is inactive."},
                status=status.HTTP_200_OK,
            )

        try:
            repo_uuid = uuid.UUID(repo_id)
        except ValueError:
            return Response(
                {"allowed": False, "reason": "repository_id must be a valid UUID."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        repo = Repository.objects.select_related("installation").filter(pk=repo_uuid).first()
        if repo is None or repo.owner_id != user.id:
            SecurityAuditEvent.record(
                SecurityAuditEvent.EventType.SANDBOX_EXECUTION_DENIED,
                user=user,
                request=request,
                correlation_id=cid,
                metadata={"repository_id": repo_id, "reason": "cross_user_or_missing_repo"},
            )
            return Response(
                {"allowed": False, "reason": "Repository does not exist or is not owned by the user."},
                status=status.HTTP_200_OK,
            )

        if workspace_source == "coding_workspace" and not agent_run_id:
            SecurityAuditEvent.record(
                SecurityAuditEvent.EventType.SANDBOX_EXECUTION_DENIED,
                user=user,
                request=request,
                correlation_id=cid,
                metadata={"repository_id": repo_id, "reason": "coding_workspace_missing_run_id"},
            )
            return Response(
                {"allowed": False, "reason": "agent_run_id is required for coding workspace sandbox execution."},
                status=status.HTTP_200_OK,
            )

        if agent_run_id:
            try:
                run_uuid = uuid.UUID(agent_run_id)
            except ValueError:
                return Response(
                    {"allowed": False, "reason": "agent_run_id must be a valid UUID."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            run = AgentRun.objects.filter(pk=run_uuid).first()
            if run is None or run.user_id != user.id:
                SecurityAuditEvent.record(
                    SecurityAuditEvent.EventType.SANDBOX_EXECUTION_DENIED,
                    user=user,
                    request=request,
                    correlation_id=cid,
                    metadata={"agent_run_id": agent_run_id, "reason": "cross_user_or_missing_run"},
                )
                return Response(
                    {"allowed": False, "reason": "AgentRun does not exist or is not owned by the user."},
                    status=status.HTTP_200_OK,
                )
            if workspace_source == "coding_workspace":
                if coding_run_id != str(run.id):
                    SecurityAuditEvent.record(
                        SecurityAuditEvent.EventType.SANDBOX_EXECUTION_DENIED,
                        user=user,
                        request=request,
                        correlation_id=cid,
                        metadata={
                            "agent_run_id": agent_run_id,
                            "coding_run_id": coding_run_id,
                            "reason": "coding_run_id_mismatch",
                        },
                    )
                    return Response(
                        {"allowed": False, "reason": "coding_run_id must match authorized AgentRun ID."},
                        status=status.HTTP_200_OK,
                    )
                if run.repository_id != repo.id or run.command != "coding":
                    SecurityAuditEvent.record(
                        SecurityAuditEvent.EventType.SANDBOX_EXECUTION_DENIED,
                        user=user,
                        request=request,
                        correlation_id=cid,
                        metadata={
                            "agent_run_id": agent_run_id,
                            "repository_id": repo_id,
                            "command": run.command,
                            "reason": "coding_workspace_run_scope_mismatch",
                        },
                    )
                    return Response(
                        {
                            "allowed": False,
                            "reason": "Coding workspace sandbox verification requires a repository-bound coding AgentRun.",
                        },
                        status=status.HTTP_200_OK,
                    )
            elif run.repository_id is not None and run.repository_id != repo.id:
                SecurityAuditEvent.record(
                    SecurityAuditEvent.EventType.SANDBOX_EXECUTION_DENIED,
                    user=user,
                    request=request,
                    correlation_id=cid,
                    metadata={"agent_run_id": agent_run_id, "repository_id": repo_id, "reason": "repo_run_mismatch"},
                )
                return Response(
                    {"allowed": False, "reason": "Target repository does not match AgentRun repository scope."},
                    status=status.HTTP_200_OK,
                )

        max_concurrent = int(getattr(settings, "SANDBOX_MAX_CONCURRENT_PER_USER", 4))
        active_count = SandboxExecution.objects.filter(
            user=user,
            status__in=SandboxExecution.ACTIVE_STATUSES,
        ).count()
        if active_count >= max_concurrent:
            SecurityAuditEvent.record(
                SecurityAuditEvent.EventType.SANDBOX_EXECUTION_DENIED,
                user=user,
                request=request,
                correlation_id=cid,
                metadata={"active_count": active_count, "max_concurrent": max_concurrent},
            )
            return Response(
                {"allowed": False, "reason": f"User concurrent sandbox execution cap ({max_concurrent}) reached."},
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "allowed": True,
                "user_id": str(user.id),
                "repository_id": str(repo.id),
                "reason": "Authorized.",
            },
            status=status.HTTP_200_OK,
        )


_TERMINAL_SANDBOX_STATUSES: frozenset[str] = frozenset(
    {
        SandboxExecution.Status.SUCCEEDED,
        SandboxExecution.Status.FAILED,
        SandboxExecution.Status.TIMED_OUT,
        SandboxExecution.Status.CANCELLED,
    }
)

_VALID_SANDBOX_TRANSITIONS: dict[str, frozenset[str]] = {
    SandboxExecution.Status.QUEUED: frozenset(
        {
            SandboxExecution.Status.QUEUED,
            SandboxExecution.Status.CREATING,
            SandboxExecution.Status.RUNNING,
            SandboxExecution.Status.CANCELLING,
            SandboxExecution.Status.SUCCEEDED,
            SandboxExecution.Status.FAILED,
            SandboxExecution.Status.TIMED_OUT,
            SandboxExecution.Status.CANCELLED,
        }
    ),
    SandboxExecution.Status.CREATING: frozenset(
        {
            SandboxExecution.Status.CREATING,
            SandboxExecution.Status.RUNNING,
            SandboxExecution.Status.CANCELLING,
            SandboxExecution.Status.SUCCEEDED,
            SandboxExecution.Status.FAILED,
            SandboxExecution.Status.TIMED_OUT,
            SandboxExecution.Status.CANCELLED,
        }
    ),
    SandboxExecution.Status.RUNNING: frozenset(
        {
            SandboxExecution.Status.RUNNING,
            SandboxExecution.Status.CANCELLING,
            SandboxExecution.Status.SUCCEEDED,
            SandboxExecution.Status.FAILED,
            SandboxExecution.Status.TIMED_OUT,
            SandboxExecution.Status.CANCELLED,
        }
    ),
    SandboxExecution.Status.CANCELLING: frozenset(
        {
            SandboxExecution.Status.CANCELLING,
            SandboxExecution.Status.SUCCEEDED,
            SandboxExecution.Status.FAILED,
            SandboxExecution.Status.TIMED_OUT,
            SandboxExecution.Status.CANCELLED,
        }
    ),
}


class InternalSandboxExecutionRecordView(APIView):
    """Create or update persistent SandboxExecution records from FastAPI runtime."""

    authentication_classes = []
    permission_classes = [HasInternalServiceKey]

    def post(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        exec_id = str(data.get("execution_id", "")).strip()
        user_id = str(data.get("user_id", "")).strip()
        if not exec_id or not user_id:
            return Response(
                {"error": "execution_id and user_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(pk=user_id).first()
        if user is None:
            return Response({"error": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        repo = None
        repo_id = data.get("repository_id")
        if repo_id:
            repo = Repository.objects.filter(pk=repo_id, owner=user).first()

        run = None
        run_id = data.get("agent_run_id") or data.get("run_id")
        if run_id:
            run = AgentRun.objects.filter(pk=run_id, user=user).first()

        sec_profile = data.get("security_profile")
        if not isinstance(sec_profile, dict):
            sec_profile = {}

        argv = data.get("argv")
        if not isinstance(argv, list):
            argv = []

        incoming_status = str(data.get("status", SandboxExecution.Status.QUEUED))[:32]
        valid_status_values = {c[0] for c in SandboxExecution.Status.choices}
        if incoming_status not in valid_status_values:
            return Response(
                {"error": f"Invalid sandbox execution status '{incoming_status}'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        incoming_cleanup = str(
            data.get("cleanup_status", SandboxExecution.CleanupStatus.PENDING)
        )[:32]
        valid_cleanup_values = {c[0] for c in SandboxExecution.CleanupStatus.choices}
        if incoming_cleanup not in valid_cleanup_values:
            incoming_cleanup = SandboxExecution.CleanupStatus.PENDING

        defaults = {
            "user": user,
            "repository": repo,
            "agent_run": run,
            "runtime_profile": str(data.get("runtime_profile", "python"))[:32],
            "command_profile": str(data.get("command_profile", "pytest"))[:64],
            "argv": [str(a)[:128] for a in argv[:32]],
            "image_ref": str(data.get("image_ref", ""))[:255],
            "workspace_mode": str(data.get("workspace_mode", SandboxExecution.WorkspaceMode.READ_ONLY))[:32],
            "network_mode": str(sec_profile.get("network_mode") or data.get("network_mode") or "none")[:64],
            "status": incoming_status,
            "cleanup_status": incoming_cleanup,
            "container_id_hash": str(data.get("container_id_hash", ""))[:64],
            "exit_code": data.get("exit_code"),
            "timed_out": bool(data.get("timed_out", False)),
            "oom_killed": bool(data.get("oom_killed", False)),
            "stdout_excerpt": scrub_sandbox_text(str(data.get("stdout_excerpt", "") or "")),
            "stderr_excerpt": scrub_sandbox_text(str(data.get("stderr_excerpt", "") or "")),
            "stdout_bytes": int(data.get("stdout_bytes") or 0),
            "stderr_bytes": int(data.get("stderr_bytes") or 0),
            "truncated_stdout": bool(data.get("truncated_stdout", False)),
            "truncated_stderr": bool(data.get("truncated_stderr", False)),
            "staged_files": int(data.get("staged_files") or 0),
            "staged_bytes": int(data.get("staged_bytes") or 0),
            "skipped_files": int(data.get("skipped_files") or 0),
            "duration_ms": data.get("duration_ms"),
            "test_report": sanitize_test_report(data.get("test_report")),
            "security_profile": sec_profile,
            "error_code": str(data.get("error_code", "") or "")[:64],
            "error_message": scrub_sandbox_text(str(data.get("error_message", "") or ""), max_chars=4096),
            "correlation_id": str(data.get("correlation_id", "") or "")[:64],
            "started_at": _parse_iso_dt(data.get("started_at")),
            "completed_at": _parse_iso_dt(data.get("completed_at")),
            "cleaned_at": _parse_iso_dt(data.get("cleaned_at")),
        }

        with transaction.atomic():
            existing = SandboxExecution.objects.select_for_update().filter(execution_id=exec_id).first()
            if existing is None:
                prev_status = None
                prev_cleanup = None
                obj = SandboxExecution.objects.create(execution_id=exec_id, **defaults)
            else:
                # Guard: an existing record cannot switch owner across users.
                if existing.user_id != user.id:
                    return Response({"error": "Ownership mismatch."}, status=status.HTTP_403_FORBIDDEN)
                prev_status = existing.status
                prev_cleanup = existing.cleanup_status

                if prev_status in _TERMINAL_SANDBOX_STATUSES:
                    # Terminal execution status & output are immutable; only final cleanup status may advance.
                    if (
                        prev_cleanup != SandboxExecution.CleanupStatus.CLEANED
                        and incoming_cleanup != SandboxExecution.CleanupStatus.PENDING
                    ):
                        existing.cleanup_status = incoming_cleanup
                        existing.cleaned_at = defaults["cleaned_at"] or existing.cleaned_at
                        existing.save(update_fields=["cleanup_status", "cleaned_at", "updated_at"])
                    obj = existing
                else:
                    allowed_next = _VALID_SANDBOX_TRANSITIONS.get(prev_status, frozenset())
                    if incoming_status not in allowed_next:
                        return Response(
                            {
                                "error": "invalid_transition",
                                "message": f"Cannot transition sandbox execution from '{prev_status}' to '{incoming_status}'.",
                            },
                            status=status.HTTP_409_CONFLICT,
                        )
                    for key, val in defaults.items():
                        if key == "user":
                            continue
                        if key == "cleanup_status" and prev_cleanup == SandboxExecution.CleanupStatus.CLEANED and val == SandboxExecution.CleanupStatus.PENDING:
                            continue
                        setattr(existing, key, val)
                    existing.save()
                    obj = existing

        event_map = {
            SandboxExecution.Status.RUNNING: SecurityAuditEvent.EventType.SANDBOX_EXECUTION_STARTED,
            SandboxExecution.Status.SUCCEEDED: SecurityAuditEvent.EventType.SANDBOX_EXECUTION_COMPLETED,
            SandboxExecution.Status.FAILED: SecurityAuditEvent.EventType.SANDBOX_EXECUTION_FAILED,
            SandboxExecution.Status.TIMED_OUT: SecurityAuditEvent.EventType.SANDBOX_EXECUTION_TIMED_OUT,
            SandboxExecution.Status.CANCELLED: SecurityAuditEvent.EventType.SANDBOX_EXECUTION_CANCELLED,
        }
        status_changed = prev_status != obj.status
        cleanup_failed_now = (
            obj.cleanup_status == SandboxExecution.CleanupStatus.CLEANUP_FAILED
            and prev_cleanup != SandboxExecution.CleanupStatus.CLEANUP_FAILED
        )

        audit_type = event_map.get(obj.status) if status_changed else None
        if audit_type:
            SecurityAuditEvent.record(
                audit_type,
                user=user,
                request=request,
                correlation_id=obj.correlation_id or "internal-sandbox",
                metadata={
                    "execution_id": obj.execution_id,
                    "command_profile": obj.command_profile,
                    "exit_code": obj.exit_code,
                    "cleanup_status": obj.cleanup_status,
                },
            )
        if cleanup_failed_now:
            SecurityAuditEvent.record(
                SecurityAuditEvent.EventType.SANDBOX_CLEANUP_FAILED,
                user=user,
                request=request,
                correlation_id=obj.correlation_id or "internal-sandbox",
                metadata={"execution_id": obj.execution_id},
            )

        return Response(
            {
                "id": str(obj.id),
                "execution_id": obj.execution_id,
                "status": obj.status,
                "cleanup_status": obj.cleanup_status,
            },
            status=status.HTTP_200_OK if existing else status.HTTP_201_CREATED,
        )


class InternalSandboxExecutionDetailView(APIView):
    """Read authoritative persisted SandboxExecution state for controller restart recovery."""

    authentication_classes = []
    permission_classes = [HasInternalServiceKey]

    def get(self, request: Request, execution_id: str) -> Response:
        obj = SandboxExecution.objects.filter(execution_id=execution_id.strip()).first()
        if obj is None:
            return Response(
                {"error": "not_found", "message": "Sandbox execution record not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            {
                "id": str(obj.id),
                "execution_id": obj.execution_id,
                "status": obj.status,
                "cleanup_status": obj.cleanup_status,
                "is_active": obj.is_active,
                "completed_at": obj.completed_at.isoformat() if obj.completed_at else None,
                "cleaned_at": obj.cleaned_at.isoformat() if obj.cleaned_at else None,
            },
            status=status.HTTP_200_OK,
        )
