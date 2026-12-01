"""NEX Agent Runs — Cancellation Propagation Tests (Phase 2).

Tests:
  - Cancelling an active run delivers cancellation signal to FastAPI runtime
  - When runtime is unreachable, Django still cancels the persistent record safely
"""

from __future__ import annotations

from unittest.mock import patch
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.agent_runs.models import AgentRun
from apps.api.runtime_client import AgentRuntimeUnavailableError


def make_user(email: str = "test@nex.dev") -> User:
    uid = f"uid_{email.split('@')[0].replace('.', '_')}"
    return User.objects.create_user(
        email=email,
        firebase_uid=uid,
        email_verified=True,
        is_active=True,
    )


@override_settings(INTERNAL_SERVICE_SECRET="test-secret-12345678901234567890")
class AgentRunCancellationPropagationTestCase(TestCase):
    def setUp(self) -> None:
        self.user = make_user("canceller@nex.dev")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    @patch("apps.api.runtime_client.runtime_client.cancel_execution")
    def test_cancel_active_run_signals_runtime(self, mock_cancel) -> None:
        mock_cancel.return_value = {
            "run_id": "00000000-0000-0000-0000-000000000003",
            "status": "cancellation_requested",
        }

        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.RUNNING,
        )
        url = f"/api/v1/agent-runs/{run.id}/cancel/"

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.CANCELLED)
        mock_cancel.assert_called_once()
        self.assertEqual(mock_cancel.call_args[0][0], str(run.id))

    @patch("apps.api.runtime_client.runtime_client.cancel_execution")
    def test_cancel_run_succeeds_even_if_runtime_is_down(self, mock_cancel) -> None:
        mock_cancel.side_effect = AgentRuntimeUnavailableError("Connection refused")

        run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.RUNNING,
        )
        url = f"/api/v1/agent-runs/{run.id}/cancel/"

        # Non-blocking: failure to reach runtime must NOT prevent Django cancellation
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.CANCELLED)
