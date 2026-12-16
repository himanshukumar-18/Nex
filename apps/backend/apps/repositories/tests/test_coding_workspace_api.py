"""Django Internal Coding Workspace Authorization & Operation Audit Tests (Step 18.5)."""

from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from apps.agent_runs.models import AgentRun
from apps.audit_logs.models import SecurityAuditEvent
from apps.repositories.models import GitHubInstallation, Repository

User = get_user_model()

TEST_INTERNAL_SECRET = "test-internal-service-secret-185"


class CodingWorkspaceBackendSecurityTests(APITestCase):
    def setUp(self) -> None:
        self.user_a = User.objects.create_user(
            firebase_uid="fb-cw-a",
            email="cw-a@example.com",
            role="developer",
        )
        self.user_b = User.objects.create_user(
            firebase_uid="fb-cw-b",
            email="cw-b@example.com",
            role="developer",
        )
        self.inst_a = GitHubInstallation.objects.create(
            user=self.user_a,
            installation_id=810001,
            account_login="alice",
        )
        self.inst_b = GitHubInstallation.objects.create(
            user=self.user_b,
            installation_id=810002,
            account_login="bob",
        )
        self.repo_a = Repository.objects.create(
            installation=self.inst_a,
            owner=self.user_a,
            github_repo_id=950001,
            full_name="alice/core",
            name="core",
            owner_login="alice",
            default_branch="main",
            html_url="https://github.com/alice/core",
            clone_url="https://github.com/alice/core.git",
        )
        self.repo_b = Repository.objects.create(
            installation=self.inst_b,
            owner=self.user_b,
            github_repo_id=950002,
            full_name="bob/other",
            name="other",
            owner_login="bob",
            default_branch="main",
            html_url="https://github.com/bob/other",
            clone_url="https://github.com/bob/other.git",
        )
        self.run_a = AgentRun.objects.create(
            user=self.user_a,
            repository=self.repo_a,
            command=AgentRun.Command.CODING,
            commit_sha="deadbeef1234",
            task_description="Update helper safely",
        )

    @override_settings(INTERNAL_SERVICE_SECRET=TEST_INTERNAL_SECRET)
    def test_workspace_authorize_allows_owner_and_rejects_cross_tenant_or_stale_revision(self) -> None:
        url = "/api/v1/internal/repositories/workspace/authorize/"

        # Unauthenticated internal endpoint blocked
        no_key = self.client.post(url, data={}, format="json")
        self.assertEqual(no_key.status_code, status.HTTP_403_FORBIDDEN)

        headers = {"HTTP_X_INTERNAL_SERVICE_KEY": TEST_INTERNAL_SECRET}

        # Valid owner + run + repo + revision succeeds and logs SecurityAuditEvent
        ok_resp = self.client.post(
            url,
            data={
                "user_id": str(self.user_a.id),
                "repository_id": str(self.repo_a.id),
                "agent_run_id": str(self.run_a.id),
                "expected_base_revision": "deadbeef1234",
            },
            format="json",
            **headers,
        )
        self.assertEqual(ok_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(ok_resp.json()["allowed"])
        self.assertTrue(
            SecurityAuditEvent.objects.filter(
                event_type=SecurityAuditEvent.EventType.CODING_WORKSPACE_AUTHORIZED,
                user=self.user_a,
            ).exists()
        )

        # Cross-user rejected
        cross_user = self.client.post(
            url,
            data={
                "user_id": str(self.user_b.id),
                "repository_id": str(self.repo_a.id),
                "agent_run_id": str(self.run_a.id),
            },
            format="json",
            **headers,
        )
        self.assertEqual(cross_user.status_code, status.HTTP_200_OK)
        self.assertFalse(cross_user.json()["allowed"])

        # Cross-repository mismatch rejected
        cross_repo = self.client.post(
            url,
            data={
                "user_id": str(self.user_a.id),
                "repository_id": str(self.repo_b.id),
                "agent_run_id": str(self.run_a.id),
            },
            format="json",
            **headers,
        )
        self.assertEqual(cross_repo.status_code, status.HTTP_200_OK)
        self.assertFalse(cross_repo.json()["allowed"])

        # Stale revision rejected
        stale = self.client.post(
            url,
            data={
                "user_id": str(self.user_a.id),
                "repository_id": str(self.repo_a.id),
                "agent_run_id": str(self.run_a.id),
                "expected_base_revision": "ffffffff9999",
            },
            format="json",
            **headers,
        )
        self.assertEqual(stale.status_code, status.HTTP_200_OK)
        self.assertFalse(stale.json()["allowed"])
        self.assertEqual(stale.json()["code"], "STALE_REVISION")

    @override_settings(INTERNAL_SERVICE_SECRET=TEST_INTERNAL_SECRET)
    def test_operation_audit_endpoint_persists_sanitized_and_deduplicates_retries(self) -> None:
        url = "/api/v1/internal/repositories/workspace/operations/audit/"
        headers = {"HTTP_X_INTERNAL_SERVICE_KEY": TEST_INTERNAL_SECRET}

        payload = {
            "user_id": str(self.user_a.id),
            "repository_id": str(self.repo_a.id),
            "agent_run_id": str(self.run_a.id),
            "operations": [
                {
                    "operation_id": f"op-{uuid.uuid4().hex[:8]}",
                    "task_id": "task-1",
                    "file_path": "src/app.py",
                    "operation": "modify",
                    "approval_status": "approved",
                    "approval_ref": "patch-appr-1",
                    "patch_ref": "art-1",
                    "patch_hash": "a" * 64,
                    "previous_hash": "b" * 64,
                    "resulting_hash": "c" * 64,
                    "status": "applied",
                    "error_code": "",
                    "error_summary": "",
                }
            ],
        }
        r1 = self.client.post(url, data=payload, format="json", **headers)
        self.assertEqual(r1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r1.json()["recorded"], 1)
        self.assertEqual(r1.json()["deduplicated"], 0)

        # Retry same operation_id deduplicates cleanly
        r2 = self.client.post(url, data=payload, format="json", **headers)
        self.assertEqual(r2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r2.json()["recorded"], 0)
        self.assertEqual(r2.json()["deduplicated"], 1)
