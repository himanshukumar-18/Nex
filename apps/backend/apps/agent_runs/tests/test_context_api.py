"""
NEX Agent Runs — Context Upload & Internal Transport API Tests (Phase 4).

Tests:
  - Context upload for owned queued run
  - Rejection of unauthenticated context upload
  - IDOR protection (cannot upload context to other users' runs)
  - Rejection of upload when run is not in QUEUED status (409)
  - Path traversal rejection in file samples (e.g. "../secret.py")
  - Sensitive file pattern rejection (.env, id_rsa, etc.)
  - Per-file size limit enforcement (256 KB)
  - Internal endpoint retrieval with X-Internal-Service-Key
  - Internal endpoint rejection without internal key (401)
  - Automatic purging of file_samples on run completion
"""

from __future__ import annotations

from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.agent_runs.models import AgentRun, AgentRunContext
from apps.agent_runs.services import AgentRunLifecycleService


def make_user(email: str = "context_test@nex.dev") -> User:
    return User.objects.create_user(
        email=email,
        firebase_uid=f"uid_{email.split('@')[0]}",
        email_verified=True,
        is_active=True,
    )


class AgentRunContextAPITestCase(TestCase):
    def setUp(self) -> None:
        self.user = make_user("owner@nex.dev")
        self.other_user = make_user("other@nex.dev")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.run = AgentRun.objects.create(
            user=self.user,
            command=AgentRun.Command.INSPECT,
            status=AgentRun.Status.QUEUED,
            target_path="apps/backend",
        )

        self.valid_payload = {
            "target_path": "apps/backend",
            "git_branch": "development",
            "commit_sha": "a1b2c3d4e5f6",
            "is_dirty": False,
            "total_files": 12,
            "total_bytes": 10240,
            "file_inventory": ["apps/backend/manage.py", "apps/backend/config/wsgi.py"],
            "manifests": {"pyproject.toml": "[tool.poetry]\nname = 'nex'"},
            "file_samples": [
                {
                    "path": "apps/backend/manage.py",
                    "content": "import os\nimport sys\n",
                    "size": 21,
                    "language": "Python",
                    "is_truncated": False,
                }
            ],
            "stats": {"languages": ["Python"]},
        }

    def test_upload_context_success(self) -> None:
        url = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        response = self.client.post(url, self.valid_payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["status"], "uploaded")
        self.assertEqual(response.data["samples_count"], 1)

        ctx = AgentRunContext.objects.get(run=self.run)
        self.assertEqual(ctx.target_path, "apps/backend")
        self.assertEqual(ctx.commit_sha, "a1b2c3d4e5f6")
        self.assertEqual(len(ctx.file_samples), 1)

    def test_upload_context_unauthenticated_rejected(self) -> None:
        unauth_client = APIClient()
        url = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        response = unauth_client.post(url, self.valid_payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_upload_context_other_user_run_rejected(self) -> None:
        self.client.force_authenticate(user=self.other_user)
        url = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        response = self.client.post(url, self.valid_payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_upload_context_non_queued_run_conflict(self) -> None:
        self.run.status = AgentRun.Status.RUNNING
        self.run.save(update_fields=["status"])

        url = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        response = self.client.post(url, self.valid_payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["error"], "invalid_status")

    def test_upload_context_path_traversal_rejected(self) -> None:
        payload = dict(self.valid_payload)
        payload["file_samples"] = [
            {
                "path": "../secret.py",
                "content": "secret = 123",
                "size": 12,
            }
        ]
        url = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_upload_context_sensitive_file_rejected(self) -> None:
        payload = dict(self.valid_payload)
        payload["file_samples"] = [
            {
                "path": "apps/backend/.env",
                "content": "SECRET_KEY=bad",
                "size": 14,
            }
        ]
        url = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_upload_context_oversized_file_sample_rejected(self) -> None:
        payload = dict(self.valid_payload)
        oversized = "a" * (257 * 1024)  # 257 KB > 256 KB max
        payload["file_samples"] = [
            {
                "path": "apps/backend/big.txt",
                "content": oversized,
                "size": len(oversized),
            }
        ]
        url = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        response = self.client.post(url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(INTERNAL_SERVICE_SECRET="test-internal-secret-phase4-key-12345")
    def test_internal_context_endpoint_with_valid_key(self) -> None:
        # Upload context first
        url_upload = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        self.client.post(url_upload, self.valid_payload, format="json")

        # Query internal endpoint
        internal_client = APIClient()
        url_internal = reverse("api_v1:internal_agent_runs:run-internal-context", kwargs={"id": self.run.id})
        res = internal_client.get(
            url_internal,
            HTTP_X_INTERNAL_SERVICE_KEY="test-internal-secret-phase4-key-12345",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["commit_sha"], "a1b2c3d4e5f6")
        self.assertEqual(len(res.data["file_samples"]), 1)

    @override_settings(INTERNAL_SERVICE_SECRET="test-internal-secret-phase4-key-12345")
    def test_internal_context_endpoint_unauthorized_without_key(self) -> None:
        internal_client = APIClient()
        url_internal = reverse("api_v1:internal_agent_runs:run-internal-context", kwargs={"id": self.run.id})
        res = internal_client.get(url_internal)
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_context_samples_purged_on_run_completion(self) -> None:
        # Upload context
        url_upload = reverse("api_v1:agent_runs:agent-run-context-upload", kwargs={"id": self.run.id})
        self.client.post(url_upload, self.valid_payload, format="json")

        ctx = AgentRunContext.objects.get(run=self.run)
        self.assertEqual(len(ctx.file_samples), 1)

        # Transition run: QUEUED -> RUNNING -> COMPLETED
        AgentRunLifecycleService.transition_to(run=self.run, new_status="running")
        AgentRunLifecycleService.transition_to(
            run=self.run,
            new_status="completed",
            result={"status": "all_good"},
        )

        ctx.refresh_from_db()
        # file_samples purged upon reaching terminal state
        self.assertEqual(ctx.file_samples, [])
        # Summary metadata preserved
        self.assertEqual(ctx.total_files, 12)
        self.assertEqual(ctx.commit_sha, "a1b2c3d4e5f6")
