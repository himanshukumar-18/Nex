"""NEX MCP Public API URL Routing (Step 16).

Mounted at `/api/v1/mcp/`.
"""

from django.urls import path

from apps.mcp.views import (
    MCPApprovalDecisionView,
    MCPApprovalListView,
    MCPExecutionListView,
    MCPPermissionDetailView,
    MCPPermissionListCreateView,
    MCPServerConnectView,
    MCPServerDetailView,
    MCPServerDisconnectView,
    MCPServerHealthView,
    MCPServerListCreateView,
    MCPServerRefreshView,
    MCPServerTestView,
    MCPToolDetailView,
    MCPToolListView,
)

app_name = "mcp"

urlpatterns = [
    path("servers/", MCPServerListCreateView.as_view(), name="server-list-create"),
    path("servers/<uuid:server_id>/", MCPServerDetailView.as_view(), name="server-detail"),
    path("servers/<uuid:server_id>/connect/", MCPServerConnectView.as_view(), name="server-connect"),
    path("servers/<uuid:server_id>/disconnect/", MCPServerDisconnectView.as_view(), name="server-disconnect"),
    path("servers/<uuid:server_id>/refresh/", MCPServerRefreshView.as_view(), name="server-refresh"),
    path("servers/<uuid:server_id>/test/", MCPServerTestView.as_view(), name="server-test"),
    path("servers/<uuid:server_id>/health/", MCPServerHealthView.as_view(), name="server-health"),
    path("tools/", MCPToolListView.as_view(), name="tool-list"),
    path("tools/<uuid:tool_id>/", MCPToolDetailView.as_view(), name="tool-detail"),
    path("permissions/", MCPPermissionListCreateView.as_view(), name="permission-list-create"),
    path("permissions/<uuid:permission_id>/", MCPPermissionDetailView.as_view(), name="permission-detail"),
    path("approvals/", MCPApprovalListView.as_view(), name="approval-list"),
    path("approvals/<uuid:approval_id>/decide/", MCPApprovalDecisionView.as_view(), name="approval-decide"),
    path("executions/", MCPExecutionListView.as_view(), name="execution-list"),
]
