"""NEX Backend — Public Sandbox REST API Views (Step 17)."""

from __future__ import annotations

import logging
import uuid

from django.db.models import QuerySet
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsDeveloperOrAdmin
from apps.agent_runs.models import AgentRun
from apps.api.runtime_client import AgentRuntimeError, runtime_client
from apps.api.throttling import AuthenticatedRateThrottle
from apps.audit_logs.models import SecurityAuditEvent
from apps.sandbox.models import SandboxExecution
from apps.sandbox.serializers import SandboxExecutionSerializer

logger = logging.getLogger(__name__)


def _scoped_queryset(user: object) -> QuerySet[SandboxExecution]:
    qs = SandboxExecution.objects.select_related("user", "repository", "agent_run")
    if getattr(user, "is_admin", False):
        return qs
    return qs.filter(user=user)


class SandboxExecutionListView(APIView):
    """GET /api/v1/sandbox/executions/ — list user's sandbox executions."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request) -> Response:
        qs = _scoped_queryset(request.user).order_by("-created_at")
        agent_run_id = request.query_params.get("agent_run_id")
        if agent_run_id:
            qs = qs.filter(agent_run_id=agent_run_id)
        repository_id = request.query_params.get("repository_id")
        if repository_id:
            qs = qs.filter(repository_id=repository_id)
        status_filter = request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter)

        serializer = SandboxExecutionSerializer(qs[:50], many=True)
        return Response({"executions": serializer.data}, status=status.HTTP_200_OK)


class SandboxExecutionDetailView(APIView):
    """GET /api/v1/sandbox/executions/<str:execution_id>/ — detail scoped by ownership."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request, execution_id: str) -> Response:
        obj = _scoped_queryset(request.user).filter(execution_id=execution_id).first()
        if obj is None:
            raise NotFound("Sandbox execution not found.")
        return Response(SandboxExecutionSerializer(obj).data, status=status.HTTP_200_OK)


class AgentRunSandboxListView(APIView):
    """GET /api/v1/agent-runs/<uuid:id>/sandbox/ — sandbox executions for an owned run."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request, id: uuid.UUID) -> Response:
        run_qs = AgentRun.objects.all()
        if not getattr(request.user, "is_admin", False):
            run_qs = run_qs.filter(user=request.user)
        run = run_qs.filter(pk=id).first()
        if run is None:
            raise NotFound("Agent run not found.")

        executions = (
            SandboxExecution.objects.select_related("repository", "agent_run")
            .filter(agent_run=run)
            .order_by("-created_at")[:50]
        )
        return Response(
            {"run_id": str(run.id), "executions": SandboxExecutionSerializer(executions, many=True).data},
            status=status.HTTP_200_OK,
        )


class SandboxExecutionCancelView(APIView):
    """POST /api/v1/sandbox/executions/<str:execution_id>/cancel/ — cancel active sandbox."""

    permission_classes = [permissions.IsAuthenticated, IsDeveloperOrAdmin]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, execution_id: str) -> Response:
        obj = _scoped_queryset(request.user).filter(execution_id=execution_id).first()
        if obj is None:
            raise NotFound("Sandbox execution not found.")
        if obj.user_id != request.user.id and not getattr(request.user, "is_admin", False):
            raise PermissionDenied("Cannot cancel another user's sandbox execution.")

        if not obj.is_active:
            return Response(SandboxExecutionSerializer(obj).data, status=status.HTTP_200_OK)

        cid = getattr(request, "correlation_id", "") or obj.correlation_id or "sandbox-cancel"
        try:
            runtime_client.cancel_sandbox_execution(
                execution_id=obj.execution_id,
                correlation_id=cid,
            )
        except AgentRuntimeError as exc:
            return Response(
                {"error": {"code": exc.code, "message": exc.message}},
                status=exc.status_code,
            )

        obj.status = SandboxExecution.Status.CANCELLING
        obj.save(update_fields=["status", "updated_at"])

        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.SANDBOX_EXECUTION_CANCELLED,
            user=request.user,
            request=request,
            correlation_id=cid,
            metadata={"execution_id": obj.execution_id},
        )
        return Response(SandboxExecutionSerializer(obj).data, status=status.HTTP_202_ACCEPTED)
