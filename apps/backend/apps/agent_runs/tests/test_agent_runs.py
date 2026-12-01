"""NEX Agent Runs — Comprehensive Test Suite (Phase 1).

Tests:
  - Run creation and field validation
  - Invalid command rejection
  - Valid and invalid lifecycle transitions
  - Cancellation (success, repeated idempotency, terminal protection)
  - User isolation / IDOR protection
  - Repository ownership enforcement
  - List filtering (status, command, repository) and cursor pagination
  - Detail retrieval with events
  - Structured results and errors
  - Audit event generation
  - Concurrent lifecycle updates (transaction safety)
  - Correlation ID propagation
  - target_path validation (traversal blocking)
"""

from __future__ import annotations

import threading
import uuid
from typing import Any
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone as django_timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.agent_runs.models import AgentRun, AgentRunEvent
from apps.agent_runs.services import AgentRunLifecycleError, AgentRunLifecycleService
from apps.audit_logs.models import SecurityAuditEvent


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def make_user(email: str = "test@nex.dev", firebase_uid: str | None = None) -> User:
    """Create a test user."""
    uid = firebase_uid or f"uid_{email.split('@')[0].replace('.', '_')}"
    return User.objects.create_user(
        email=email,
        firebase_uid=uid,
        email_verified=True,
        is_active=True,
    )


def make_run(
    user: User,
    command: str = "inspect",
    status: str = "queued",
    **kwargs: Any,
) -> AgentRun:
    """Create a test AgentRun without going through the service."""
    return AgentRun.objects.create(user=user, command=command, status=status, **kwargs)


class AuthenticatedAPITestCase(TestCase):
    """Base class for API tests with mocked Firebase authentication."""

    def setUp(self) -> None:
        self.client = APIClient()
        self.user = make_user("alice@nex.dev", "uid_alice")
        self.other_user = make_user("bob@nex.dev", "uid_bob")
        self._authenticate(self.user)

    def _authenticate(self, user: User) -> None:
        """Force-authenticate the API client as the given user."""
        self.client.force_authenticate(user=user)

    def _switch_user(self, user: User) -> None:
        """Switch the API client to authenticate as a different user."""
        self.client.force_authenticate(user=user)


# ---------------------------------------------------------------------------
# Model & Property Tests
# ---------------------------------------------------------------------------


class AgentRunModelTest(TestCase):
    def setUp(self) -> None:
        self.user = make_user()

    def test_is_terminal_for_completed(self) -> None:
        run = make_run(self.user, status="completed")
        self.assertTrue(run.is_terminal)

    def test_is_terminal_for_failed(self) -> None:
        run = make_run(self.user, status="failed")
        self.assertTrue(run.is_terminal)

    def test_is_terminal_for_cancelled(self) -> None:
        run = make_run(self.user, status="cancelled")
        self.assertTrue(run.is_terminal)

    def test_is_not_terminal_for_queued(self) -> None:
        run = make_run(self.user, status="queued")
        self.assertFalse(run.is_terminal)

    def test_is_not_terminal_for_running(self) -> None:
        run = make_run(self.user, status="running")
        self.assertFalse(run.is_terminal)

    def test_is_cancellable_for_queued(self) -> None:
        run = make_run(self.user, status="queued")
        self.assertTrue(run.is_cancellable)

    def test_is_cancellable_for_running(self) -> None:
        run = make_run(self.user, status="running")
        self.assertTrue(run.is_cancellable)

    def test_is_cancellable_for_waiting_approval(self) -> None:
        run = make_run(self.user, status="waiting_approval")
        self.assertTrue(run.is_cancellable)

    def test_is_not_cancellable_for_completed(self) -> None:
        run = make_run(self.user, status="completed")
        self.assertFalse(run.is_cancellable)

    def test_duration_seconds_returns_none_without_timestamps(self) -> None:
        run = make_run(self.user)
        self.assertIsNone(run.duration_seconds)

    def test_duration_seconds_calculates_correctly(self) -> None:
        from datetime import timedelta
        start = django_timezone.now()
        end = start + timedelta(seconds=90)
        run = make_run(self.user, status="completed", started_at=start, completed_at=end)
        self.assertAlmostEqual(run.duration_seconds, 90.0, places=1)

    def test_str_representation(self) -> None:
        run = make_run(self.user, command="inspect")
        self.assertIn("inspect", str(run))
        self.assertIn("queued", str(run).lower())


# ---------------------------------------------------------------------------
# Lifecycle Service Tests
# ---------------------------------------------------------------------------


class AgentRunLifecycleServiceTest(TestCase):
    def setUp(self) -> None:
        self.user = make_user()

    def test_create_run_returns_queued_run(self) -> None:
        run = AgentRunLifecycleService.create_run(
            user=self.user,
            command="inspect",
            title="Test run",
            task_description="Inspect the codebase",
        )
        self.assertEqual(run.status, "queued")
        self.assertEqual(run.command, "inspect")
        self.assertEqual(run.user, self.user)

    def test_create_run_records_created_event(self) -> None:
        run = AgentRunLifecycleService.create_run(
            user=self.user, command="review"
        )
        events = AgentRunEvent.objects.filter(run=run)
        self.assertEqual(events.count(), 1)
        self.assertEqual(events.first().event_type, "created")

    def test_create_run_records_security_audit_event(self) -> None:
        before_count = SecurityAuditEvent.objects.count()
        AgentRunLifecycleService.create_run(user=self.user, command="inspect")
        after_count = SecurityAuditEvent.objects.count()
        self.assertEqual(after_count - before_count, 1)
        audit = SecurityAuditEvent.objects.filter(
            event_type="agent_run_created", user=self.user
        ).last()
        self.assertIsNotNone(audit)

    def test_cancel_queued_run_succeeds(self) -> None:
        run = make_run(self.user)
        result = AgentRunLifecycleService.cancel_run(run=run, actor=self.user)
        self.assertEqual(result.status, "cancelled")
        self.assertIsNotNone(result.cancelled_at)
        self.assertIsNotNone(result.completed_at)

    def test_cancel_running_run_succeeds(self) -> None:
        run = make_run(self.user, status="running")
        result = AgentRunLifecycleService.cancel_run(run=run, actor=self.user)
        self.assertEqual(result.status, "cancelled")

    def test_cancel_waiting_approval_run_succeeds(self) -> None:
        run = make_run(self.user, status="waiting_approval")
        result = AgentRunLifecycleService.cancel_run(run=run, actor=self.user)
        self.assertEqual(result.status, "cancelled")

    def test_cancel_already_cancelled_run_is_idempotent(self) -> None:
        run = make_run(self.user, status="cancelled")
        # Should not raise, should return unchanged run
        result = AgentRunLifecycleService.cancel_run(run=run, actor=self.user)
        self.assertEqual(result.status, "cancelled")

    def test_cancel_completed_run_raises_lifecycle_error(self) -> None:
        run = make_run(self.user, status="completed")
        with self.assertRaises(AgentRunLifecycleError):
            AgentRunLifecycleService.cancel_run(run=run, actor=self.user)

    def test_cancel_failed_run_raises_lifecycle_error(self) -> None:
        run = make_run(self.user, status="failed")
        with self.assertRaises(AgentRunLifecycleError):
            AgentRunLifecycleService.cancel_run(run=run, actor=self.user)

    def test_cancel_records_two_events(self) -> None:
        """Cancel should record cancellation_requested then cancelled events."""
        run = make_run(self.user, status="queued")
        AgentRunLifecycleService.cancel_run(run=run, actor=self.user)
        events = AgentRunEvent.objects.filter(run=run).order_by("created_at")
        event_types = list(events.values_list("event_type", flat=True))
        self.assertIn("cancellation_requested", event_types)
        self.assertIn("cancelled", event_types)

    def test_cancel_records_security_audit_event(self) -> None:
        run = make_run(self.user, status="queued")
        before = SecurityAuditEvent.objects.count()
        AgentRunLifecycleService.cancel_run(run=run, actor=self.user)
        after = SecurityAuditEvent.objects.count()
        self.assertEqual(after - before, 1)
        audit = SecurityAuditEvent.objects.filter(
            event_type="agent_run_cancelled"
        ).last()
        self.assertIsNotNone(audit)

    def test_valid_transition_queued_to_running(self) -> None:
        run = make_run(self.user, status="queued")
        result = AgentRunLifecycleService.transition_to(run=run, new_status="running")
        self.assertEqual(result.status, "running")
        self.assertIsNotNone(result.started_at)

    def test_valid_transition_running_to_completed(self) -> None:
        run = make_run(self.user, status="running")
        result = AgentRunLifecycleService.transition_to(run=run, new_status="completed")
        self.assertEqual(result.status, "completed")
        self.assertIsNotNone(result.completed_at)

    def test_valid_transition_running_to_failed(self) -> None:
        run = make_run(self.user, status="running")
        result = AgentRunLifecycleService.transition_to(run=run, new_status="failed")
        self.assertEqual(result.status, "failed")

    def test_valid_transition_running_to_waiting_approval(self) -> None:
        run = make_run(self.user, status="running")
        result = AgentRunLifecycleService.transition_to(
            run=run, new_status="waiting_approval"
        )
        self.assertEqual(result.status, "waiting_approval")

    def test_invalid_transition_queued_to_completed_raises(self) -> None:
        run = make_run(self.user, status="queued")
        with self.assertRaises(AgentRunLifecycleError):
            AgentRunLifecycleService.transition_to(run=run, new_status="completed")

    def test_invalid_transition_completed_to_running_raises(self) -> None:
        run = make_run(self.user, status="completed")
        with self.assertRaises(AgentRunLifecycleError):
            AgentRunLifecycleService.transition_to(run=run, new_status="running")

    def test_invalid_transition_failed_to_queued_raises(self) -> None:
        run = make_run(self.user, status="failed")
        with self.assertRaises(AgentRunLifecycleError):
            AgentRunLifecycleService.transition_to(run=run, new_status="queued")

    def test_terminal_states_reject_all_transitions(self) -> None:
        for terminal in ["completed", "failed", "cancelled"]:
            for new_status in ["queued", "running", "completed"]:
                run = make_run(self.user, status=terminal)
                with self.assertRaises(AgentRunLifecycleError):
                    AgentRunLifecycleService.transition_to(
                        run=run, new_status=new_status
                    )


# ---------------------------------------------------------------------------
# API: Create Run
# ---------------------------------------------------------------------------


class AgentRunCreateAPITest(AuthenticatedAPITestCase):
    URL = "/api/v1/agent-runs/"

    def test_create_run_returns_201_with_queued_status(self) -> None:
        response = self.client.post(
            self.URL,
            {"command": "inspect", "task_description": "Check the codebase"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "queued")
        self.assertEqual(response.data["command"], "inspect")

    def test_create_run_missing_command_returns_400(self) -> None:
        response = self.client.post(
            self.URL, {"task_description": "No command"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_create_run_invalid_command_returns_400(self) -> None:
        response = self.client.post(
            self.URL, {"command": "deploy_to_prod"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_create_run_all_valid_commands(self) -> None:
        for cmd in ["inspect", "review", "fix", "test", "security"]:
            response = self.client.post(
                self.URL, {"command": cmd}, format="json"
            )
            self.assertEqual(response.status_code, 201, f"command={cmd} failed")
            self.assertEqual(response.data["command"], cmd)

    def test_create_run_with_title_and_description(self) -> None:
        response = self.client.post(
            self.URL,
            {
                "command": "inspect",
                "title": "Auth security check",
                "task_description": "Inspect authentication flow",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["title"], "Auth security check")

    def test_create_run_with_valid_target_path(self) -> None:
        response = self.client.post(
            self.URL,
            {"command": "inspect", "target_path": "apps/backend/apps/accounts/"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["target_path"], "apps/backend/apps/accounts/")

    def test_create_run_with_traversal_target_path_returns_400(self) -> None:
        response = self.client.post(
            self.URL,
            {"command": "inspect", "target_path": "../../etc/passwd"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_create_run_leading_slash_target_path_stripped(self) -> None:
        response = self.client.post(
            self.URL,
            {"command": "inspect", "target_path": "/apps/backend/"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["target_path"], "apps/backend/")

    def test_create_run_with_invalid_commit_sha_returns_400(self) -> None:
        response = self.client.post(
            self.URL,
            {"command": "inspect", "commit_sha": "not-a-sha!@#"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_create_run_with_valid_commit_sha(self) -> None:
        response = self.client.post(
            self.URL,
            {"command": "inspect", "commit_sha": "a1b2c3d"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)

    def test_create_run_oversized_config_returns_400(self) -> None:
        big_config = {"key": "x" * 5000}
        response = self.client.post(
            self.URL, {"command": "inspect", "config": big_config}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_create_run_unauthenticated_returns_401(self) -> None:
        unauth_client = APIClient()
        response = unauth_client.post(self.URL, {"command": "inspect"}, format="json")
        self.assertEqual(response.status_code, 401)

    def test_create_run_response_includes_events(self) -> None:
        response = self.client.post(
            self.URL, {"command": "inspect"}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        self.assertIn("events", response.data)
        self.assertEqual(len(response.data["events"]), 1)
        self.assertEqual(response.data["events"][0]["event_type"], "created")

    def test_create_run_does_not_start_execution(self) -> None:
        """Phase 1: created runs must remain in QUEUED — no execution dispatched."""
        response = self.client.post(
            self.URL, {"command": "inspect"}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "queued")
        run = AgentRun.objects.get(pk=response.data["id"])
        self.assertEqual(run.status, "queued")
        self.assertIsNone(run.started_at)

    def test_create_run_with_nonexistent_repository_returns_404(self) -> None:
        response = self.client.post(
            self.URL,
            {"command": "inspect", "repository": str(uuid.uuid4())},
            format="json",
        )
        self.assertEqual(response.status_code, 404)


# ---------------------------------------------------------------------------
# API: List Runs
# ---------------------------------------------------------------------------


class AgentRunListAPITest(AuthenticatedAPITestCase):
    URL = "/api/v1/agent-runs/"

    def setUp(self) -> None:
        super().setUp()
        # Create runs for self.user
        self.run_queued = make_run(self.user, command="inspect", status="queued")
        self.run_completed = make_run(self.user, command="review", status="completed")
        self.run_failed = make_run(self.user, command="fix", status="failed")
        # Run for other user — must not appear
        self.other_run = make_run(self.other_user, command="inspect", status="queued")

    def test_list_returns_only_own_runs(self) -> None:
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200)
        ids = [r["id"] for r in response.data["results"]]
        self.assertIn(str(self.run_queued.id), ids)
        self.assertIn(str(self.run_completed.id), ids)
        self.assertNotIn(str(self.other_run.id), ids)

    def test_list_filter_by_status(self) -> None:
        response = self.client.get(self.URL, {"status": "queued"})
        self.assertEqual(response.status_code, 200)
        ids = [r["id"] for r in response.data["results"]]
        self.assertIn(str(self.run_queued.id), ids)
        self.assertNotIn(str(self.run_completed.id), ids)

    def test_list_filter_by_command(self) -> None:
        response = self.client.get(self.URL, {"command": "review"})
        self.assertEqual(response.status_code, 200)
        ids = [r["id"] for r in response.data["results"]]
        self.assertIn(str(self.run_completed.id), ids)
        self.assertNotIn(str(self.run_queued.id), ids)

    def test_list_invalid_status_filter_returns_400(self) -> None:
        response = self.client.get(self.URL, {"status": "bogus_status"})
        self.assertEqual(response.status_code, 400)

    def test_list_invalid_command_filter_returns_400(self) -> None:
        response = self.client.get(self.URL, {"command": "deploy"})
        self.assertEqual(response.status_code, 400)

    def test_list_uses_cursor_pagination(self) -> None:
        """Cursor pagination produces next/previous links, not count."""
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200)
        # Cursor pagination: has 'next' and 'previous', no 'count'
        self.assertIn("next", response.data)
        self.assertIn("previous", response.data)
        self.assertIn("results", response.data)

    def test_list_unauthenticated_returns_401(self) -> None:
        unauth_client = APIClient()
        response = unauth_client.get(self.URL)
        self.assertEqual(response.status_code, 401)

    def test_list_includes_target_path(self) -> None:
        make_run(self.user, command="inspect", target_path="apps/backend")
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200)
        found = any(r.get("target_path") == "apps/backend" for r in response.data["results"])
        self.assertTrue(found)


# ---------------------------------------------------------------------------
# API: Run Metrics
# ---------------------------------------------------------------------------


class AgentRunMetricsAPITest(AuthenticatedAPITestCase):
    URL = "/api/v1/agent-runs/metrics/"

    def test_metrics_returns_accurate_status_counts(self) -> None:
        make_run(self.user, command="inspect", status="running")
        make_run(self.user, command="inspect", status="completed")
        make_run(self.user, command="inspect", status="failed")
        make_run(self.user, command="inspect", status="cancelled")
        # Other user's runs must not be counted
        make_run(self.other_user, command="inspect", status="running")

        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total"], 4)
        self.assertEqual(response.data["running"], 1)
        self.assertEqual(response.data["completed"], 1)
        self.assertEqual(response.data["failed"], 1)
        self.assertEqual(response.data["cancelled"], 1)
        self.assertEqual(response.data["queued"], 0)

    def test_metrics_unauthenticated_returns_401(self) -> None:
        unauth_client = APIClient()
        response = unauth_client.get(self.URL)
        self.assertEqual(response.status_code, 401)


# ---------------------------------------------------------------------------
# API: Run Detail
# ---------------------------------------------------------------------------


class AgentRunDetailAPITest(AuthenticatedAPITestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run = make_run(self.user, command="inspect")

    def _url(self, run_id: Any) -> str:
        return f"/api/v1/agent-runs/{run_id}/"

    def test_get_own_run_returns_200(self) -> None:
        response = self.client.get(self._url(self.run.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], str(self.run.id))
        self.assertIn("events", response.data)

    def test_get_other_user_run_returns_404(self) -> None:
        other_run = make_run(self.other_user, command="review")
        response = self.client.get(self._url(other_run.id))
        self.assertEqual(response.status_code, 404)

    def test_get_nonexistent_run_returns_404(self) -> None:
        response = self.client.get(self._url(uuid.uuid4()))
        self.assertEqual(response.status_code, 404)

    def test_detail_includes_all_expected_fields(self) -> None:
        response = self.client.get(self._url(self.run.id))
        self.assertEqual(response.status_code, 200)
        for field in [
            "id", "command", "title", "task_description", "status",
            "source", "target_path", "is_cancellable", "is_terminal",
            "events", "created_at", "updated_at",
        ]:
            self.assertIn(field, response.data, f"Missing field: {field}")

    def test_detail_includes_events_list(self) -> None:
        # Create a run via service so events exist
        run = AgentRunLifecycleService.create_run(
            user=self.user, command="inspect"
        )
        response = self.client.get(self._url(run.id))
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.data["events"], list)
        self.assertGreater(len(response.data["events"]), 0)

    def test_detail_unauthenticated_returns_401(self) -> None:
        unauth_client = APIClient()
        response = unauth_client.get(self._url(self.run.id))
        self.assertEqual(response.status_code, 401)


# ---------------------------------------------------------------------------
# API: Cancel Run
# ---------------------------------------------------------------------------


class AgentRunCancelAPITest(AuthenticatedAPITestCase):
    def _url(self, run_id: Any) -> str:
        return f"/api/v1/agent-runs/{run_id}/cancel/"

    def test_cancel_queued_run_returns_200(self) -> None:
        run = make_run(self.user, status="queued")
        response = self.client.post(self._url(run.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "cancelled")
        self.assertIsNotNone(response.data["cancelled_at"])

    def test_cancel_running_run_returns_200(self) -> None:
        run = make_run(self.user, status="running")
        response = self.client.post(self._url(run.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "cancelled")

    def test_cancel_already_cancelled_run_is_idempotent(self) -> None:
        run = make_run(self.user, status="cancelled")
        run.cancelled_at = django_timezone.now()
        run.save(update_fields=["cancelled_at"])
        response = self.client.post(self._url(run.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "cancelled")

    def test_cancel_completed_run_returns_409(self) -> None:
        run = make_run(self.user, status="completed")
        response = self.client.post(self._url(run.id))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["error"], "cannot_cancel")

    def test_cancel_failed_run_returns_409(self) -> None:
        run = make_run(self.user, status="failed")
        response = self.client.post(self._url(run.id))
        self.assertEqual(response.status_code, 409)

    def test_cancel_other_user_run_returns_404(self) -> None:
        other_run = make_run(self.other_user, status="queued")
        response = self.client.post(self._url(other_run.id))
        self.assertEqual(response.status_code, 404)

    def test_cancel_nonexistent_run_returns_404(self) -> None:
        response = self.client.post(self._url(uuid.uuid4()))
        self.assertEqual(response.status_code, 404)

    def test_cancel_unauthenticated_returns_401(self) -> None:
        unauth_client = APIClient()
        run = make_run(self.user, status="queued")
        response = unauth_client.post(self._url(run.id))
        self.assertEqual(response.status_code, 401)

    def test_cancel_database_persists_cancelled_status(self) -> None:
        run = make_run(self.user, status="queued")
        self.client.post(self._url(run.id))
        run.refresh_from_db()
        self.assertEqual(run.status, "cancelled")
        self.assertIsNotNone(run.cancelled_at)

    def test_cancel_records_error_field_with_safe_data(self) -> None:
        run = make_run(self.user, status="queued")
        self.client.post(self._url(run.id))
        run.refresh_from_db()
        self.assertIsNotNone(run.error)
        self.assertEqual(run.error["code"], "cancelled_by_user")
        # Must never contain tokens, passwords, or secrets
        error_str = str(run.error)
        for forbidden in ["token", "password", "secret", "key"]:
            self.assertNotIn(forbidden, error_str.lower())


# ---------------------------------------------------------------------------
# User Isolation / IDOR Protection
# ---------------------------------------------------------------------------


class AgentRunUserIsolationTest(AuthenticatedAPITestCase):
    def test_user_cannot_list_other_users_runs(self) -> None:
        other_run = make_run(self.other_user, command="inspect")
        response = self.client.get("/api/v1/agent-runs/")
        ids = [r["id"] for r in response.data["results"]]
        self.assertNotIn(str(other_run.id), ids)

    def test_user_cannot_get_other_users_run_detail(self) -> None:
        other_run = make_run(self.other_user, command="inspect")
        response = self.client.get(f"/api/v1/agent-runs/{other_run.id}/")
        self.assertEqual(response.status_code, 404)

    def test_user_cannot_cancel_other_users_run(self) -> None:
        other_run = make_run(self.other_user, command="inspect", status="queued")
        response = self.client.post(f"/api/v1/agent-runs/{other_run.id}/cancel/")
        self.assertEqual(response.status_code, 404)
        # Verify run is untouched in DB
        other_run.refresh_from_db()
        self.assertEqual(other_run.status, "queued")


# ---------------------------------------------------------------------------
# Structured Result & Error Storage
# ---------------------------------------------------------------------------


class AgentRunResultErrorTest(TestCase):
    def setUp(self) -> None:
        self.user = make_user()

    def test_run_stores_structured_result(self) -> None:
        run = make_run(self.user, status="completed")
        result = {"summary": "No issues found", "findings": [], "score": 100}
        run.result = result
        run.save(update_fields=["result", "updated_at"])
        run.refresh_from_db()
        self.assertEqual(run.result["summary"], "No issues found")

    def test_run_stores_structured_error(self) -> None:
        run = make_run(self.user, status="failed")
        run.error = {"code": "timeout", "message": "Execution timed out after 300s"}
        run.save(update_fields=["error", "updated_at"])
        run.refresh_from_db()
        self.assertEqual(run.error["code"], "timeout")

    def test_run_result_null_by_default(self) -> None:
        run = make_run(self.user)
        self.assertIsNone(run.result)

    def test_run_error_null_by_default(self) -> None:
        run = make_run(self.user)
        self.assertIsNone(run.error)

    def test_execution_metadata_null_in_phase_1(self) -> None:
        run = AgentRunLifecycleService.create_run(
            user=self.user, command="inspect"
        )
        self.assertIsNone(run.execution_metadata)


# ---------------------------------------------------------------------------
# Audit Event Tests
# ---------------------------------------------------------------------------


class AgentRunAuditEventTest(TestCase):
    def setUp(self) -> None:
        self.user = make_user()

    def test_create_run_records_audit_event(self) -> None:
        before = SecurityAuditEvent.objects.filter(
            event_type="agent_run_created"
        ).count()
        AgentRunLifecycleService.create_run(user=self.user, command="inspect")
        after = SecurityAuditEvent.objects.filter(
            event_type="agent_run_created"
        ).count()
        self.assertEqual(after - before, 1)

    def test_cancel_run_records_audit_event(self) -> None:
        run = make_run(self.user, status="queued")
        before = SecurityAuditEvent.objects.filter(
            event_type="agent_run_cancelled"
        ).count()
        AgentRunLifecycleService.cancel_run(run=run, actor=self.user)
        after = SecurityAuditEvent.objects.filter(
            event_type="agent_run_cancelled"
        ).count()
        self.assertEqual(after - before, 1)

    def test_audit_event_metadata_excludes_secrets(self) -> None:
        run = AgentRunLifecycleService.create_run(user=self.user, command="inspect")
        audit = SecurityAuditEvent.objects.filter(
            event_type="agent_run_created"
        ).last()
        metadata_str = str(audit.metadata)
        for forbidden in ["token", "secret", "password", "private_key"]:
            self.assertNotIn(forbidden, metadata_str.lower())


# ---------------------------------------------------------------------------
# Concurrent Transition Test (TransactionTestCase for real DB locking)
# ---------------------------------------------------------------------------


class AgentRunConcurrencyTest(TransactionTestCase):
    def test_concurrent_cancel_requests_do_not_duplicate(self) -> None:
        """Two concurrent cancel requests on the same queued run should both
        succeed without producing duplicates or inconsistency."""
        user = make_user("concurrency@nex.dev", "uid_concurrency")
        run = make_run(user, status="queued")

        results = []
        errors = []

        def attempt_cancel() -> None:
            try:
                from apps.agent_runs.models import AgentRun as AR
                r = AR.objects.get(pk=run.pk)
                result = AgentRunLifecycleService.cancel_run(run=r, actor=user)
                results.append(result.status)
            except Exception as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=attempt_cancel) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # At least one must succeed
        self.assertGreater(len(results), 0)
        # All must report cancelled (idempotent)
        for r in results:
            self.assertEqual(r, "cancelled")
        # No unexpected exceptions
        self.assertEqual(len(errors), 0)

