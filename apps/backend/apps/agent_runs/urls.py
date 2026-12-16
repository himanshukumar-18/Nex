"""NEX Agent Runs — URL Routing.

Mounts REST endpoints for agent run management.
Namespaced under api_v1:agent_runs.

URL naming convention: agent-run-<action>
"""

from django.urls import path

from apps.agent_runs.views import (
    AgentRunApproveView,
    AgentRunCancelView,
    AgentRunContextUploadView,
    AgentRunDeliveryView,
    AgentRunDetailView,
    AgentRunDispatchView,
    AgentRunEventsListView,
    AgentRunEventsStreamView,
    AgentRunListCreateView,
    AgentRunMetricsView,
    AgentRunReviewView,
    AgentRunStreamTicketView,
    AgentRunTelemetryView,
)
from apps.sandbox.views import AgentRunSandboxListView

app_name = "agent_runs"

urlpatterns = [
    # List all runs / create a new run
    path("", AgentRunListCreateView.as_view(), name="agent-run-list"),
    # Summary metrics across all runs for the authenticated user
    path("metrics/", AgentRunMetricsView.as_view(), name="agent-run-metrics"),
    # Retrieve a single run detail (UUID enforced by router)
    path("<uuid:id>/", AgentRunDetailView.as_view(), name="agent-run-detail"),
    # Upload repository context snapshot for a queued run
    path("<uuid:id>/context/", AgentRunContextUploadView.as_view(), name="agent-run-context-upload"),
    # Cancel a run
    path("<uuid:id>/cancel/", AgentRunCancelView.as_view(), name="agent-run-cancel"),
    # Resolve human approval (approve or reject)
    path("<uuid:id>/approve/", AgentRunApproveView.as_view(), name="agent-run-approve"),
    # Step 18.7 Developer review & controlled Git delivery
    path("<uuid:id>/review/", AgentRunReviewView.as_view(), name="agent-run-review"),
    path("<uuid:id>/delivery/", AgentRunDeliveryView.as_view(), name="agent-run-delivery"),
    # Dispatch a queued run for execution
    path("<uuid:id>/dispatch/", AgentRunDispatchView.as_view(), name="agent-run-dispatch"),
    # Historical events list
    path("<uuid:id>/events/", AgentRunEventsListView.as_view(), name="agent-run-events-list"),
    # Aggregated execution telemetry
    path("<uuid:id>/telemetry/", AgentRunTelemetryView.as_view(), name="agent-run-telemetry"),
    # Isolated code sandbox executions associated with this run
    path("<uuid:id>/sandbox/", AgentRunSandboxListView.as_view(), name="agent-run-sandbox"),
    # Single-use browser SSE ticket
    path("<uuid:id>/events/ticket/", AgentRunStreamTicketView.as_view(), name="agent-run-stream-ticket"),
    # Real-time SSE event stream
    path("<uuid:id>/events/stream/", AgentRunEventsStreamView.as_view(), name="agent-run-events-stream"),
]

