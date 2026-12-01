"""NEX Agent Runs — Internal Lifecycle API Tests (Phase 2).

Tests:
  - POST /api/v1/internal/agent-runs/{id}/lifecycle/
  - Authentication with X-Internal-Service-Key (primary and fallback)
  - Rejection of unauthenticated or bad key requests (401)
  - State transitions: queued -> running, running -> completed, running -> failed
  - Storage of result and error payloads
  - Invalid state transition rejection (409)
  - Event timeline recording
"""

from __future__ import annotations

import uuid
from typing import Any

from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.agent_runs.models import AgentRun, AgentRunEvent


def make_user(email: str = "test@nex.dev") -> User:
    uid = f"uid_{email.split('@')[0].replace('.', '_')}"
    return User.objects.create_user(
        email=email,
        firebase_uid=uid,
        email_verified=True,
        is_active=True,
    )


PRIMARY_SECRET = "test-primary-secret-12345678901234567890"
FALLBACK_SECRET = "test-fallback-secret-12345678901234567890"


@override_settings(
    INTERNAL_SERVICE_SECRET=PRIMARY_SECRET,
    INTERNAL_SERVICE_SECRET_FALLBACK=FALLBACK_SECRET,
)
class AgentRunInternalLifecycleApiTestCase(TestCase):
    def setUp(self) -> None:
        self.user = make_user("internal-test@nex.dev")
        self.client = APIClient()

    def _headers(self, key: str = PRIMARY_SECRET) -> dict[str, str]:
        return {"HTTP_X_INTERNAL_SERVICE_KEY": key}

    def test_unauthenticated_request_rejected(self) -> None:
        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.QUEUED,
        )
        url = f"/api/v1/internal/agent-runs/{run.id}/lifecycle/"
        response = self.client.post(url, {"status": "running"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_invalid_secret_key_rejected(self) -> None:
        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.QUEUED,
        )
        url = f"/api/v1/internal/agent-runs/{run.id}/lifecycle/"
        response = self.client.post(
            url,
            {"status": "running"},
            format="json",
            **self._headers("wrong-secret-key-00000000000000000000"),
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_fallback_secret_key_accepted(self) -> None:
        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.QUEUED,
        )
        url = f"/api/v1/internal/agent-runs/{run.id}/lifecycle/"
        response = self.client.post(
            url,
            {"status": "running"},
            format="json",
            **self._headers(FALLBACK_SECRET),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.RUNNING)

    def test_transition_queued_to_running(self) -> None:
        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.QUEUED,
        )
        url = f"/api/v1/internal/agent-runs/{run.id}/lifecycle/"
        response = self.client.post(
            url,
            {"status": "running", "metadata": {"worker_id": "worker-1"}},
            format="json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.RUNNING)
        self.assertIsNotNone(run.started_at)

        # Check event recorded
        event = run.events.filter(event_type=AgentRunEvent.EventType.STARTED).first()
        self.assertIsNotNone(event)
        self.assertEqual(event.metadata.get("worker_id"), "worker-1")

    def test_transition_running_to_completed_with_result(self) -> None:
        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.RUNNING,
        )
        url = f"/api/v1/internal/agent-runs/{run.id}/lifecycle/"
        result_payload = {
            "summary": "Inspection complete",
            "findings": [{"severity": "low", "file": "test.py"}],
        }
        response = self.client.post(
            url,
            {
                "status": "completed",
                "result": result_payload,
            },
            format="json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.COMPLETED)
        self.assertIsNotNone(run.completed_at)
        self.assertEqual(run.result, result_payload)

    def test_transition_running_to_failed_with_error(self) -> None:
        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.RUNNING,
        )
        url = f"/api/v1/internal/agent-runs/{run.id}/lifecycle/"
        error_payload = {
            "code": "timeout",
            "message": "Execution exceeded maximum allowed timeout",
        }
        response = self.client.post(
            url,
            {
                "status": "failed",
                "error": error_payload,
            },
            format="json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.FAILED)
        self.assertEqual(run.error, error_payload)

    def test_invalid_transition_returns_409(self) -> None:
        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.COMPLETED,
        )
        url = f"/api/v1/internal/agent-runs/{run.id}/lifecycle/"
        response = self.client.post(
            url,
            {"status": "running"},
            format="json",
            **self._headers(),
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["error"], "invalid_transition")

