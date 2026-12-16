"""NEX Agent Runs — Views.

Implements the agent run management REST API endpoints:

  GET  /api/v1/agent-runs/        — list user's runs (cursor paginated)
  POST /api/v1/agent-runs/        — create a new queued run
  GET  /api/v1/agent-runs/{id}/   — retrieve a single run with events
  POST /api/v1/agent-runs/{id}/cancel/ — cancel a cancellable run

Security model:
  - All endpoints require authentication (IsAuthenticated).
  - Runs are strictly scoped to request.user at queryset level.
  - Repository ownership is verified against request.user's GitHub installations.
  - Object-level IDOR protection: get(pk=id, user=request.user).
  - No internal stack traces are exposed to clients.
  - Correlation IDs are propagated through all responses and events.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Generator
from typing import Any

from django.db.models import Count, Q, QuerySet
from django.http import StreamingHttpResponse
from django_redis import get_redis_connection
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.agent_runs.models import AgentRun
from apps.agent_runs.serializers import (
    AgentRunApprovalSerializer,
    AgentRunCancelResponseSerializer,
    AgentRunContextUploadSerializer,
    AgentRunCreateSerializer,
    AgentRunDetailSerializer,
    AgentRunEventSerializer,
    AgentRunListSerializer,
    AgentRunTelemetrySerializer,
)
from apps.agent_runs.services import AgentRunLifecycleError, AgentRunLifecycleService
from apps.agent_runs.services.events import EventPublishingService
from apps.api.pagination import NexCursorPagination
from apps.api.runtime_client import (
    AgentRuntimeError,
    AgentRuntimeResponseError,
    AgentRuntimeUnavailableError,
)
from apps.api.throttling import AuthenticatedRateThrottle

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_user_run_or_404(run_id: Any, user: Any) -> AgentRun:
    """
    Fetch an AgentRun belonging to request.user, raising 404 if not found.
    Object-level IDOR protection: user cannot access other users' runs.
    """
    try:
        return AgentRun.objects.get(pk=run_id, user=user)
    except AgentRun.DoesNotExist:
        raise NotFound(detail="Agent run not found.")


def _resolve_repository(repo_uuid: Any, user: Any) -> Any | None:
    """
    Resolve a repository UUID to a Repository model instance.

    Validates that the repository belongs to the requesting user via their
    active GitHub App installation. Returns None if repo_uuid is None.

    Raises:
        NotFound: if the repository UUID is unknown.
        PermissionDenied: if the repository does not belong to this user.
    """
    if repo_uuid is None:
        return None

    from apps.repositories.models import Repository

    try:
        repo = Repository.objects.get(pk=repo_uuid)
    except Repository.DoesNotExist:
        raise NotFound(detail="Repository not found.")

    if repo.owner_id != user.id:
        raise PermissionDenied(
            detail="You do not have access to the specified repository."
        )

    if getattr(repo, "installation_id", None) and repo.installation.user_id != user.id:
        raise PermissionDenied(
            detail="You do not have access to the specified repository."
        )

    return repo


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


class AgentRunListCreateView(APIView):
    """
    GET  /api/v1/agent-runs/   — list the authenticated user's agent runs
    POST /api/v1/agent-runs/   — create a new queued agent run

    Filtering (GET):
        status      — one of: queued, running, waiting_approval, completed, failed, cancelled
        command     — one of: inspect, review, fix, test, security
        repository  — UUID of a repository
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request) -> Response:
        """Return a cursor-paginated list of runs owned by request.user."""
        qs = self._build_queryset(request)

        paginator = NexCursorPagination()
        page = paginator.paginate_queryset(qs, request, view=self)

        serializer = AgentRunListSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    def post(self, request: Request) -> Response:
        """Create a new agent run in QUEUED status."""
        serializer = AgentRunCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # Resolve optional repository with ownership enforcement
        repository = _resolve_repository(data.get("repository"), request.user)

        correlation_id = getattr(request, "correlation_id", "")

        run = AgentRunLifecycleService.create_run(
            user=request.user,
            command=data["command"],
            title=data.get("title", ""),
            task_description=data.get("task_description", ""),
            source=data.get("source", AgentRun.Source.WEB),
            config=data.get("config", {}),
            target_path=data.get("target_path", ""),
            commit_sha=data.get("commit_sha", ""),
            repository=repository,
            correlation_id=correlation_id,
            request=request,
        )

        if data.get("auto_dispatch", False):
            try:
                AgentRunLifecycleService.dispatch_run(
                    run=run,
                    actor=request.user,
                    correlation_id=correlation_id,
                    request=request,
                )
            except Exception as exc:
                logger.warning(
                    "Auto-dispatch failed for run %s: %s",
                    run.id,
                    exc,
                    extra={"run_id": str(run.id), "correlation_id": correlation_id},
                )

        # Prefetch events for the detail response
        run_with_events = (
            AgentRun.objects.prefetch_related("events__actor")
            .select_related("repository")
            .get(pk=run.pk)
        )

        out = AgentRunDetailSerializer(run_with_events)
        return Response(out.data, status=status.HTTP_201_CREATED)

    def _build_queryset(self, request: Request) -> QuerySet:
        """Build user-scoped, filtered queryset with optimised prefetches."""
        qs = (
            AgentRun.objects.filter(user=request.user)
            .select_related("repository")
            .order_by("-created_at")
        )

        status_filter = request.query_params.get("status")
        if status_filter:
            valid_statuses = {s[0] for s in AgentRun.Status.choices}
            if status_filter not in valid_statuses:
                raise ValidationError(
                    {"status": f"Invalid status value '{status_filter}'."}
                )
            qs = qs.filter(status=status_filter)

        command_filter = request.query_params.get("command")
        if command_filter:
            valid_commands = {c[0] for c in AgentRun.Command.choices}
            if command_filter not in valid_commands:
                raise ValidationError(
                    {"command": f"Invalid command value '{command_filter}'."}
                )
            qs = qs.filter(command=command_filter)

        repository_filter = request.query_params.get("repository")
        if repository_filter:
            qs = qs.filter(repository__id=repository_filter)

        return qs


class AgentRunMetricsView(APIView):
    """
    GET /api/v1/agent-runs/metrics/ — Aggregated run metrics for the authenticated user.

    Returns real database status counts:
      - total
      - running
      - completed
      - failed
      - cancelled
      - queued
      - waiting_approval
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request) -> Response:
        qs = AgentRun.objects.filter(user=request.user)
        metrics = qs.aggregate(
            total=Count("id"),
            running=Count("id", filter=Q(status=AgentRun.Status.RUNNING)),
            completed=Count("id", filter=Q(status=AgentRun.Status.COMPLETED)),
            failed=Count("id", filter=Q(status=AgentRun.Status.FAILED)),
            cancelled=Count("id", filter=Q(status=AgentRun.Status.CANCELLED)),
            queued=Count("id", filter=Q(status=AgentRun.Status.QUEUED)),
            waiting_approval=Count("id", filter=Q(status=AgentRun.Status.WAITING_APPROVAL)),
        )
        return Response(metrics, status=status.HTTP_200_OK)


class AgentRunDetailView(APIView):
    """
    GET /api/v1/agent-runs/{id}/ — retrieve a single run with full detail.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request, id: Any) -> Response:
        """Return full detail for a single run owned by request.user."""
        run = (
            AgentRun.objects.prefetch_related("events__actor")
            .select_related("repository")
            .filter(user=request.user)
        )
        try:
            run = run.get(pk=id)
        except AgentRun.DoesNotExist:
            raise NotFound(detail="Agent run not found.")

        serializer = AgentRunDetailSerializer(run)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AgentRunCancelView(APIView):
    """
    POST /api/v1/agent-runs/{id}/cancel/ — cancel a cancellable run.

    Idempotent: cancelling an already-cancelled run returns 200 with
    the existing state rather than an error.

    Returns 409 Conflict for completed or failed runs.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, id: Any) -> Response:
        """Cancel the run if it is in a cancellable state."""
        run = _get_user_run_or_404(id, request.user)
        correlation_id = getattr(request, "correlation_id", "")

        try:
            updated_run = AgentRunLifecycleService.cancel_run(
                run=run,
                actor=request.user,
                correlation_id=correlation_id,
                request=request,
            )
        except AgentRunLifecycleError as exc:
            return Response(
                {
                    "error": "cannot_cancel",
                    "message": str(exc),
                    "detail": {
                        "current_status": run.status,
                        "run_id": str(run.id),
                    },
                },
                status=status.HTTP_409_CONFLICT,
            )

        serializer = AgentRunCancelResponseSerializer(
            {
                "id": updated_run.id,
                "status": updated_run.status,
                "cancelled_at": updated_run.cancelled_at,
            }
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class AgentRunDispatchView(APIView):
    """
    POST /api/v1/agent-runs/{id}/dispatch/ — dispatch a queued run for execution.

    Validates that the run is owned by request.user and in QUEUED status.
    Calls the FastAPI execution coordinator to begin workflow execution.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, id: Any) -> Response:
        run = _get_user_run_or_404(id, request.user)
        correlation_id = getattr(request, "correlation_id", "")

        try:
            dispatch_res = AgentRunLifecycleService.dispatch_run(
                run=run,
                actor=request.user,
                correlation_id=correlation_id,
                request=request,
            )
            return Response(dispatch_res, status=status.HTTP_202_ACCEPTED)
        except AgentRunLifecycleError as exc:
            return Response(
                {
                    "error": "cannot_dispatch",
                    "message": str(exc),
                    "detail": {
                        "current_status": run.status,
                        "run_id": str(run.id),
                    },
                },
                status=status.HTTP_409_CONFLICT,
            )
        except AgentRuntimeUnavailableError as exc:
            return Response(
                {
                    "error": "runtime_unavailable",
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except AgentRuntimeResponseError as exc:
            return Response(
                {
                    "error": exc.code,
                    "message": exc.message,
                    "detail": exc.detail,
                },
                status=exc.status_code,
            )
        except AgentRuntimeError as exc:
            return Response(
                {
                    "error": "runtime_error",
                    "message": str(exc),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )


class AgentRunContextUploadView(APIView):
    """
    POST /api/v1/agent-runs/{id}/context/

    Uploads bounded repository context for an AgentRun in QUEUED status.
    Protected by IsAuthenticated and user ownership.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, id: Any) -> Response:
        run = _get_user_run_or_404(id, request.user)
        if run.status != AgentRun.Status.QUEUED:
            return Response(
                {
                    "error": "invalid_status",
                    "message": f"Context can only be uploaded for runs in QUEUED status (current status: '{run.status}').",
                    "detail": {"run_id": str(run.id), "current_status": run.status},
                },
                status=status.HTTP_409_CONFLICT,
            )

        serializer = AgentRunContextUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        from apps.agent_runs.models import AgentRunContext

        context_obj, _ = AgentRunContext.objects.update_or_create(
            run=run,
            defaults={
                "target_path": data.get("target_path", run.target_path),
                "git_branch": data.get("git_branch", ""),
                "commit_sha": data.get("commit_sha", run.commit_sha),
                "is_dirty": data.get("is_dirty", False),
                "total_files": data.get("total_files", 0),
                "total_bytes": data.get("total_bytes", 0),
                "file_inventory": data.get("file_inventory", []),
                "manifests": data.get("manifests", {}),
                "file_samples": data.get("file_samples", []),
                "stats": data.get("stats", {}),
            },
        )

        return Response(
            {
                "status": "uploaded",
                "run_id": str(run.id),
                "samples_count": len(context_obj.file_samples),
                "total_files": context_obj.total_files,
                "message": "Repository context uploaded successfully.",
            },
            status=status.HTTP_201_CREATED,
        )


class AgentRunEventsListView(APIView):
    """
    GET /api/v1/agent-runs/{id}/events/

    List historical events for a run. Supports filtering by after_sequence,
    event_type, and stage with pagination limit (max 1000).
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request: Request, id: Any) -> Response:
        run = _get_user_run_or_404(id, request.user)
        qs = run.events.all().order_by("sequence")

        after_seq = request.query_params.get("after_sequence")
        if after_seq and after_seq.isdigit():
            qs = qs.filter(sequence__gt=int(after_seq))

        ev_type = request.query_params.get("event_type")
        if ev_type:
            qs = qs.filter(event_type=ev_type)

        stage = request.query_params.get("stage")
        if stage:
            qs = qs.filter(stage=stage)

        limit = min(int(request.query_params.get("limit", 100)), 1000)
        events = list(qs[:limit])

        serializer = AgentRunEventSerializer(events, many=True)
        return Response(
            {
                "run_id": str(run.id),
                "total": len(events),
                "latest_sequence": events[-1].sequence if events else (int(after_seq) if after_seq and after_seq.isdigit() else 0),
                "events": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class AgentRunTelemetryView(APIView):
    """
    GET /api/v1/agent-runs/{id}/telemetry/

    Retrieve aggregated execution telemetry (tokens, durations, stages, model info).
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request: Request, id: Any) -> Response:
        run = _get_user_run_or_404(id, request.user)
        telemetry = EventPublishingService.compute_run_telemetry(run)
        serializer = AgentRunTelemetrySerializer(telemetry)
        return Response(serializer.data, status=status.HTTP_200_OK)


class AgentRunStreamTicketView(APIView):
    """
    POST /api/v1/agent-runs/{id}/events/ticket/

    Issues a single-use 60-second ticket for browser EventSource SSE connections.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request: Request, id: Any) -> Response:
        run = _get_user_run_or_404(id, request.user)
        ticket = EventPublishingService.create_stream_ticket(
            run_id=run.id, user_id=request.user.id
        )
        return Response(
            {"ticket": ticket, "expires_in": 60, "run_id": str(run.id)},
            status=status.HTTP_201_CREATED,
        )


class AgentRunEventsStreamView(APIView):
    """
    GET /api/v1/agent-runs/{id}/events/stream/

    Real-time Server-Sent Events (SSE) streaming endpoint for an AgentRun.
    Authenticates via Bearer token (CLI) or single-use ticket (browser).
    Supports replay via Last-Event-ID / after_sequence, real-time Redis Pub/Sub,
    15s heartbeats, and clean disconnects.
    """

    permission_classes: list[Any] = []  # Custom auth handling inside view for EventSource ticket support
    throttle_classes: list[Any] = []

    def get(self, request: Request, id: Any) -> Any:
        # Authenticate request
        user = request.user
        ticket = request.query_params.get("ticket")

        if user and getattr(user, "is_authenticated", False):
            run = _get_user_run_or_404(id, user)
        elif ticket:
            valid = EventPublishingService.validate_and_consume_stream_ticket(
                ticket=ticket, run_id=id
            )
            if not valid:
                return Response(
                    {"detail": "Invalid or expired stream ticket."},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            try:
                run = AgentRun.objects.get(pk=id)
            except AgentRun.DoesNotExist:
                raise NotFound(detail=f"Agent run '{id}' not found.")
        else:
            return Response(
                {"detail": "Authentication credentials were not provided. Pass Bearer token or ticket."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # Determine starting sequence from Last-Event-ID header or after_sequence query param
        last_seq = 0
        header_id = request.headers.get("Last-Event-Id") or request.headers.get("Last-Event-ID")
        if header_id and header_id.isdigit():
            last_seq = int(header_id)
        elif request.query_params.get("after_sequence") and request.query_params.get("after_sequence", "").isdigit():
            last_seq = int(request.query_params.get("after_sequence", "0"))

        def event_generator() -> Generator[str, None, None]:
            nonlocal last_seq
            # 1. Replay existing committed events
            replayed = list(run.events.filter(sequence__gt=last_seq).order_by("sequence"))
            for ev in replayed:
                last_seq = ev.sequence
                yield f"id: {ev.sequence}\nevent: {ev.event_type}\ndata: {json.dumps(EventPublishingService.serialize_event_for_stream(ev))}\n\n"

            # 2. Check if run is already in terminal state
            run.refresh_from_db()
            if run.is_terminal:
                yield f"event: close\ndata: {json.dumps({'reason': 'terminal_state', 'status': run.status, 'latest_sequence': last_seq})}\n\n"
                return

            # 3. Connect to Redis Pub/Sub channel
            channel = f"agent_runs:{run.id}:events"
            pubsub = None
            try:
                redis_conn = get_redis_connection("default")
                pubsub = redis_conn.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(channel)
            except Exception as exc:
                logger.warning(
                    "Could not subscribe to Redis pubsub for stream %s: %s (falling back to DB polling)",
                    run.id,
                    exc,
                )
                pubsub = None

            last_heartbeat = time.time()
            try:
                while True:
                    if pubsub:
                        try:
                            msg = pubsub.get_message(timeout=1.0)
                            if msg and msg.get("type") == "message":
                                raw = msg.get("data")
                                if isinstance(raw, bytes):
                                    raw = raw.decode("utf-8")
                                ev_dict = json.loads(raw)
                                seq = ev_dict.get("sequence", 0)
                                if seq > last_seq:
                                    last_seq = seq
                                    ev_type = ev_dict.get("event_type", "execution.log")
                                    yield f"id: {seq}\nevent: {ev_type}\ndata: {json.dumps(ev_dict)}\n\n"
                                    if ev_type in (
                                        "run.completed",
                                        "run.failed",
                                        "run.cancelled",
                                    ):
                                        yield f"event: close\ndata: {json.dumps({'reason': 'terminal_state', 'status': ev_type.split('.')[-1], 'latest_sequence': last_seq})}\n\n"
                                        break
                        except Exception as exc:
                            logger.warning("Redis stream message processing error: %s", exc)
                            pubsub = None
                    else:
                        # Bounded DB polling fallback
                        time.sleep(1.5)
                        missed = list(run.events.filter(sequence__gt=last_seq).order_by("sequence"))
                        for ev in missed:
                            last_seq = ev.sequence
                            yield f"id: {ev.sequence}\nevent: {ev.event_type}\ndata: {json.dumps(EventPublishingService.serialize_event_for_stream(ev))}\n\n"
                        run.refresh_from_db()
                        if run.is_terminal:
                            yield f"event: close\ndata: {json.dumps({'reason': 'terminal_state', 'status': run.status, 'latest_sequence': last_seq})}\n\n"
                            break

                    # 4. SSE keepalive heartbeat every 15s
                    if time.time() - last_heartbeat >= 15.0:
                        last_heartbeat = time.time()
                        yield ": heartbeat\n\n"
            except GeneratorExit:
                logger.debug("Client closed SSE stream for run %s", run.id)
            finally:
                if pubsub:
                    try:
                        pubsub.unsubscribe(channel)
                        pubsub.close()
                    except Exception:
                        pass

        response = StreamingHttpResponse(event_generator(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache, no-transform"
        response["Connection"] = "keep-alive"
        response["X-Accel-Buffering"] = "no"
        return response


class AgentRunApproveView(APIView):
    """
    POST /api/v1/agent-runs/{id}/approve/

    Resolve a human approval gate for an AgentRun currently in WAITING_APPROVAL status.
    Protected by IsAuthenticated and strict object-level user ownership.

    Body:
        {"approved": true|false, "reason": "optional reason"}
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def post(self, request: Request, id: Any) -> Response:
        run = _get_user_run_or_404(id, request.user)
        if run.status != AgentRun.Status.WAITING_APPROVAL:
            return Response(
                {
                    "error": "invalid_status",
                    "message": f"Run {run.id} is not awaiting approval (current status: '{run.status}').",
                    "detail": {
                        "status": run.status,
                        "run_id": str(run.id),
                    },
                },
                status=status.HTTP_409_CONFLICT,
            )

        serializer = AgentRunApprovalSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        approved = serializer.validated_data["approved"]
        reason = serializer.validated_data.get("reason", "")
        explicit_risk_acknowledged = bool(serializer.validated_data.get("explicit_risk_acknowledged", False))
        allow_deletions = bool(serializer.validated_data.get("allow_deletions", False))

        try:
            resolved_run = AgentRunLifecycleService.resolve_approval(
                run=run,
                actor=request.user,
                approved=approved,
                reason=reason,
                explicit_risk_acknowledged=explicit_risk_acknowledged,
                allow_deletions=allow_deletions,
                request=request,
            )
            return Response(
                AgentRunDetailSerializer(resolved_run, context={"request": request}).data,
                status=status.HTTP_200_OK,
            )
        except AgentRunLifecycleError as exc:
            return Response(
                {
                    "error": "lifecycle_error",
                    "message": str(exc),
                },
                status=status.HTTP_409_CONFLICT,
            )
        except AgentRuntimeUnavailableError as exc:
            return Response(
                {
                    "error": "runtime_unavailable",
                    "message": str(exc),
                    "detail": getattr(exc, "detail", None),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except AgentRuntimeError as exc:
            return Response(
                {
                    "error": "runtime_error",
                    "message": str(exc),
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )


class AgentRunReviewView(APIView):
    """
    GET  /api/v1/agent-runs/{id}/review/  — Retrieve developer review package & diffs.
    POST /api/v1/agent-runs/{id}/review/  — Submit comments, request revisions, or approve review.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request, id: Any) -> Response:
        run = _get_user_run_or_404(id, request.user)
        if run.command != AgentRun.Command.CODING:
            return Response(
                {"error": "invalid_command", "message": "Developer review is only available for coding runs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        res = run.result if isinstance(run.result, dict) else {}
        pending = res.get("pending_approval") if isinstance(res.get("pending_approval"), dict) else {}
        details = pending.get("details") if isinstance(pending.get("details"), dict) else {}
        return Response(
            {
                "run_id": str(run.id),
                "status": run.status,
                "review_revision": res.get("review_revision") or details.get("revision_number") or 0,
                "review_status": res.get("review_status") or ("awaiting_review" if pending.get("action") == "coding_developer_review" else "pending"),
                "review_package": res.get("review_package"),
                "review_history": res.get("review_history") or [],
                "pending_details": details if pending.get("action") == "coding_developer_review" else None,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request: Request, id: Any) -> Response:
        from apps.audit_logs.models import SecurityAuditEvent

        run = _get_user_run_or_404(id, request.user)
        if run.command != AgentRun.Command.CODING:
            return Response(
                {"error": "invalid_command", "message": "Developer review is only available for coding runs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if run.status != AgentRun.Status.WAITING_APPROVAL:
            return Response(
                {"error": "invalid_status", "message": f"Run {run.id} is not awaiting developer review (status='{run.status}')."},
                status=status.HTTP_409_CONFLICT,
            )

        data = request.data if isinstance(request.data, dict) else {}
        decision_type = str(data.get("decision_type") or "approve").strip().lower()
        if decision_type not in {"approve", "request_changes", "reject"}:
            return Response(
                {"error": "validation_error", "message": "decision_type must be 'approve', 'request_changes', or 'reject'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        reason = str(data.get("reason") or "")[:1000]
        comments = data.get("comments") if isinstance(data.get("comments"), list) else []
        delivery_mode = str(data.get("delivery_mode") or "review_only").strip().lower()
        if delivery_mode not in {"review_only", "commit_only", "push_and_pr"}:
            delivery_mode = "review_only"

        extra_decision: dict[str, Any] = {
            "decision_type": decision_type,
            "request_changes": decision_type == "request_changes",
            "comments": comments[:25],
            "delivery_mode": delivery_mode,
        }
        for field in ("branch_name", "commit_message", "pr_title", "pr_body"):
            if field in data and data[field] is not None:
                extra_decision[field] = str(data[field])[:4000]

        approved_bool = decision_type != "reject"
        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.CODING_REVIEW_SUBMITTED,
            user=request.user,
            request=request,
            metadata={"agent_run_id": str(run.id), "decision_type": decision_type, "delivery_mode": delivery_mode},
        )
        try:
            resolved_run = AgentRunLifecycleService.resolve_approval(
                run=run,
                actor=request.user,
                approved=approved_bool,
                reason=reason,
                extra_decision=extra_decision,
                request=request,
            )
            return Response(
                AgentRunDetailSerializer(resolved_run, context={"request": request}).data,
                status=status.HTTP_200_OK,
            )
        except AgentRunLifecycleError as exc:
            return Response({"error": "lifecycle_error", "message": str(exc)}, status=status.HTTP_409_CONFLICT)


class AgentRunDeliveryView(APIView):
    """
    GET  /api/v1/agent-runs/{id}/delivery/  — Retrieve Git delivery status & operation history.
    POST /api/v1/agent-runs/{id}/delivery/  — Approve or reject explicit Git delivery actions.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [AuthenticatedRateThrottle]

    def get(self, request: Request, id: Any) -> Response:
        run = _get_user_run_or_404(id, request.user)
        if run.command != AgentRun.Command.CODING:
            return Response(
                {"error": "invalid_command", "message": "Git delivery is only available for coding runs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        res = run.result if isinstance(run.result, dict) else {}
        pending = res.get("pending_approval") if isinstance(res.get("pending_approval"), dict) else {}
        details = pending.get("details") if isinstance(pending.get("details"), dict) else {}
        return Response(
            {
                "run_id": str(run.id),
                "status": run.status,
                "delivery_mode": res.get("delivery_mode") or "review_only",
                "delivery_status": res.get("delivery_status") or ("awaiting_approval" if pending.get("action") == "coding_git_delivery_approval" else "not_started"),
                "delivery_approval_status": res.get("delivery_approval_status") or "not_required",
                "git_delivery_result": res.get("git_delivery_result"),
                "git_operations": res.get("git_operations") or [],
                "pending_details": details if pending.get("action") == "coding_git_delivery_approval" else None,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request: Request, id: Any) -> Response:
        from apps.audit_logs.models import SecurityAuditEvent

        run = _get_user_run_or_404(id, request.user)
        if run.command != AgentRun.Command.CODING:
            return Response(
                {"error": "invalid_command", "message": "Git delivery is only available for coding runs."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if run.status != AgentRun.Status.WAITING_APPROVAL:
            return Response(
                {"error": "invalid_status", "message": f"Run {run.id} is not awaiting delivery approval (status='{run.status}')."},
                status=status.HTTP_409_CONFLICT,
            )

        data = request.data if isinstance(request.data, dict) else {}
        approved = bool(data.get("approved", False))
        reason = str(data.get("reason") or "")[:1000]
        extra_decision: dict[str, Any] = {}
        for field in ("branch_name", "commit_message", "pr_title", "pr_body", "delivery_mode"):
            if field in data and data[field] is not None:
                extra_decision[field] = str(data[field])[:4000]

        if approved:
            SecurityAuditEvent.record(
                SecurityAuditEvent.EventType.CODING_DELIVERY_APPROVED,
                user=request.user,
                request=request,
                metadata={"agent_run_id": str(run.id), "delivery_mode": extra_decision.get("delivery_mode", "")},
            )
        try:
            resolved_run = AgentRunLifecycleService.resolve_approval(
                run=run,
                actor=request.user,
                approved=approved,
                reason=reason,
                extra_decision=extra_decision,
                request=request,
            )
            return Response(
                AgentRunDetailSerializer(resolved_run, context={"request": request}).data,
                status=status.HTTP_200_OK,
            )
        except AgentRunLifecycleError as exc:
            return Response({"error": "lifecycle_error", "message": str(exc)}, status=status.HTTP_409_CONFLICT)




