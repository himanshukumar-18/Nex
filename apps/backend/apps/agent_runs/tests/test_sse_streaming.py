"""
NEX Agent Runs — Public Event APIs & Authenticated SSE Tests (Phase 5).

Tests historical events list, telemetry endpoint, single-use stream tickets,
and SSE event streaming with replay, terminal closure, and authentication.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.agent_runs.events import (
    LLM_USAGE,
    WORKFLOW_NODE_COMPLETED,
    WORKFLOW_NODE_STARTED,
)
from apps.agent_runs.models import AgentRun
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


class PublicEventAPIsTests(TestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.user = make_user("sse_user@example.com")
        self.other_user = make_user("other_user@example.com")
        self.client.force_authenticate(user=self.user)

        self.run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.RUNNING,
        )

        # Seed events
        self.ev1 = EventPublishingService.record_event(
            run=self.run,
            event_type=WORKFLOW_NODE_STARTED,
            stage="discovery",
            node="discover_repository",
            message="Discovering repo",
        )
        self.ev2 = EventPublishingService.record_event(
            run=self.run,
            event_type=WORKFLOW_NODE_COMPLETED,
            stage="discovery",
            node="discover_repository",
            data={"duration_ms": 150.0},
        )
        self.ev3 = EventPublishingService.record_event(
            run=self.run,
            event_type=LLM_USAGE,
            stage="architecture_analysis",
            data={
                "model": "gpt-4o",
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
            },
        )

    def test_list_events_unauthenticated_rejected(self) -> None:
        client = APIClient()
        url = f"/api/v1/agent-runs/{self.run.id}/events/"
        response = client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_list_events_idor_protection(self) -> None:
        client = APIClient()
        client.force_authenticate(user=self.other_user)
        url = f"/api/v1/agent-runs/{self.run.id}/events/"
        response = client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_events_success_with_filtering(self) -> None:
        url = f"/api/v1/agent-runs/{self.run.id}/events/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["latest_sequence"], 3)

        # Filter by after_sequence
        resp_after = self.client.get(f"{url}?after_sequence=2")
        self.assertEqual(resp_after.status_code, status.HTTP_200_OK)
        after_data = resp_after.json()
        self.assertEqual(after_data["total"], 1)
        self.assertEqual(after_data["events"][0]["sequence"], 3)

        # Filter by stage
        resp_stage = self.client.get(f"{url}?stage=discovery")
        self.assertEqual(resp_stage.status_code, status.HTTP_200_OK)
        stage_data = resp_stage.json()
        self.assertEqual(stage_data["total"], 2)

    def test_telemetry_endpoint(self) -> None:
        url = f"/api/v1/agent-runs/{self.run.id}/telemetry/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["run_id"], str(self.run.id))
        self.assertEqual(data["total_tokens"], 150)
        self.assertEqual(data["prompt_tokens"], 100)
        self.assertEqual(data["completion_tokens"], 50)
        self.assertIn("gpt-4o", data["models_used"])
        self.assertEqual(data["latest_sequence"], 3)

    def test_telemetry_idor_protection(self) -> None:
        client = APIClient()
        client.force_authenticate(user=self.other_user)
        url = f"/api/v1/agent-runs/{self.run.id}/telemetry/"
        response = client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_telemetry_unauthenticated_rejected(self) -> None:
        client = APIClient()
        url = f"/api/v1/agent-runs/{self.run.id}/telemetry/"
        response = client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_stream_ticket_creation(self) -> None:
        url = f"/api/v1/agent-runs/{self.run.id}/events/ticket/"
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertIn("ticket", data)
        self.assertEqual(data["expires_in"], 60)
        self.assertEqual(data["run_id"], str(self.run.id))

    def test_stream_ticket_idor_protection(self) -> None:
        client = APIClient()
        client.force_authenticate(user=self.other_user)
        url = f"/api/v1/agent-runs/{self.run.id}/events/ticket/"
        response = client.post(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_stream_ticket_unauthenticated_rejected(self) -> None:
        client = APIClient()
        url = f"/api/v1/agent-runs/{self.run.id}/events/ticket/"
        response = client.post(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class SSEStreamEndpointTests(TestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.user = make_user("stream_test@nex.dev")
        self.client.force_authenticate(user=self.user)

        self.run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.COMPLETED,
        )

        self.ev1 = EventPublishingService.record_event(
            run=self.run,
            event_type=WORKFLOW_NODE_STARTED,
            stage="discovery",
            node="discover_repository",
            message="Discovering repo",
        )
        self.ev2 = EventPublishingService.record_event(
            run=self.run,
            event_type=WORKFLOW_NODE_COMPLETED,
            stage="discovery",
            node="discover_repository",
            data={"duration_ms": 200.0},
        )

    def test_stream_without_auth_or_ticket_returns_401(self) -> None:
        client = APIClient()
        url = f"/api/v1/agent-runs/{self.run.id}/events/stream/"
        response = client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_stream_with_invalid_ticket_returns_401(self) -> None:
        client = APIClient()
        url = f"/api/v1/agent-runs/{self.run.id}/events/stream/?ticket=invalid-or-expired"
        response = client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_stream_with_valid_ticket_consumes_ticket_and_streams(self) -> None:
        ticket = EventPublishingService.create_stream_ticket(
            run_id=self.run.id, user_id=self.user.id
        )

        client = APIClient()
        url = f"/api/v1/agent-runs/{self.run.id}/events/stream/?ticket={ticket}"
        response = client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "text/event-stream")
        self.assertEqual(response["X-Accel-Buffering"], "no")

        # Collect streamed chunks
        content = b"".join(response.streaming_content).decode("utf-8")
        self.assertIn("event: workflow.node.started", content)
        self.assertIn("event: workflow.node.completed", content)
        self.assertIn("event: close", content)
        self.assertIn('"reason": "terminal_state"', content)

        # Ensure single-use ticket was consumed and cannot be reused
        resp_reuse = client.get(url)
        self.assertEqual(resp_reuse.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_stream_authenticated_bearer_with_last_event_id_header(self) -> None:
        url = f"/api/v1/agent-runs/{self.run.id}/events/stream/"
        # Client already saw sequence 1, starts replay from sequence 2
        response = self.client.get(url, HTTP_LAST_EVENT_ID="1")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        content = b"".join(response.streaming_content).decode("utf-8")
        # sequence 1 should NOT be in content
        self.assertNotIn("event: workflow.node.started", content)
        # sequence 2 SHOULD be in content
        self.assertIn("event: workflow.node.completed", content)
        self.assertIn("event: close", content)

    def test_stream_ticket_for_one_run_cannot_access_different_run(self) -> None:
        other_run = AgentRun.objects.create(
            user=self.user,
            command="inspect",
            status=AgentRun.Status.RUNNING,
        )
        ticket_for_first = EventPublishingService.create_stream_ticket(
            run_id=self.run.id, user_id=self.user.id
        )

        client = APIClient()
        url = f"/api/v1/agent-runs/{other_run.id}/events/stream/?ticket={ticket_for_first}"
        response = client.get(url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
