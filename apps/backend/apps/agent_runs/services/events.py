"""
NEX Agent Runs — Event Persistence & Publishing Service (Phase 5).

Provides concurrency-safe monotonic event sequencing, payload sanitization,
PostgreSQL persistence, and Redis Pub/Sub event broadcasting.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from django.db import transaction
from django_redis import get_redis_connection

from apps.agent_runs.events import (
    ALL_ALLOWED_EVENTS,
    EVENT_SCHEMA_VERSION,
    normalize_event_type,
    validate_event_payload,
)
from apps.agent_runs.models import AgentRun, AgentRunEvent

logger = logging.getLogger(__name__)


class EventPublishingService:
    """
    Authoritative service for persisting and broadcasting AgentRun events.

    Guarantees:
    - Monotonically increasing sequence allocation per AgentRun.
    - Strict concurrency safety via select_for_update() row locking.
    - Zero event sequence gaps or duplicate collisions.
    - 64 KB payload boundary check & recursive sensitive data masking.
    - Asynchronous on_commit Redis Pub/Sub publishing.
    - Graceful failover if Redis is temporarily unavailable.
    """

    @classmethod
    def record_event(
        cls,
        *,
        run: AgentRun | uuid.UUID | str,
        event_type: str,
        data: dict[str, Any] | None = None,
        severity: str = "info",
        message: str = "",
        source: str = "agent-runtime",
        workflow: str = "",
        stage: str = "",
        node: str = "",
        actor: Any = None,
        correlation_id: str = "",
    ) -> AgentRunEvent:
        """
        Record a single event with concurrency-safe sequence allocation.

        Must be called within an active transaction or will create its own atomic block.
        Publishes to Redis Pub/Sub channel 'agent_runs:{run_id}:events' on transaction commit.
        """
        run_id = run.pk if isinstance(run, AgentRun) else run

        with transaction.atomic():
            # Exclusive row lock on the parent AgentRun to serialize sequence increments
            run_locked = AgentRun.objects.select_for_update().get(pk=run_id)
            seq = run_locked.next_sequence
            run_locked.next_sequence = seq + 1
            run_locked.save(update_fields=["next_sequence", "updated_at"])

            # Validate and sanitize data
            # Check if event_type is in allowed catalog or legacy
            raw_type = event_type.strip()
            if raw_type not in ALL_ALLOWED_EVENTS:
                norm_type, clean_data, sev = validate_event_payload(
                    raw_type, data, severity
                )
                stored_type = norm_type
            else:
                _, clean_data, sev = validate_event_payload(
                    normalize_event_type(raw_type), data, severity
                )
                stored_type = raw_type

            event = AgentRunEvent.objects.create(
                run=run_locked,
                sequence=seq,
                schema_version=EVENT_SCHEMA_VERSION,
                event_type=stored_type,
                source=source,
                workflow=workflow or getattr(run_locked, "command", ""),
                stage=stage,
                node=node,
                severity=sev,
                message=message or "",
                data=clean_data,
                actor=actor if (actor and getattr(actor, "is_authenticated", False)) else None,
                correlation_id=correlation_id or "system-event",
            )

            # Schedule Redis pub/sub publication upon transaction commit
            event_dict = cls.serialize_event_for_stream(event)
            channel = f"agent_runs:{run_id}:events"
            transaction.on_commit(lambda: cls._publish_to_redis(channel, event_dict))

        return event

    @classmethod
    def record_events_batch(
        cls,
        *,
        run: AgentRun | uuid.UUID | str,
        events_payload: list[dict[str, Any]],
        source: str = "agent-runtime",
        correlation_id: str = "",
    ) -> list[AgentRunEvent]:
        """
        Record multiple events in a single atomic transaction.

        Allocates a contiguous block of sequence numbers and publishes all events on commit.
        """
        if not events_payload:
            return []

        run_id = run.pk if isinstance(run, AgentRun) else run
        created_events: list[AgentRunEvent] = []
        serialized_events: list[dict[str, Any]] = []

        with transaction.atomic():
            run_locked = AgentRun.objects.select_for_update().get(pk=run_id)
            start_seq = run_locked.next_sequence
            total = len(events_payload)
            run_locked.next_sequence = start_seq + total
            run_locked.save(update_fields=["next_sequence", "updated_at"])

            for idx, item in enumerate(events_payload):
                seq = start_seq + idx
                raw_type = str(item.get("event_type", "execution.log")).strip()
                if raw_type not in ALL_ALLOWED_EVENTS:
                    norm_type, clean_data, sev = validate_event_payload(
                        raw_type, item.get("data"), item.get("severity", "info")
                    )
                    stored_type = norm_type
                else:
                    _, clean_data, sev = validate_event_payload(
                        normalize_event_type(raw_type),
                        item.get("data"),
                        item.get("severity", "info"),
                    )
                    stored_type = raw_type

                ev = AgentRunEvent.objects.create(
                    run=run_locked,
                    sequence=seq,
                    schema_version=EVENT_SCHEMA_VERSION,
                    event_type=stored_type,
                    source=item.get("source", source),
                    workflow=item.get("workflow", "") or getattr(run_locked, "command", ""),
                    stage=item.get("stage", ""),
                    node=item.get("node", ""),
                    severity=sev,
                    message=item.get("message", ""),
                    data=clean_data,
                    correlation_id=item.get("correlation_id", correlation_id) or "system-event",
                )
                created_events.append(ev)
                serialized_events.append(cls.serialize_event_for_stream(ev))

            channel = f"agent_runs:{run_id}:events"
            transaction.on_commit(
                lambda: cls._publish_batch_to_redis(channel, serialized_events)
            )

        return created_events

    @classmethod
    def serialize_event_for_stream(cls, event: AgentRunEvent) -> dict[str, Any]:
        """Convert AgentRunEvent into standard JSON-serializable dictionary."""
        return {
            "id": str(event.id),
            "sequence": event.sequence,
            "schema_version": event.schema_version,
            "event_type": event.event_type,
            "normalized_type": normalize_event_type(event.event_type),
            "source": event.source,
            "workflow": event.workflow,
            "stage": event.stage,
            "node": event.node,
            "severity": event.severity,
            "message": event.message,
            "data": event.data,
            "correlation_id": event.correlation_id,
            "created_at": event.created_at.isoformat(),
        }

    @classmethod
    def _publish_to_redis(cls, channel: str, event_dict: dict[str, Any]) -> None:
        """Publish single event to Redis Pub/Sub channel. Non-blocking & fault-tolerant."""
        try:
            redis_client = get_redis_connection("default")
            payload = json.dumps(event_dict)
            redis_client.publish(channel, payload)
        except Exception as exc:
            logger.warning(
                "Redis Pub/Sub publish failed for channel %s: %s (will fall back to polling)",
                channel,
                exc,
            )

    @classmethod
    def _publish_batch_to_redis(
        cls, channel: str, event_dicts: list[dict[str, Any]]
    ) -> None:
        """Publish batch of events to Redis Pub/Sub channel via pipeline."""
        try:
            redis_client = get_redis_connection("default")
            pipe = redis_client.pipeline(transaction=False)
            for ev in event_dicts:
                pipe.publish(channel, json.dumps(ev))
            pipe.execute()
        except Exception as exc:
            logger.warning(
                "Redis Pub/Sub batch publish failed for channel %s: %s",
                channel,
                exc,
            )

    @classmethod
    def create_stream_ticket(cls, *, run_id: uuid.UUID | str, user_id: Any) -> str:
        """Generate a cryptographically secure single-use ticket stored in Redis DB 0 with 60s TTL."""
        import secrets

        ticket = secrets.token_urlsafe(32)
        redis_client = get_redis_connection("default")
        key = f"stream_ticket:{ticket}"
        value = f"{run_id}:{user_id}"
        redis_client.setex(key, 60, value)
        return ticket

    @classmethod
    def validate_and_consume_stream_ticket(
        cls, *, ticket: str, run_id: uuid.UUID | str
    ) -> bool:
        """Atomically validate and delete single-use ticket via GETDEL."""
        if not ticket:
            return False
        try:
            redis_client = get_redis_connection("default")
            key = f"stream_ticket:{ticket}"
            val = redis_client.getdel(key)
            if not val:
                return False
            val_str = val.decode("utf-8") if isinstance(val, bytes) else str(val)
            expected_prefix = f"{run_id}:"
            return val_str.startswith(expected_prefix)
        except Exception as exc:
            logger.warning("Failed to validate stream ticket via Redis: %s", exc)
            return False

    @classmethod
    def compute_run_telemetry(cls, run: AgentRun) -> dict[str, Any]:
        """Compute aggregated telemetry metrics across all events for a run."""
        events = list(run.events.all().order_by("sequence"))
        total_tokens = 0
        prompt_tokens = 0
        completion_tokens = 0
        models_used: set[str] = set()
        stages_map: dict[str, dict[str, Any]] = {}
        current_stage = ""
        current_node = ""
        warning_count = 0
        error_count = 0

        for ev in events:
            sev = ev.severity.lower()
            if sev == "warning":
                warning_count += 1
            elif sev in ("error", "critical"):
                error_count += 1

            if ev.stage:
                current_stage = ev.stage
                if ev.stage not in stages_map:
                    stages_map[ev.stage] = {
                        "name": ev.stage,
                        "status": "in_progress",
                        "nodes": [],
                        "duration_ms": 0.0,
                    }
            if ev.node:
                current_node = ev.node

            # LLM tokens
            if ev.event_type == "llm.usage":
                d = ev.data or {}
                try:
                    pt = int(d.get("prompt_tokens", 0) or 0)
                except (ValueError, TypeError):
                    pt = 0
                try:
                    ct = int(d.get("completion_tokens", 0) or 0)
                except (ValueError, TypeError):
                    ct = 0
                try:
                    tt = int(d.get("total_tokens", pt + ct) or 0)
                except (ValueError, TypeError):
                    tt = pt + ct
                prompt_tokens += pt
                completion_tokens += ct
                total_tokens += tt
                m = d.get("model")
                if m and str(m) != "[REDACTED]":
                    models_used.add(str(m))

            # Node completion duration
            if ev.event_type == "workflow.node.completed" and ev.stage in stages_map:
                dur = float(ev.data.get("duration_ms", 0.0) or 0.0)
                stages_map[ev.stage]["duration_ms"] += dur
                if ev.node and ev.node not in stages_map[ev.stage]["nodes"]:
                    stages_map[ev.stage]["nodes"].append(ev.node)

            if ev.event_type == "workflow.stage.completed" and ev.stage in stages_map:
                stages_map[ev.stage]["status"] = "completed"
            elif ev.event_type == "workflow.stage.failed" and ev.stage in stages_map:
                stages_map[ev.stage]["status"] = "failed"

        # If run is completed, mark active stage as completed
        if run.is_terminal and current_stage in stages_map:
            if run.status == AgentRun.Status.COMPLETED:
                stages_map[current_stage]["status"] = "completed"
            elif run.status in (AgentRun.Status.FAILED, AgentRun.Status.CANCELLED):
                stages_map[current_stage]["status"] = run.status

        return {
            "run_id": run.id,
            "status": run.status,
            "duration_seconds": run.duration_seconds,
            "total_events": len(events),
            "latest_sequence": events[-1].sequence if events else 0,
            "current_stage": current_stage,
            "current_node": current_node,
            "total_tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "models_used": sorted(models_used),
            "stages": list(stages_map.values()),
            "warning_count": warning_count,
            "error_count": error_count,
        }
