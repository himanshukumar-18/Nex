"""
Tests — Agent Run Human Approval API (Step 13).

Covers:
- POST /api/v1/agent-runs/<id>/approve/
- Approval granted -> transition WAITING_APPROVAL -> RUNNING
- Approval rejected -> transition WAITING_APPROVAL -> CANCELLED
- Strict IDOR isolation (HTTP 404 for other user's runs)
- Authentication enforcement (HTTP 401 for unauthenticated)
- Status conflict (HTTP 409 if run is not waiting_approval)
- Validation errors (HTTP 400 if approved flag missing)
"""

from __future__ import annotations

import uuid
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.agent_runs.models import AgentRun, AgentRunEvent

User = get_user_model()


class AgentRunHumanApprovalAPITests(TestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.user_a = User.objects.create_user(
            email="dev_a@nex.dev",
            firebase_uid="fb_dev_a_uid",
        )
        self.user_b = User.objects.create_user(
            email="dev_b@nex.dev",
            firebase_uid="fb_dev_b_uid",
        )
        self.client.force_authenticate(user=self.user_a)

    def _create_run_in_status(self, user: User, run_status: str) -> AgentRun:
        return AgentRun.objects.create(
            user=user,
            command=AgentRun.Command.FIX,
            status=run_status,
            task_description="Fix critical null pointer in auth service",
        )

    @patch("apps.api.runtime_client.runtime_client.resume_execution")
    def test_approve_run_granted(self, mock_resume: object) -> None:
        run = self._create_run_in_status(self.user_a, AgentRun.Status.WAITING_APPROVAL)
        url = f"/api/v1/agent-runs/{run.id}/approve/"

        resp = self.client.post(url, data={"approved": True, "reason": "Approved by senior dev"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.RUNNING)
        self.assertTrue(run.events.filter(event_type="run.approval.granted").exists())

    @patch("apps.api.runtime_client.runtime_client.resume_execution")
    def test_approve_run_rejected(self, mock_resume: object) -> None:
        run = self._create_run_in_status(self.user_a, AgentRun.Status.WAITING_APPROVAL)
        url = f"/api/v1/agent-runs/{run.id}/approve/"

        resp = self.client.post(url, data={"approved": False, "reason": "Requires further tests"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.CANCELLED)
        self.assertIsNotNone(run.cancelled_at)
        self.assertEqual(run.error.get("code"), "approval_rejected")
        self.assertTrue(run.events.filter(event_type="run.approval.rejected").exists())

    def test_approve_idor_protection(self) -> None:
        run_b = self._create_run_in_status(self.user_b, AgentRun.Status.WAITING_APPROVAL)
        url = f"/api/v1/agent-runs/{run_b.id}/approve/"

        # User A attempts to approve User B's run
        resp = self.client.post(url, data={"approved": True}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_approve_unauthenticated_rejected(self) -> None:
        unauthed_client = APIClient()
        run = self._create_run_in_status(self.user_a, AgentRun.Status.WAITING_APPROVAL)
        url = f"/api/v1/agent-runs/{run.id}/approve/"

        resp = unauthed_client.post(url, data={"approved": True}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_approve_run_not_waiting_approval_conflict(self) -> None:
        # Queued run cannot be approved
        run = self._create_run_in_status(self.user_a, AgentRun.Status.QUEUED)
        url = f"/api/v1/agent-runs/{run.id}/approve/"

        resp = self.client.post(url, data={"approved": True}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(resp.data.get("error"), "invalid_status")

    def test_approve_validation_missing_approved_field(self) -> None:
        run = self._create_run_in_status(self.user_a, AgentRun.Status.WAITING_APPROVAL)
        url = f"/api/v1/agent-runs/{run.id}/approve/"

        resp = self.client.post(url, data={"reason": "Missing approved boolean"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
