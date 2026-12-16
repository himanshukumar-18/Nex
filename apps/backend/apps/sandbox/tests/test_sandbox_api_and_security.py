"""Django Backend Sandbox API, Authorization, and Audit Tests (Step 17)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from apps.audit_logs.models import SecurityAuditEvent
from apps.repositories.models import GitHubInstallation, Repository
from apps.sandbox.models import SandboxExecution

User = get_user_model()


class SandboxBackendSecurityTests(APITestCase):
    def setUp(self) -> None:
        self.user_a = User.objects.create_user(
            firebase_uid="fb-sbx-a",
            email="sbx-a@example.com",
            role="developer",
        )
        self.user_b = User.objects.create_user(
            firebase_uid="fb-sbx-b",
            email="sbx-b@example.com",
            role="developer",
        )
        self.inst_a = GitHubInstallation.objects.create(
            user=self.user_a,
            installation_id=710001,
            account_login="alice",
        )
        self.inst_b = GitHubInstallation.objects.create(
            user=self.user_b,
            installation_id=710002,
            account_login="bob",
        )
        self.repo_a = Repository.objects.create(
            installation=self.inst_a,
            owner=self.user_a,
            github_repo_id=910001,
            full_name="alice/app",
            name="app",
            owner_login="alice",
            default_branch="main",
            html_url="https://github.com/alice/app",
            clone_url="https://github.com/alice/app.git",
        )
        self.repo_b = Repository.objects.create(
            installation=self.inst_b,
            owner=self.user_b,
            github_repo_id=910002,
            full_name="bob/secret-repo",
            name="secret-repo",
            owner_login="bob",
            default_branch="main",
            html_url="https://github.com/bob/secret-repo",
            clone_url="https://github.com/bob/secret-repo.git",
        )
        self.internal_headers = {
            "HTTP_X_INTERNAL_SERVICE_KEY": "nex-internal-dev-key-change-in-production",
        }

    def test_internal_authorize_requires_service_key(self) -> None:
        resp = self.client.post(
            "/api/v1/internal/sandbox/authorize/",
            {"user_id": str(self.user_a.id), "repository_id": str(self.repo_a.id)},
            format="json",
        )
        self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_internal_authorize_denies_cross_user_repository(self) -> None:
        with override_settings(INTERNAL_SERVICE_SECRET="nex-internal-dev-key-change-in-production"):
            resp = self.client.post(
                "/api/v1/internal/sandbox/authorize/",
                {"user_id": str(self.user_a.id), "repository_id": str(self.repo_b.id)},
                format="json",
                **self.internal_headers,
            )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertFalse(resp.data["allowed"])
        self.assertTrue(
            SecurityAuditEvent.objects.filter(
                event_type=SecurityAuditEvent.EventType.SANDBOX_EXECUTION_DENIED
            ).exists()
        )

    def test_internal_authorize_allows_owned_repository(self) -> None:
        with override_settings(INTERNAL_SERVICE_SECRET="nex-internal-dev-key-change-in-production"):
            resp = self.client.post(
                "/api/v1/internal/sandbox/authorize/",
                {"user_id": str(self.user_a.id), "repository_id": str(self.repo_a.id)},
                format="json",
                **self.internal_headers,
            )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data["allowed"])

    def test_execution_record_upsert_scrubs_secrets_and_isolates_users(self) -> None:
        exec_id = f"sbx-{uuid.uuid4().hex[:12]}"
        with override_settings(INTERNAL_SERVICE_SECRET="nex-internal-dev-key-change-in-production"):
            resp = self.client.post(
                "/api/v1/internal/sandbox/executions/",
                {
                    "execution_id": exec_id,
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "runtime_profile": "python",
                    "command_profile": "pytest",
                    "argv": ["python3", "-m", "pytest"],
                    "status": "succeeded",
                    "cleanup_status": "cleaned",
                    "exit_code": 0,
                    "stdout_excerpt": "1 passed token=ghp_1234567890abcdef12345678",
                    "security_profile": {"non_root_uid": 10001, "cap_drop_all": True},
                },
                format="json",
                **self.internal_headers,
            )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        rec = SandboxExecution.objects.get(execution_id=exec_id)
        self.assertNotIn("ghp_", rec.stdout_excerpt)
        self.assertIn("[REDACTED]", rec.stdout_excerpt)

        # User B cannot see User A's sandbox execution
        self.client.force_authenticate(user=self.user_b)
        list_b = self.client.get("/api/v1/sandbox/executions/")
        self.assertEqual(list_b.status_code, status.HTTP_200_OK)
        self.assertEqual(list_b.data["executions"], [])

        detail_b = self.client.get(f"/api/v1/sandbox/executions/{exec_id}/")
        self.assertEqual(detail_b.status_code, status.HTTP_404_NOT_FOUND)

        # User A can inspect own execution
        self.client.force_authenticate(user=self.user_a)
        detail_a = self.client.get(f"/api/v1/sandbox/executions/{exec_id}/")
        self.assertEqual(detail_a.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_a.data["status"], "succeeded")

    def test_cancel_endpoint_blocks_cross_user_and_delegates_to_runtime(self) -> None:
        exec_id = f"sbx-{uuid.uuid4().hex[:12]}"
        SandboxExecution.objects.create(
            execution_id=exec_id,
            user=self.user_a,
            repository=self.repo_a,
            status=SandboxExecution.Status.RUNNING,
        )

        # Cross-user cancel denied cleanly (404 from user-scoped queryset)
        self.client.force_authenticate(user=self.user_b)
        res_b = self.client.post(f"/api/v1/sandbox/executions/{exec_id}/cancel/")
        self.assertEqual(res_b.status_code, status.HTTP_404_NOT_FOUND)

        # Owner cancel delegates to FastAPI runtime client
        self.client.force_authenticate(user=self.user_a)
        with patch("apps.sandbox.views.runtime_client.cancel_sandbox_execution") as mock_cancel:
            mock_cancel.return_value = {"execution_id": exec_id, "status": "cancelling"}
            res_a = self.client.post(f"/api/v1/sandbox/executions/{exec_id}/cancel/")
        self.assertEqual(res_a.status_code, status.HTTP_202_ACCEPTED)
        mock_cancel.assert_called_once()

    def test_internal_lifecycle_rejects_regression_dedupes_audit_and_supports_detail_get(self) -> None:
        exec_id = f"sbx-{uuid.uuid4().hex[:12]}"
        with override_settings(INTERNAL_SERVICE_SECRET="nex-internal-dev-key-change-in-production"):
            # 1. Start running -> records exactly 1 SANDBOX_EXECUTION_STARTED
            r1 = self.client.post(
                "/api/v1/internal/sandbox/executions/",
                {
                    "execution_id": exec_id,
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "status": "running",
                    "cleanup_status": "pending",
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(r1.status_code, status.HTTP_201_CREATED)

            # 2. Idempotent repeated running post does not emit duplicate STARTED audit event
            r1_dup = self.client.post(
                "/api/v1/internal/sandbox/executions/",
                {
                    "execution_id": exec_id,
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "status": "running",
                    "cleanup_status": "pending",
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(r1_dup.status_code, status.HTTP_200_OK)
            started_count = SecurityAuditEvent.objects.filter(
                event_type=SecurityAuditEvent.EventType.SANDBOX_EXECUTION_STARTED,
                metadata__execution_id=exec_id,
            ).count()
            self.assertEqual(started_count, 1)

            # 3. Invalid backward transition running -> queued returns 409 CONFLICT
            r_bad = self.client.post(
                "/api/v1/internal/sandbox/executions/",
                {
                    "execution_id": exec_id,
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "status": "queued",
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(r_bad.status_code, status.HTTP_409_CONFLICT)

            # 4. Terminal transition succeeded with pending cleanup, then finalized cleanup_status
            r_done = self.client.post(
                "/api/v1/internal/sandbox/executions/",
                {
                    "execution_id": exec_id,
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "status": "succeeded",
                    "cleanup_status": "pending",
                    "truncated_stdout": True,
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(r_done.status_code, status.HTTP_200_OK)

            # Delayed stale running callback cannot overwrite terminal status; only cleanup advances
            self.client.post(
                "/api/v1/internal/sandbox/executions/",
                {
                    "execution_id": exec_id,
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "status": "running",
                    "cleanup_status": "cleaned",
                },
                format="json",
                **self.internal_headers,
            )
            obj = SandboxExecution.objects.get(execution_id=exec_id)
            self.assertEqual(obj.status, SandboxExecution.Status.SUCCEEDED)
            self.assertEqual(obj.cleanup_status, SandboxExecution.CleanupStatus.CLEANED)

            # 5. Internal detail endpoint requires auth and returns state
            unauth = self.client.get(f"/api/v1/internal/sandbox/executions/{exec_id}/")
            self.assertIn(unauth.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

            detail = self.client.get(
                f"/api/v1/internal/sandbox/executions/{exec_id}/",
                **self.internal_headers,
            )
            self.assertEqual(detail.status_code, status.HTTP_200_OK)
            self.assertEqual(detail.data["status"], "succeeded")
            self.assertEqual(detail.data["cleanup_status"], "cleaned")

    def test_structured_test_report_persistence_secret_scrubbing_and_legacy_compat(self) -> None:
        exec_id = f"sbx-{uuid.uuid4().hex[:12]}"
        with override_settings(INTERNAL_SERVICE_SECRET="nex-internal-dev-key-change-in-production"):
            res = self.client.post(
                "/api/v1/internal/sandbox/executions/",
                {
                    "execution_id": exec_id,
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "runtime_profile": "python",
                    "command_profile": "pytest",
                    "status": "failed",
                    "cleanup_status": "cleaned",
                    "exit_code": 1,
                    "test_report": {
                        "report_status": "parsed",
                        "report_format": "junit_xml",
                        "framework": "pytest",
                        "total_tests": 3,
                        "passed_tests": 1,
                        "failed_tests": 1,
                        "skipped_tests": 1,
                        "error_count": 0,
                        "duration_seconds": 0.32,
                        "failures": [
                            {
                                "test_name": "test_auth_token",
                                "test_file": "tests/test_auth.py:12",
                                "error_type": "AssertionError",
                                "message": "failed with token=sk-SecretBackend1234567890",
                                "traceback": "token=ghp_SecretGitHub1234567890\nAssertionError",
                            }
                        ],
                        "truncated": False,
                    },
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(res.status_code, status.HTTP_201_CREATED)

            # Duplicate callback must not create duplicates or overwrite terminal failure record
            res_dup = self.client.post(
                "/api/v1/internal/sandbox/executions/",
                {
                    "execution_id": exec_id,
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "status": "succeeded",
                    "test_report": {"report_status": "missing"},
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(res_dup.status_code, status.HTTP_200_OK)
            self.assertEqual(SandboxExecution.objects.filter(execution_id=exec_id).count(), 1)

        obj = SandboxExecution.objects.get(execution_id=exec_id)
        self.assertEqual(obj.status, SandboxExecution.Status.FAILED)
        self.assertEqual(obj.test_report["total_tests"], 3)
        self.assertEqual(obj.test_report["skipped_tests"], 1)
        failure = obj.test_report["failures"][0]
        self.assertNotIn("sk-SecretBackend", failure["message"])
        self.assertNotIn("ghp_SecretGitHub", failure["traceback"])
        self.assertIn("[REDACTED]", failure["message"])
        self.assertIn("[REDACTED]", failure["traceback"])

        # User-facing detail serializer includes sanitized test_report & legacy rows stay valid
        legacy = SandboxExecution.objects.create(
            execution_id=f"sbx-legacy-{uuid.uuid4().hex[:8]}",
            user=self.user_a,
            repository=self.repo_a,
            status=SandboxExecution.Status.SUCCEEDED,
        )
        self.client.force_authenticate(user=self.user_a)
        detail_new = self.client.get(f"/api/v1/sandbox/executions/{exec_id}/")
        self.assertEqual(detail_new.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_new.data["test_report"]["passed_tests"], 1)

        detail_old = self.client.get(f"/api/v1/sandbox/executions/{legacy.execution_id}/")
        self.assertEqual(detail_old.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_old.data["test_report"], {})

    def test_internal_authorize_enforces_coding_workspace_isolation(self) -> None:
        from apps.agent_runs.models import AgentRun

        coding_run = AgentRun.objects.create(
            user=self.user_a,
            repository=self.repo_a,
            command=AgentRun.Command.CODING,
            task_description="Fix calc.py",
        )
        inspect_run = AgentRun.objects.create(
            user=self.user_a,
            repository=self.repo_a,
            command=AgentRun.Command.INSPECT,
            task_description="Inspect repo",
        )

        with override_settings(INTERNAL_SERVICE_SECRET="nex-internal-dev-key-change-in-production"):
            ok_resp = self.client.post(
                "/api/v1/internal/sandbox/authorize/",
                {
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "agent_run_id": str(coding_run.id),
                    "workspace_source": "coding_workspace",
                    "coding_run_id": str(coding_run.id),
                    "workspace_mode": "read_only",
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(ok_resp.status_code, status.HTTP_200_OK)
            self.assertTrue(ok_resp.data["allowed"])

            # Cross-user denial
            cross_resp = self.client.post(
                "/api/v1/internal/sandbox/authorize/",
                {
                    "user_id": str(self.user_b.id),
                    "repository_id": str(self.repo_b.id),
                    "agent_run_id": str(coding_run.id),
                    "workspace_source": "coding_workspace",
                    "coding_run_id": str(coding_run.id),
                    "workspace_mode": "read_only",
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(cross_resp.status_code, status.HTTP_200_OK)
            self.assertFalse(cross_resp.data["allowed"])

            # Non-coding AgentRun denial
            cmd_resp = self.client.post(
                "/api/v1/internal/sandbox/authorize/",
                {
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "agent_run_id": str(inspect_run.id),
                    "workspace_source": "coding_workspace",
                    "coding_run_id": str(inspect_run.id),
                    "workspace_mode": "read_only",
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(cmd_resp.status_code, status.HTTP_200_OK)
            self.assertFalse(cmd_resp.data["allowed"])

            # Reject isolated_rw mode for coding workspace
            rw_resp = self.client.post(
                "/api/v1/internal/sandbox/authorize/",
                {
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo_a.id),
                    "agent_run_id": str(coding_run.id),
                    "workspace_source": "coding_workspace",
                    "coding_run_id": str(coding_run.id),
                    "workspace_mode": "isolated_rw",
                },
                format="json",
                **self.internal_headers,
            )
            self.assertEqual(rw_resp.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertFalse(rw_resp.data["allowed"])
