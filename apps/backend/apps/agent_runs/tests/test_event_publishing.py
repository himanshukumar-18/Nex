"""
NEX Agent Runs — Event Publishing & Observability Tests (Phase 5).

Tests monotonic event sequence allocation, batching, sensitive key redaction,
internal event reporting endpoint, and Redis publication resilience.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.agent_runs.events import (
    EXECUTION_LOG,
    WORKFLOW_NODE_COMPLETED,
    WORKFLOW_NODE_STARTED,
    normalize_event_type,
    sanitize_event_data,
    validate_event_payload,
)
from apps.agent_runs.models import AgentRun, AgentRunEvent
from apps.agent_runs.services.events import EventPublishingService

User = get_user_model()


def make_user(email: str = "test@nex.dev") -> User:
    uid = f"uid_{email.split('@')[0].replace('.', '_')}"
    return User.objects.create_user(
        email=email,
        firebase_uid=uid,
        email_verified=True,
        is_active=True,
    )


class EventPublishingServiceTests(TestCase):
    def setUp(self) -> None:
        self.user = make_user("testuser@example.com")
        self.run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.RUNNING,
        )

    def test_record_single_event_allocates_monotonic_sequence(self) -> None:
        ev1 = EventPublishingService.record_event(
            run=self.run,
            event_type=WORKFLOW_NODE_STARTED,
            data={"node": "discovery"},
            stage="discovery",
        )
        ev2 = EventPublishingService.record_event(
            run=self.run,
            event_type=WORKFLOW_NODE_COMPLETED,
            data={"node": "discovery", "duration_ms": 120},
            stage="discovery",
        )
        ev3 = EventPublishingService.record_event(
            run=self.run,
            event_type=EXECUTION_LOG,
            message="Discovery complete",
            stage="discovery",
        )

        self.assertEqual(ev1.sequence, 1)
        self.assertEqual(ev2.sequence, 2)
        self.assertEqual(ev3.sequence, 3)

        self.run.refresh_from_db()
        self.assertEqual(self.run.next_sequence, 4)

        # Unique sequence constraint verification
        self.assertEqual(self.run.events.count(), 3)
        self.assertEqual(list(self.run.events.values_list("sequence", flat=True)), [1, 2, 3])

    def test_record_batch_events_allocates_contiguous_sequences(self) -> None:
        batch_payload = [
            {"event_type": WORKFLOW_NODE_STARTED, "node": "structure", "stage": "analysis"},
            {"event_type": EXECUTION_LOG, "message": "Analyzing AST", "stage": "analysis"},
            {"event_type": WORKFLOW_NODE_COMPLETED, "node": "structure", "stage": "analysis"},
        ]

        events = EventPublishingService.record_events_batch(
            run=self.run,
            events_payload=batch_payload,
        )

        self.assertEqual(len(events), 3)
        self.assertEqual([e.sequence for e in events], [1, 2, 3])

        self.run.refresh_from_db()
        self.assertEqual(self.run.next_sequence, 4)

    def test_sensitive_data_redaction(self) -> None:
        data = {
            "api_key": "sk-proj-1234567890",
            "db_password": "supersecretpassword",
            "auth_token": "bearer eyJhbGciOi...",
            "nested": {
                "service_account_private_key": "-----BEGIN RSA PRIVATE KEY-----",
                "normal_field": "visible_value",
            },
            "clean_field": 42,
        }

        sanitized = sanitize_event_data(data)
        self.assertEqual(sanitized["api_key"], "[REDACTED]")
        self.assertEqual(sanitized["db_password"], "[REDACTED]")
        self.assertEqual(sanitized["auth_token"], "[REDACTED]")
        self.assertEqual(sanitized["nested"]["service_account_private_key"], "[REDACTED]")
        self.assertEqual(sanitized["nested"]["normal_field"], "visible_value")
        self.assertEqual(sanitized["clean_field"], 42)

    def test_payload_exceeding_max_bytes_raises_error(self) -> None:
        oversized = {f"k_{i}": "x" * 5000 for i in range(15)}  # 15 * 5000 = 75 KB
        with self.assertRaises(ValueError) as ctx:
            validate_event_payload(EXECUTION_LOG, oversized)
        self.assertIn("exceeds maximum allowable limit", str(ctx.exception))

    def test_legacy_event_type_normalization(self) -> None:
        self.assertEqual(normalize_event_type("created"), "run.created")
        self.assertEqual(normalize_event_type("started"), "run.started")
        self.assertEqual(normalize_event_type("completed"), "run.completed")
        self.assertEqual(normalize_event_type("failed"), "run.failed")
        self.assertEqual(normalize_event_type("cancelled"), "run.cancelled")
        self.assertEqual(normalize_event_type("workflow.node.started"), "workflow.node.started")

    @patch("apps.agent_runs.services.events.get_redis_connection")
    def test_redis_failure_does_not_abort_persistence(self, mock_get_redis: Any) -> None:
        mock_redis = mock_get_redis.return_value
        mock_redis.publish.side_effect = ConnectionError("Redis unreachable")

        # Recording event should succeed and commit to database
        ev = EventPublishingService.record_event(
            run=self.run,
            event_type=EXECUTION_LOG,
            message="Logging under Redis outage",
        )
        self.assertIsNotNone(ev.id)
        self.assertEqual(ev.sequence, 1)
        self.assertEqual(self.run.events.count(), 1)


class InternalEventsViewTests(TestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.user = make_user("runuser@example.com")
        self.run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.RUNNING,
        )
        self.internal_secret = "test-internal-service-secret-key-12345"

    def _headers(self) -> dict[str, str]:
        return {"HTTP_X_INTERNAL_SERVICE_KEY": self.internal_secret}

    def test_unauthenticated_request_rejected(self) -> None:
        url = f"/api/v1/internal/agent-runs/{self.run.id}/events/"
        response = self.client.post(url, {"event_type": "execution.log"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_post_single_event_success(self) -> None:
        with self.settings(INTERNAL_SERVICE_SECRET=self.internal_secret):
            url = f"/api/v1/internal/agent-runs/{self.run.id}/events/"
            payload = {
                "event_type": "workflow.node.started",
                "stage": "discovery",
                "node": "discovery",
                "data": {"repo_files": 42},
            }
            response = self.client.post(url, payload, format="json", **self._headers())
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            data = response.json()
            self.assertEqual(data["sequence"], 1)
            self.assertEqual(data["event_type"], "workflow.node.started")
            self.assertEqual(data["stage"], "discovery")
            self.assertEqual(data["node"], "discovery")

    def test_post_batch_events_success(self) -> None:
        with self.settings(INTERNAL_SERVICE_SECRET=self.internal_secret):
            url = f"/api/v1/internal/agent-runs/{self.run.id}/events/"
            payload = [
                {"event_type": "workflow.node.started", "stage": "discovery", "node": "discovery"},
                {"event_type": "workflow.node.completed", "stage": "discovery", "node": "discovery"},
            ]
            response = self.client.post(url, payload, format="json", **self._headers())
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            data = response.json()
            self.assertEqual(data["recorded"], 2)
            self.assertEqual(len(data["events"]), 2)
            self.assertEqual(data["events"][0]["sequence"], 1)
            self.assertEqual(data["events"][1]["sequence"], 2)
