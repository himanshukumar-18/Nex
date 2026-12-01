"""
NEX Agent Runs — Internal Lifecycle Reporting Views.

Receives authenticated lifecycle callbacks from the FastAPI Agent Runtime
to update run status, timestamps, execution results, and errors.
Protected by HasInternalServiceKey.
"""

from __future__ import annotations

import logging
from typing import Any

from rest_framework import status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.agent_runs.models import AgentRun
from apps.agent_runs.serializers import AgentRunDetailSerializer
from apps.agent_runs.services import AgentRunLifecycleError, AgentRunLifecycleService
from apps.agent_runs.services.events import EventPublishingService
from apps.api.permissions import HasInternalServiceKey

logger = logging.getLogger("apps.agent_runs.internal")


class AgentRunInternalLifecycleView(APIView):
    """
    POST /api/v1/internal/agent-runs/{id}/lifecycle/

    Internal endpoint invoked by FastAPI Agent Execution Coordinator
    to report state transitions, results, and failures.
    Protected by HasInternalServiceKey.
    """

    permission_classes = [HasInternalServiceKey]
    throttle_classes = []

    def post(self, request: Request, id: Any) -> Response:
        try:
            run = AgentRun.objects.get(pk=id)
        except AgentRun.DoesNotExist:
            raise NotFound(detail=f"Agent run '{id}' not found.")

        data = request.data or {}
        new_status = data.get("status")
        if not new_status:
            raise ValidationError({"status": "Field 'status' is required."})

        valid_statuses = {s[0] for s in AgentRun.Status.choices}
        if new_status not in valid_statuses:
            raise ValidationError({"status": f"Invalid status '{new_status}'."})

        result = data.get("result")
        error = data.get("error")
        metadata = data.get("metadata") or {}
        if "attempt_id" in data:
            metadata["attempt_id"] = data["attempt_id"]

        correlation_id = (
            getattr(request, "correlation_id", "")
            or request.headers.get("X-Correlation-Id", "")
        )

        try:
            updated_run = AgentRunLifecycleService.transition_to(
                run=run,
                new_status=new_status,
                result=result,
                error=error,
                metadata=metadata,
                correlation_id=correlation_id,
            )
        except AgentRunLifecycleError as exc:
            return Response(
                {
                    "error": "invalid_transition",
                    "message": str(exc),
                    "detail": {
                        "run_id": str(run.id),
                        "current_status": run.status,
                        "attempted_status": new_status,
                    },
                },
                status=status.HTTP_409_CONFLICT,
            )

        serializer = AgentRunDetailSerializer(updated_run)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AgentRunInternalContextView(APIView):
    """
    GET /api/v1/internal/agent-runs/{id}/context/

    Internal endpoint for the FastAPI Agent Runtime to retrieve the uploaded
    repository context for workflow execution. Protected by HasInternalServiceKey.
    """

    permission_classes = [HasInternalServiceKey]
    throttle_classes = []

    def get(self, request: Request, id: Any) -> Response:
        try:
            run = AgentRun.objects.get(pk=id)
        except AgentRun.DoesNotExist:
            raise NotFound(detail=f"Agent run '{id}' not found.")

        try:
            context_obj = run.context
        except Exception:
            return Response(
                {
                    "run_id": str(run.id),
                    "target_path": run.target_path,
                    "commit_sha": run.commit_sha,
                    "file_inventory": [],
                    "manifests": {},
                    "file_samples": [],
                    "stats": {},
                },
                status=status.HTTP_200_OK,
            )

        from apps.agent_runs.serializers import AgentRunContextDetailSerializer

        serializer = AgentRunContextDetailSerializer(context_obj)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AgentRunInternalEventsView(APIView):
    """
    POST /api/v1/internal/agent-runs/{id}/events/

    Internal endpoint invoked by FastAPI Agent Execution Coordinator and workflow
    nodes to report real-time execution events, tool invocations, LLM telemetry,
    and stage progress.
    Protected by HasInternalServiceKey. Accepts single event object or list of event objects.
    """

    permission_classes = [HasInternalServiceKey]
    throttle_classes = []

    def post(self, request: Request, id: Any) -> Response:
        try:
            run = AgentRun.objects.get(pk=id)
        except AgentRun.DoesNotExist:
            raise NotFound(detail=f"Agent run '{id}' not found.")

        payload = request.data
        if payload is None:
            raise ValidationError({"detail": "Request body must be JSON."})

        correlation_id = (
            getattr(request, "correlation_id", "")
            or request.headers.get("X-Correlation-Id", "")
        )

        try:
            if isinstance(payload, list):
                # Batch events
                events = EventPublishingService.record_events_batch(
                    run=run,
                    events_payload=payload,
                    source="agent-runtime",
                    correlation_id=correlation_id,
                )
                serialized = [
                    EventPublishingService.serialize_event_for_stream(e) for e in events
                ]
                return Response(
                    {"recorded": len(events), "events": serialized},
                    status=status.HTTP_201_CREATED,
                )
            elif isinstance(payload, dict):
                # Single event
                event_type = payload.get("event_type")
                if not event_type:
                    raise ValidationError({"event_type": "Field 'event_type' is required."})

                ev = EventPublishingService.record_event(
                    run=run,
                    event_type=event_type,
                    data=payload.get("data") or payload.get("metadata") or {},
                    severity=payload.get("severity", "info"),
                    message=payload.get("message", ""),
                    source=payload.get("source", "agent-runtime"),
                    workflow=payload.get("workflow", ""),
                    stage=payload.get("stage", ""),
                    node=payload.get("node", ""),
                    correlation_id=correlation_id,
                )
                return Response(
                    EventPublishingService.serialize_event_for_stream(ev),
                    status=status.HTTP_201_CREATED,
                )
            else:
                raise ValidationError({"detail": "Payload must be a JSON object or list."})
        except ValueError as exc:
            return Response(
                {"error": "validation_error", "message": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )



