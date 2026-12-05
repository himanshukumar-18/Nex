"""NEX MCP Internal Service API Views (Step 16).

Authenticated exclusively with X-Internal-Service-Key (HasInternalServiceKey) and
blocked at the public Nginx gateway (/api/v1/internal/* -> 403). Used by FastAPI
agent-runtime to:
  1. Authorize MCP tool calls via Django's centralized RBAC/policy/approval engine.
  2. Retrieve runtime connection configurations & credentials ephemerally.
  3. Persist discovered tool catalogs & schema fingerprints.
  4. Record immutable MCPExecutionRecord audit rows.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.agent_runs.models import AgentRun
from apps.api.permissions import HasInternalServiceKey
from apps.audit_logs.models import SecurityAuditEvent
from apps.mcp.models import MCPApprovalRequest, MCPExecutionRecord, MCPServer, MCPTool
from apps.mcp.services.credentials import MCPCredentialError
from apps.mcp.services.policy import MCPPolicyService
from apps.mcp.services.registry import MCPRegistryService
from apps.repositories.models import Repository

logger = logging.getLogger(__name__)
User = get_user_model()


def _get_correlation_id(request: Request, payload: dict[str, Any] | None = None) -> str:
    if payload and payload.get("correlation_id"):
        return str(payload["correlation_id"])[:64]
    header_cid = request.headers.get("X-Correlation-ID", "").strip()
    if header_cid:
        return header_cid[:64]
    return getattr(request, "correlation_id", "") or "internal-mcp"


class InternalMCPAuthorizeView(APIView):
    """Evaluate MCP policy, isolation, and single-use human approvals for FastAPI."""

    authentication_classes = []
    permission_classes = [HasInternalServiceKey]

    def post(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        user_id = str(data.get("user_id", "")).strip()
        tool_name = str(data.get("tool_name", "")).strip()
        if not user_id or not tool_name:
            return Response(
                {"error": "user_id and tool_name are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(pk=user_id).first()
        if user is None:
            return Response(
                {
                    "allowed": False,
                    "requires_approval": False,
                    "approval_status": "denied",
                    "approval_id": None,
                    "reason": "Target user does not exist.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        arguments = data.get("arguments")
        if arguments is not None and not isinstance(arguments, dict):
            return Response(
                {"error": "arguments must be a JSON object."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cid = _get_correlation_id(request, data)
        decision = MCPPolicyService.authorize_execution(
            user=user,
            namespaced_tool_name=tool_name,
            arguments=arguments or {},
            repository_id=data.get("repository_id") or None,
            agent_run_id=data.get("agent_run_id") or None,
            approval_id=data.get("approval_id") or None,
            schema_fingerprint=str(data.get("schema_fingerprint", "") or ""),
            correlation_id=cid,
        )
        return Response(decision, status=status.HTTP_200_OK)


class InternalMCPServerRuntimeConfigView(APIView):
    """Provide ephemeral server runtime configuration (and credentials) to FastAPI."""

    authentication_classes = []
    permission_classes = [HasInternalServiceKey]

    def get(self, request: Request, server_id: uuid.UUID) -> Response:
        server = (
            MCPServer.objects.select_related("owner", "repository", "credential_ref")
            .filter(pk=server_id)
            .first()
        )
        if server is None:
            return Response({"error": "MCP server not found."}, status=status.HTTP_404_NOT_FOUND)

        user_id = request.query_params.get("user_id")
        repository_id = request.query_params.get("repository_id")
        include_credentials = (
            str(request.query_params.get("include_credentials", "true")).lower() != "false"
        )
        force_refresh = (
            str(request.query_params.get("force_refresh", "false")).lower() == "true"
        )

        user = User.objects.filter(pk=user_id, is_active=True).first() if user_id else None
        if user_id and user is None:
            return Response({"error": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        repository = (
            Repository.objects.filter(pk=repository_id, is_active=True).first()
            if repository_id
            else None
        )
        if repository_id and repository is None:
            return Response({"error": "Repository not found."}, status=status.HTTP_404_NOT_FOUND)

        if server.repository_id is not None and repository is not None and server.repository_id != repository.id:
            return Response(
                {"error": "MCP server is bound to a different repository."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if user is not None and repository is not None:
            if repository.owner_id != user.id and not getattr(user, "is_admin", False):
                return Response(
                    {"error": "User does not own target repository."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        if user is not None and server.owner_id != user.id and not getattr(user, "is_admin", False) and not server.is_builtin:
            return Response(
                {"error": "User does not have runtime access to this MCP server."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            payload = MCPRegistryService.build_runtime_config_payload(
                server,
                user=user,
                repository=repository or server.repository,
                include_credentials=include_credentials,
                force_refresh_credentials=force_refresh,
            )
        except MCPCredentialError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        return Response(payload, status=status.HTTP_200_OK)


class InternalMCPServerSyncToolsView(APIView):
    """Persist tools & schema fingerprints discovered by FastAPI into PostgreSQL."""

    authentication_classes = []
    permission_classes = [HasInternalServiceKey]

    def post(self, request: Request, server_id: uuid.UUID) -> Response:
        server = MCPServer.objects.select_related("owner").filter(pk=server_id).first()
        if server is None:
            return Response({"error": "MCP server not found."}, status=status.HTTP_404_NOT_FOUND)

        data = request.data if isinstance(request.data, dict) else {}
        capabilities = data.get("capabilities")
        tools_payload = data.get("tools") or []
        if capabilities is not None and not isinstance(capabilities, dict):
            return Response({"error": "capabilities must be a JSON object."}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(tools_payload, list):
            return Response({"error": "tools must be a list."}, status=status.HTTP_400_BAD_REQUEST)

        valid_statuses = {c[0] for c in MCPServer.Status.choices}
        srv_status = str(data.get("status") or MCPServer.Status.CONNECTED)
        if srv_status not in valid_statuses:
            return Response(
                {"error": f"Invalid server status '{srv_status}'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        summary = MCPRegistryService.sync_discovered_tools(
            server=server,
            capabilities=capabilities,
            tools_payload=tools_payload,
            metadata_fingerprint=str(data.get("metadata_fingerprint", "") or ""),
            status=srv_status,
            error_message=str(data.get("error_message", "") or ""),
        )

        audit_event = (
            SecurityAuditEvent.EventType.MCP_SERVER_CONNECTED
            if srv_status == MCPServer.Status.CONNECTED
            else SecurityAuditEvent.EventType.MCP_TOOL_UPDATED
        )
        SecurityAuditEvent.record(
            audit_event,
            user=server.owner,
            request=request,
            correlation_id=_get_correlation_id(request, data),
            metadata={
                "server_id": str(server.id),
                "slug": server.slug,
                "status": srv_status,
                "total_tools": summary["total_tools"],
                "fingerprint_changed": summary["fingerprint_changed"],
            },
        )
        return Response(summary, status=status.HTTP_200_OK)


class InternalMCPExecutionRecordView(APIView):
    """Persist immutable MCP execution audit records reported by FastAPI."""

    authentication_classes = []
    permission_classes = [HasInternalServiceKey]

    def post(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        user_id = str(data.get("user_id", "")).strip()
        server_id = str(data.get("server_id", "")).strip()
        tool_name = str(data.get("tool_name", "")).strip()
        execution_id = str(data.get("execution_id", "")).strip()
        exec_status = str(data.get("status", MCPExecutionRecord.Status.SUCCEEDED)).strip()

        if not user_id or not server_id or not tool_name or not execution_id:
            return Response(
                {"error": "user_id, server_id, tool_name, and execution_id are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        valid_statuses = {c[0] for c in MCPExecutionRecord.Status.choices}
        if exec_status not in valid_statuses:
            return Response(
                {"error": f"Invalid execution status '{exec_status}'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(pk=user_id).first()
        server = MCPServer.objects.filter(pk=server_id).first()
        if user is None or server is None:
            return Response(
                {"error": "Target user or MCP server not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        tool = None
        if data.get("tool_id"):
            tool = MCPTool.objects.filter(pk=data["tool_id"], server=server).first()
        if tool is None:
            tool = MCPTool.objects.filter(server=server, namespaced_name=tool_name).first()

        repository = None
        if data.get("repository_id"):
            repository = Repository.objects.filter(pk=data["repository_id"]).first()

        agent_run = None
        if data.get("agent_run_id"):
            agent_run = AgentRun.objects.filter(pk=data["agent_run_id"]).first()
            if agent_run is not None and agent_run.user_id != user.id and not getattr(user, "is_admin", False):
                return Response(
                    {"error": "AgentRun does not belong to specified user."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        approval_request = None
        if data.get("approval_request_id"):
            approval_request = MCPApprovalRequest.objects.filter(
                pk=data["approval_request_id"],
                user=user,
            ).first()

        started_at = self._parse_dt(data.get("started_at")) or timezone.now()
        completed_at = self._parse_dt(data.get("completed_at")) or timezone.now()
        cid = _get_correlation_id(request, data)

        record = MCPExecutionRecord.objects.create(
            user=user,
            repository=repository,
            agent_run=agent_run,
            server=server,
            tool=tool,
            tool_name=tool_name[:255],
            approval_request=approval_request,
            execution_id=execution_id[:64],
            status=exec_status,
            error_category=str(data.get("error_category", "") or "")[:64],
            error_message=str(data.get("error_message", "") or "")[:1024],
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=data.get("duration_ms"),
            request_bytes=max(0, int(data.get("request_bytes") or 0)),
            response_bytes=max(0, int(data.get("response_bytes") or 0)),
            correlation_id=cid,
        )

        event_map = {
            MCPExecutionRecord.Status.SUCCEEDED: SecurityAuditEvent.EventType.MCP_TOOL_EXECUTED,
            MCPExecutionRecord.Status.FAILED: SecurityAuditEvent.EventType.MCP_TOOL_EXECUTED,
            MCPExecutionRecord.Status.TIMEOUT: SecurityAuditEvent.EventType.MCP_TOOL_EXECUTED,
            MCPExecutionRecord.Status.BLOCKED: SecurityAuditEvent.EventType.MCP_TOOL_DENIED,
        }
        audit_type = event_map.get(exec_status)
        if audit_type:
            SecurityAuditEvent.record(
                audit_type,
                user=user,
                request=request,
                correlation_id=cid,
                metadata={
                    "execution_record_id": str(record.id),
                    "execution_id": record.execution_id,
                    "server_id": str(server.id),
                    "tool_name": record.tool_name,
                    "status": exec_status,
                    "duration_ms": record.duration_ms,
                    "error_category": record.error_category,
                },
            )

        return Response(
            {
                "execution_record_id": str(record.id),
                "execution_id": record.execution_id,
                "status": record.status,
            },
            status=status.HTTP_201_CREATED,
        )

    @staticmethod
    def _parse_dt(value: Any) -> datetime | None:
        if not value or not isinstance(value, str):
            return None
        parsed = parse_datetime(value)
        if parsed is None:
            return None
        if timezone.is_naive(parsed):
            return timezone.make_aware(parsed)
        return parsed
