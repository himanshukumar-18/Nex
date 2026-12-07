"""NEX Backend — Internal Sandbox URL Routing (Step 17)."""

from django.urls import path

from apps.sandbox.internal_views import (
    InternalSandboxAuthorizeView,
    InternalSandboxExecutionDetailView,
    InternalSandboxExecutionRecordView,
)

app_name = "internal_sandbox"

urlpatterns = [
    path("authorize/", InternalSandboxAuthorizeView.as_view(), name="authorize"),
    path("executions/", InternalSandboxExecutionRecordView.as_view(), name="executions"),
    path(
        "executions/<str:execution_id>/",
        InternalSandboxExecutionDetailView.as_view(),
        name="execution-detail",
    ),
]
