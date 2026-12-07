"""NEX Backend — Public Sandbox URL Routing (Step 17)."""

from django.urls import path

from apps.sandbox.views import (
    SandboxExecutionCancelView,
    SandboxExecutionDetailView,
    SandboxExecutionListView,
)

app_name = "sandbox"

urlpatterns = [
    path("executions/", SandboxExecutionListView.as_view(), name="execution-list"),
    path("executions/<str:execution_id>/", SandboxExecutionDetailView.as_view(), name="execution-detail"),
    path("executions/<str:execution_id>/cancel/", SandboxExecutionCancelView.as_view(), name="execution-cancel"),
]
