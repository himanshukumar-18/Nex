"""
NEX Agent Runs — Internal URL Routing.
"""

from django.urls import path
from apps.agent_runs.internal_views import (
    AgentRunInternalContextView,
    AgentRunInternalEventsView,
    AgentRunInternalLifecycleView,
)

app_name = "internal_agent_runs"

urlpatterns = [
    path(
        "<uuid:id>/lifecycle/",
        AgentRunInternalLifecycleView.as_view(),
        name="run-internal-lifecycle",
    ),
    path(
        "<uuid:id>/context/",
        AgentRunInternalContextView.as_view(),
        name="run-internal-context",
    ),
    path(
        "<uuid:id>/events/",
        AgentRunInternalEventsView.as_view(),
        name="run-internal-events",
    ),
]

