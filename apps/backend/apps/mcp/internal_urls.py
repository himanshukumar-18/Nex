"""NEX MCP Internal URL Routing (Step 16).

Mounted at /api/v1/internal/mcp/ and restricted exclusively to service-to-service
calls carrying a valid X-Internal-Service-Key header.
"""

from django.urls import path

from apps.mcp.internal_views import (
    InternalMCPAuthorizeView,
    InternalMCPExecutionRecordView,
    InternalMCPServerRuntimeConfigView,
    InternalMCPServerSyncToolsView,
)

app_name = "internal_mcp"

urlpatterns = [
    path("authorize/", InternalMCPAuthorizeView.as_view(), name="authorize"),
    path(
        "servers/<uuid:server_id>/runtime-config/",
        InternalMCPServerRuntimeConfigView.as_view(),
        name="server-runtime-config",
    ),
    path(
        "servers/<uuid:server_id>/sync-tools/",
        InternalMCPServerSyncToolsView.as_view(),
        name="server-sync-tools",
    ),
    path("executions/", InternalMCPExecutionRecordView.as_view(), name="executions"),
]
