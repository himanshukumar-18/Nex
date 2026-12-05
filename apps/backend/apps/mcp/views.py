"""NEX MCP Public API Views (Step 16).

Implements user/RBAC-authenticated REST endpoints under `/api/v1/mcp/` for
managing MCP servers, tool discovery, fine-grained permissions, human approvals,
and execution audit history.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.db.models import Count, Q, QuerySet
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsDeveloperOrAdmin
from apps.api.runtime_client import AgentRuntimeError, runtime_client
from apps.api.throttling import AuthenticatedRateThrottle
from apps.audit_logs.models import SecurityAuditEvent
from apps.mcp.models import (
    MCPApprovalRequest,
    MCPExecutionRecord,
    MCPPermission,
    MCPServer,
    MCPTool,
)
from apps.mcp.serializers import (
    MCPApprovalDecisionSerializer,
    MCPApprovalRequestSerializer,
    MCPExecutionRecordSerializer,
    MCPPermissionCreateSerializer,
    MCPPermissionSerializer,
    MCPServerCreateSerializer,
    MCPServerSerializer,
    MCPServerUpdateSerializer,
    MCPToolSerializer,
    MCPToolUpdateSerializer,
)
from apps.mcp.services.approvals import MCPApprovalError, MCPApprovalService
from apps.mcp.services.credentials import (
    MCPCredentialError,
    configure_server_credential,
)
from apps.mcp.services.registry import (
    MCPRegistryService,
    MCPRegistryValidationError,
    validate_server_transport_config,
)
from apps.repositories.models import Repository

logger = logging.getLogger(__name__)
User = get_user_model()


def _visible_servers_qs(user: Any) -> QuerySet[MCPServer]:
    qs = MCPServer.objects.select_related("owner", "repository", "credential_ref").annotate(
        annotated_tool_count=Count("tools", filter=Q(tools__is_available=True))
    )
    if getattr(user, "is_admin", False):
        return qs
    return qs.filter(Q(owner=user) | Q(is_builtin=True))


def _get_visible_server_or_404(server_id: uuid.UUID, user: Any) -> MCPServer:
    srv = _visible_servers_qs(user).filter(pk=server_id).first()
    if srv is None:
        raise NotFound("MCP server not found.")
    return srv


def _get_writable_server_or_404(server_id: uuid.UUID, user: Any) -> MCPServer:
    srv = _get_visible_server_or_404(server_id, user)
    if srv.owner_id != user.id and not getattr(user, "is_admin", False):
        raise PermissionDenied("You do not have permission to modify this MCP server.")
    return srv


class MCPServerListCreateView(APIView):
    """GET/POST /api/v1/mcp/servers/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request) -> Response:
        qs = _visible_servers_qs(request.user).order_by("-created_at")
        repo_id = request.query_params.get("repository_id")
        if repo_id:
            qs = qs.filter(repository_id=repo_id)
        transport = request.query_params.get("transport")
        if transport:
            qs = qs.filter(transport=transport)
        serializer = MCPServerSerializer(qs[:100], many=True)
        return Response({"servers": serializer.data}, status=status.HTTP_200_OK)

    def post(self, request: Request) -> Response:
        if not IsDeveloperOrAdmin().has_permission(request, self):
            raise PermissionDenied("Developer or Administrator role required to register MCP servers.")

        ser = MCPServerCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        repository = None
        if data.get("repository_id"):
            repository = Repository.objects.filter(pk=data["repository_id"], is_active=True).first()
            if repository is None:
                raise ValidationError({"repository_id": "Target repository not found or inactive."})
            if repository.owner_id != request.user.id and not getattr(request.user, "is_admin", False):
                raise PermissionDenied("You do not own the target repository.")

        try:
            server = MCPRegistryService.register_server(
                owner=request.user,
                name=data["name"],
                slug=data["slug"],
                transport=data["transport"],
                repository=repository,
                description=data.get("description", ""),
                endpoint_url=data.get("endpoint_url", ""),
                command=data.get("command", ""),
                args=data.get("args", []),
                working_dir=data.get("working_dir", ""),
                adapter_name=data.get("adapter_name", ""),
                default_risk_level=data.get("default_risk_level", MCPServer.RiskLevel.READ),
                allowed_domains=data.get("allowed_domains", []),
                connect_timeout_seconds=data.get("connect_timeout_seconds", 10.0),
                tool_timeout_seconds=data.get("tool_timeout_seconds", 30.0),
                credential_payload=data.get("credential"),
                request=request,
            )
        except (MCPRegistryValidationError, MCPCredentialError) as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response(
                {"error": "An MCP server with this slug already exists."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(MCPServerSerializer(server).data, status=status.HTTP_201_CREATED)


class MCPServerDetailView(APIView):
    """GET/PATCH/DELETE /api/v1/mcp/servers/<server_id>/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request, server_id: uuid.UUID) -> Response:
        srv = _get_visible_server_or_404(server_id, request.user)
        return Response(MCPServerSerializer(srv).data, status=status.HTTP_200_OK)

    def patch(self, request: Request, server_id: uuid.UUID) -> Response:
        srv = _get_writable_server_or_404(server_id, request.user)
        ser = MCPServerUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        new_endpoint = data.get("endpoint_url", srv.endpoint_url)
        new_command = data.get("command", srv.command)
        new_args = data.get("args", srv.args)
        new_workdir = data.get("working_dir", srv.working_dir)

        try:
            validate_server_transport_config(
                transport=srv.transport,
                endpoint_url=new_endpoint,
                command=new_command,
                args=new_args,
                working_dir=new_workdir,
                adapter_name=srv.adapter_name,
                user=request.user,
            )
            for field_name in (
                "name",
                "description",
                "endpoint_url",
                "command",
                "args",
                "working_dir",
                "is_enabled",
                "default_risk_level",
                "allowed_domains",
                "connect_timeout_seconds",
                "tool_timeout_seconds",
            ):
                if field_name in data:
                    setattr(srv, field_name, data[field_name])

            if "is_enabled" in data and not data["is_enabled"]:
                srv.status = MCPServer.Status.DISABLED
            srv.save()

            if "credential" in data:
                cred = data["credential"]
                configure_server_credential(
                    server=srv,
                    auth_type=cred.get("auth_type", "none"),
                    header_name=cred.get("header_name", "Authorization"),
                    env_var_name=cred.get("env_var_name", ""),
                    secret_path=cred.get("secret_path", ""),
                    raw_secret=cred.get("raw_secret", ""),
                    env_var_mappings=cred.get("env_var_mappings"),
                    actor=request.user,
                )
        except (MCPRegistryValidationError, MCPCredentialError) as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if not srv.is_enabled:
            try:
                runtime_client.mcp_disconnect_server(
                    str(srv.id),
                    correlation_id=getattr(request, "correlation_id", ""),
                )
            except Exception:
                pass

        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.MCP_SERVER_UPDATED,
            user=request.user,
            request=request,
            metadata={"server_id": str(srv.id), "slug": srv.slug, "is_enabled": srv.is_enabled},
        )
        srv = _get_visible_server_or_404(server_id, request.user)
        return Response(MCPServerSerializer(srv).data, status=status.HTTP_200_OK)

    def delete(self, request: Request, server_id: uuid.UUID) -> Response:
        srv = _get_writable_server_or_404(server_id, request.user)
        sid = str(srv.id)
        slug = srv.slug
        try:
            runtime_client.mcp_disconnect_server(
                sid,
                correlation_id=getattr(request, "correlation_id", ""),
            )
        except Exception:
            pass
        srv.delete()
        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.MCP_SERVER_DELETED,
            user=request.user,
            request=request,
            metadata={"server_id": sid, "slug": slug},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


def _sync_connect_or_refresh(request: Request, srv: MCPServer, *, refresh: bool = False) -> Response:
    cid = getattr(request, "correlation_id", "") or ""
    try:
        runtime_payload = MCPRegistryService.build_runtime_config_payload(
            srv,
            user=request.user,
            repository=srv.repository,
            include_credentials=True,
        )
        discovery = runtime_client.mcp_connect_server(runtime_payload, correlation_id=cid)
    except MCPCredentialError as exc:
        MCPRegistryService.sync_discovered_tools(
            server=srv,
            tools_payload=[],
            status=MCPServer.Status.ERROR,
            error_message=str(exc),
        )
        return Response({"error": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    except AgentRuntimeError as exc:
        MCPRegistryService.sync_discovered_tools(
            server=srv,
            tools_payload=[],
            status=MCPServer.Status.ERROR,
            error_message=str(exc),
        )
        return Response({"error": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

    summary = MCPRegistryService.sync_discovered_tools(
        server=srv,
        capabilities=discovery.get("capabilities"),
        tools_payload=discovery.get("tools") or [],
        metadata_fingerprint=str(discovery.get("metadata_fingerprint") or ""),
        status=MCPServer.Status.CONNECTED,
    )
    SecurityAuditEvent.record(
        SecurityAuditEvent.EventType.MCP_SERVER_CONNECTED,
        user=request.user,
        request=request,
        correlation_id=cid,
        metadata={
            "server_id": str(srv.id),
            "slug": srv.slug,
            "refresh": refresh,
            "total_tools": summary["total_tools"],
            "fingerprint_changed": summary["fingerprint_changed"],
        },
    )
    srv = _get_visible_server_or_404(srv.id, request.user)
    return Response(
        {
            "server": MCPServerSerializer(srv).data,
            "sync": summary,
        },
        status=status.HTTP_200_OK,
    )


class MCPServerConnectView(APIView):
    """POST /api/v1/mcp/servers/<server_id>/connect/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, server_id: uuid.UUID) -> Response:
        srv = _get_writable_server_or_404(server_id, request.user)
        return _sync_connect_or_refresh(request, srv, refresh=False)


class MCPServerRefreshView(APIView):
    """POST /api/v1/mcp/servers/<server_id>/refresh/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, server_id: uuid.UUID) -> Response:
        srv = _get_writable_server_or_404(server_id, request.user)
        return _sync_connect_or_refresh(request, srv, refresh=True)


class MCPServerDisconnectView(APIView):
    """POST /api/v1/mcp/servers/<server_id>/disconnect/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, server_id: uuid.UUID) -> Response:
        srv = _get_writable_server_or_404(server_id, request.user)
        cid = getattr(request, "correlation_id", "") or ""
        try:
            runtime_client.mcp_disconnect_server(str(srv.id), correlation_id=cid)
        except AgentRuntimeError:
            pass
        srv.status = MCPServer.Status.DISCONNECTED
        srv.save(update_fields=["status", "updated_at"])
        srv.tools.filter(is_available=True).update(is_available=False)
        return Response(MCPServerSerializer(srv).data, status=status.HTTP_200_OK)


class MCPServerTestView(APIView):
    """POST /api/v1/mcp/servers/<server_id>/test/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, server_id: uuid.UUID) -> Response:
        srv = _get_writable_server_or_404(server_id, request.user)
        cid = getattr(request, "correlation_id", "") or ""
        try:
            runtime_payload = MCPRegistryService.build_runtime_config_payload(
                srv,
                user=request.user,
                repository=srv.repository,
                include_credentials=True,
            )
            result = runtime_client.mcp_test_server(runtime_payload, correlation_id=cid)
            return Response(result, status=status.HTTP_200_OK)
        except MCPCredentialError as exc:
            return Response({"ok": False, "error": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        except AgentRuntimeError as exc:
            return Response({"ok": False, "error": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)


class MCPServerHealthView(APIView):
    """GET /api/v1/mcp/servers/<server_id>/health/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request, server_id: uuid.UUID) -> Response:
        srv = _get_visible_server_or_404(server_id, request.user)
        cid = getattr(request, "correlation_id", "") or ""
        try:
            health = runtime_client.mcp_server_health(str(srv.id), correlation_id=cid)
            return Response(health, status=status.HTTP_200_OK)
        except AgentRuntimeError as exc:
            return Response({"server_id": str(srv.id), "healthy": False, "error": str(exc)}, status=status.HTTP_200_OK)


class MCPToolListView(APIView):
    """GET /api/v1/mcp/tools/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request) -> Response:
        qs = MCPTool.objects.select_related("server")
        if not getattr(request.user, "is_admin", False):
            qs = qs.filter(Q(server__owner=request.user) | Q(server__is_builtin=True))

        server_id = request.query_params.get("server_id")
        if server_id:
            qs = qs.filter(server_id=server_id)
        risk_level = request.query_params.get("risk_level")
        if risk_level:
            qs = qs.filter(risk_level=risk_level)
        if request.query_params.get("only_available") == "true":
            qs = qs.filter(is_enabled=True, is_available=True, server__is_enabled=True)
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(namespaced_name__icontains=search) | Q(description__icontains=search))

        return Response(
            {"tools": MCPToolSerializer(qs.order_by("namespaced_name")[:200], many=True).data},
            status=status.HTTP_200_OK,
        )


class MCPToolDetailView(APIView):
    """GET/PATCH /api/v1/mcp/tools/<tool_id>/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def _get_tool(self, tool_id: uuid.UUID, user: Any, *, write: bool = False) -> MCPTool:
        qs = MCPTool.objects.select_related("server")
        if not getattr(user, "is_admin", False):
            qs = qs.filter(Q(server__owner=user) | Q(server__is_builtin=True))
        tool = qs.filter(pk=tool_id).first()
        if tool is None:
            raise NotFound("MCP tool not found.")
        if write and tool.server.owner_id != user.id and not getattr(user, "is_admin", False):
            raise PermissionDenied("You do not have permission to modify this MCP tool.")
        return tool

    def get(self, request: Request, tool_id: uuid.UUID) -> Response:
        tool = self._get_tool(tool_id, request.user)
        return Response(MCPToolSerializer(tool).data, status=status.HTTP_200_OK)

    def patch(self, request: Request, tool_id: uuid.UUID) -> Response:
        tool = self._get_tool(tool_id, request.user, write=True)
        ser = MCPToolUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        for field_name in ("is_enabled", "requires_approval", "risk_level"):
            if field_name in data:
                setattr(tool, field_name, data[field_name])

        if tool.risk_level == MCPServer.RiskLevel.SENSITIVE:
            tool.requires_approval = True
        tool.save()

        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.MCP_TOOL_UPDATED,
            user=request.user,
            request=request,
            metadata={
                "tool_id": str(tool.id),
                "namespaced_name": tool.namespaced_name,
                "is_enabled": tool.is_enabled,
                "requires_approval": tool.requires_approval,
                "risk_level": tool.risk_level,
            },
        )
        return Response(MCPToolSerializer(tool).data, status=status.HTTP_200_OK)


class MCPPermissionListCreateView(APIView):
    """GET/POST /api/v1/mcp/permissions/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request) -> Response:
        qs = MCPPermission.objects.select_related("server", "tool", "user", "repository")
        if not getattr(request.user, "is_admin", False):
            qs = qs.filter(Q(server__owner=request.user) | Q(user=request.user))
        server_id = request.query_params.get("server_id")
        if server_id:
            qs = qs.filter(server_id=server_id)
        return Response(
            {"permissions": MCPPermissionSerializer(qs.order_by("-created_at")[:200], many=True).data},
            status=status.HTTP_200_OK,
        )

    def post(self, request: Request) -> Response:
        ser = MCPPermissionCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        server = _get_writable_server_or_404(data["server_id"], request.user)

        tool = None
        if data.get("tool_id"):
            tool = MCPTool.objects.filter(pk=data["tool_id"], server=server).first()
            if tool is None:
                raise ValidationError({"tool_id": "Tool does not belong to target server."})

        target_user = None
        if data.get("user_id"):
            target_user = User.objects.filter(pk=data["user_id"], is_active=True).first()
            if target_user is None:
                raise ValidationError({"user_id": "Target user not found."})

        repository = None
        if data.get("repository_id"):
            repository = Repository.objects.filter(pk=data["repository_id"], is_active=True).first()
            if repository is None:
                raise ValidationError({"repository_id": "Target repository not found."})
            if repository.owner_id != request.user.id and not getattr(request.user, "is_admin", False):
                raise PermissionDenied("You do not own the target repository.")

        perm = MCPPermission.objects.create(
            server=server,
            tool=tool,
            user=target_user,
            role=data.get("role", ""),
            repository=repository,
            access_level=data["access_level"],
            require_approval=data.get("require_approval"),
            granted_by=request.user,
        )
        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.MCP_PERMISSION_UPDATED,
            user=request.user,
            request=request,
            metadata={
                "permission_id": str(perm.id),
                "server_id": str(server.id),
                "access_level": perm.access_level,
            },
        )
        return Response(MCPPermissionSerializer(perm).data, status=status.HTTP_201_CREATED)


class MCPPermissionDetailView(APIView):
    """DELETE /api/v1/mcp/permissions/<permission_id>/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def delete(self, request: Request, permission_id: uuid.UUID) -> Response:
        perm = MCPPermission.objects.select_related("server").filter(pk=permission_id).first()
        if perm is None:
            raise NotFound("MCP permission rule not found.")
        if perm.server.owner_id != request.user.id and not getattr(request.user, "is_admin", False):
            raise PermissionDenied("You do not have permission to delete this rule.")
        pid = str(perm.id)
        perm.delete()
        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.MCP_PERMISSION_UPDATED,
            user=request.user,
            request=request,
            metadata={"permission_id": pid, "deleted": True},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class MCPApprovalListView(APIView):
    """GET /api/v1/mcp/approvals/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request) -> Response:
        qs = MCPApprovalRequest.objects.select_related("server", "user", "repository")
        if not getattr(request.user, "is_admin", False):
            qs = qs.filter(user=request.user)
        status_filter = request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter)
        run_id = request.query_params.get("agent_run_id")
        if run_id:
            qs = qs.filter(agent_run_id=run_id)
        return Response(
            {"approvals": MCPApprovalRequestSerializer(qs.order_by("-created_at")[:100], many=True).data},
            status=status.HTTP_200_OK,
        )


class MCPApprovalDecisionView(APIView):
    """POST /api/v1/mcp/approvals/<approval_id>/decide/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, approval_id: uuid.UUID) -> Response:
        approval = MCPApprovalRequest.objects.select_related("server", "user").filter(pk=approval_id).first()
        if approval is None:
            raise NotFound("MCP approval request not found.")
        if approval.user_id != request.user.id and not getattr(request.user, "is_admin", False):
            raise NotFound("MCP approval request not found.")

        ser = MCPApprovalDecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            updated = MCPApprovalService.decide(
                approval=approval,
                actor=request.user,
                approved=ser.validated_data["approved"],
                reason=ser.validated_data.get("reason", ""),
                request=request,
            )
        except MCPApprovalError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)

        return Response(MCPApprovalRequestSerializer(updated).data, status=status.HTTP_200_OK)


class MCPExecutionListView(APIView):
    """GET /api/v1/mcp/executions/."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request) -> Response:
        qs = MCPExecutionRecord.objects.select_related("server", "user")
        if not getattr(request.user, "is_admin", False):
            qs = qs.filter(user=request.user)
        server_id = request.query_params.get("server_id")
        if server_id:
            qs = qs.filter(server_id=server_id)
        run_id = request.query_params.get("agent_run_id")
        if run_id:
            qs = qs.filter(agent_run_id=run_id)
        status_filter = request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter)
        return Response(
            {"executions": MCPExecutionRecordSerializer(qs.order_by("-created_at")[:150], many=True).data},
            status=status.HTTP_200_OK,
        )
