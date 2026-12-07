"""NEX Agent Runs — Dispatch API Tests (Phase 2).

Tests:
  - POST /api/v1/agent-runs/{id}/dispatch/
  - Dispatches QUEUED run to FastAPI execution coordinator
  - Rejects dispatch for non-QUEUED runs with 409 Conflict
  - Object-level IDOR protection (404 for other user's run)
  - Unauthenticated access rejection (401)
  - Runtime service unavailable handling (503)
  - Auto-dispatch flag during run creation
"""

from __future__ import annotations

import uuid
from typing import Any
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


def make_run(user: User, command: str = "inspect", status_val: str = "queued", **kwargs: Any) -> AgentRun:
    return AgentRun.objects.create(
        user=user,
        command=command,
        status=status_val,
        task_description="Test run task",
        **kwargs,
    )


@override_settings(INTERNAL_SERVICE_SECRET="test-secret-key-12345678901234567890")
class AgentRunDispatchApiTestCase(TestCase):
    def setUp(self) -> None:
        self.user = make_user("developer@nex.dev")
        self.other_user = make_user("other@nex.dev")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    @patch("apps.api.runtime_client.runtime_client.dispatch_execution")
    def test_dispatch_queued_run_success(self, mock_dispatch) -> None:
        mock_dispatch.return_value = {
            "run_id": "00000000-0000-0000-0000-000000000001",
            "status": "accepted",
            "attempt_id": "att-123",
            "command": "inspect",
            "message": "Execution started.",
        }

        run = make_run(self.user, command="inspect", status_val=AgentRun.Status.QUEUED)
        url = f"/api/v1/agent-runs/{run.id}/dispatch/"

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data["status"], "accepted")
        mock_dispatch.assert_called_once()

    @patch("apps.api.runtime_client.runtime_client.dispatch_execution")
    def test_dispatch_non_queued_run_returns_409(self, mock_dispatch) -> None:
        run = make_run(self.user, command="inspect", status_val=AgentRun.Status.RUNNING)
        url = f"/api/v1/agent-runs/{run.id}/dispatch/"

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["error"], "cannot_dispatch")
        mock_dispatch.assert_not_called()

    @patch("apps.api.runtime_client.runtime_client.dispatch_execution")
    def test_dispatch_other_user_run_returns_404(self, mock_dispatch) -> None:
        other_run = make_run(self.other_user, command="inspect", status_val=AgentRun.Status.QUEUED)
        url = f"/api/v1/agent-runs/{other_run.id}/dispatch/"

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_dispatch.assert_not_called()

    def test_dispatch_unauthenticated_returns_401(self) -> None:
        unauth_client = APIClient()
        run = make_run(self.user, command="inspect", status_val=AgentRun.Status.QUEUED)
        url = f"/api/v1/agent-runs/{run.id}/dispatch/"

        response = unauth_client.post(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @patch("apps.api.runtime_client.runtime_client.dispatch_execution")
    def test_dispatch_runtime_unavailable_returns_503(self, mock_dispatch) -> None:
        mock_dispatch.side_effect = AgentRuntimeUnavailableError("Runtime service down")

        run = make_run(self.user, command="inspect", status_val=AgentRun.Status.QUEUED)
        url = f"/api/v1/agent-runs/{run.id}/dispatch/"

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["error"], "runtime_unavailable")

    @patch("apps.api.runtime_client.runtime_client.dispatch_execution")
    def test_create_run_with_auto_dispatch(self, mock_dispatch) -> None:
        mock_dispatch.return_value = {
            "run_id": "00000000-0000-0000-0000-000000000002",
            "status": "accepted",
        }

        url = "/api/v1/agent-runs/"
        payload = {
            "command": "inspect",
            "task_description": "Auto-dispatch inspection",
            "auto_dispatch": True,
        }

        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_dispatch.assert_called_once()
        dispatched_cfg = mock_dispatch.call_args.kwargs["config"]
        self.assertEqual(dispatched_cfg["_nex_user_id"], str(self.user.id))

    @patch("apps.api.runtime_client.runtime_client.dispatch_execution")
    def test_create_run_rejects_reserved_nex_config_keys(self, mock_dispatch) -> None:
        url = "/api/v1/agent-runs/"
        payload = {
            "command": "test",
            "config": {"_nex_user_id": str(self.other_user.id)},
        }
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_dispatch.assert_not_called()

