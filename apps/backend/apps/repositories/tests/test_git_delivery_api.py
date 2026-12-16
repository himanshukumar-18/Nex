"""Step 18.7 — GitHubDeliveryService, InternalGitDeliveryView, and User Review/Delivery API Tests."""

from __future__ import annotations

import base64
import hashlib
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from apps.agent_runs.models import AgentRun
from apps.audit_logs.models import SecurityAuditEvent
from apps.repositories.models import GitHubInstallation, Repository
from apps.repositories.services.git_delivery import (
    GitDeliveryError,
    GitHubDeliveryService,
    validate_branch_name,
)

User = get_user_model()


class GitDeliveryAndReviewApiTests(APITestCase):
    def setUp(self) -> None:
        self.user_a = User.objects.create_user(
            firebase_uid="uid-deliv-a",
            email="deliva@nex.dev",
            display_name="Deliv A",
        )
        self.user_b = User.objects.create_user(
            firebase_uid="uid-deliv-b",
            email="delivb@nex.dev",
            display_name="Deliv B",
        )
        self.inst = GitHubInstallation.objects.create(
            user=self.user_a,
            installation_id=777111,
            account_login="octo",
        )
        self.repo = Repository.objects.create(
            installation=self.inst,
            owner=self.user_a,
            github_repo_id=888111,
            full_name="octo/app",
            name="app",
            owner_login="octo",
            default_branch="main",
            html_url="https://github.com/octo/app",
            clone_url="https://github.com/octo/app.git",
        )
        self.run = AgentRun.objects.create(
            user=self.user_a,
            repository=self.repo,
            command=AgentRun.Command.CODING,
            status=AgentRun.Status.WAITING_APPROVAL,
            task_description="Add sub helper",
        )
        self.internal_headers = {
            "HTTP_X_INTERNAL_SERVICE_KEY": "nex-internal-dev-key-change-in-production",
        }

    def test_validate_branch_name_rejects_protected_and_invalid_names(self) -> None:
        for bad in ("main", "master", "production", "release/v1", "feat..bad", "bad.lock"):
            with self.assertRaises(GitDeliveryError):
                validate_branch_name(bad, default_branch="main")
        self.assertEqual(validate_branch_name("nex/add-sub-1234", default_branch="main"), "nex/add-sub-1234")

    def test_git_delivery_service_rejects_base_advanced_and_hash_mismatch(self) -> None:
        base_ref_resp = MagicMock(status_code=200)
        base_ref_resp.json.return_value = {"object": {"sha": "remote999999999"}}

        with (
            patch("apps.repositories.services.git_delivery.GitHubAppService.get_installation_access_token", return_value="ghs_mock"),
            patch("apps.repositories.services.git_delivery.httpx.Client.request", return_value=base_ref_resp),
        ):
            with self.assertRaises(GitDeliveryError) as exc:
                GitHubDeliveryService.execute_action(
                    user=self.user_a,
                    repository=self.repo,
                    agent_run=self.run,
                    action="create_branch",
                    payload={"branch_name": "nex/feature-1", "expected_base_sha": "old1111111"},
                )
            self.assertEqual(exc.exception.code, "BASE_BRANCH_ADVANCED")

        # Hash mismatch on stage_changes
        with patch("apps.repositories.services.git_delivery.GitHubAppService.get_installation_access_token", return_value="ghs_mock"):
            with self.assertRaises(GitDeliveryError) as exc_hash:
                GitHubDeliveryService.execute_action(
                    user=self.user_a,
                    repository=self.repo,
                    agent_run=self.run,
                    action="stage_changes",
                    payload={
                        "base_tree_sha": "tree000",
                        "files": [
                            {
                                "file_path": "src/calc.py",
                                "operation": "modify",
                                "content_b64": base64.b64encode(b"print('hi')").decode("ascii"),
                                "expected_hash": "0" * 64,
                            }
                        ],
                    },
                )
            self.assertEqual(exc_hash.exception.code, "STAGED_HASH_MISMATCH")

    def test_internal_git_delivery_endpoint_executes_push_with_force_false(self) -> None:
        branch_meta = MagicMock(status_code=200)
        branch_meta.json.return_value = {"protected": False}
        ref_check = MagicMock(status_code=200)
        ref_check.json.return_value = {"object": {"sha": "base0000"}}
        patch_ref = MagicMock(status_code=200)
        patch_ref.json.return_value = {"object": {"sha": "commit1111"}}

        with (
            override_settings(INTERNAL_SERVICE_SECRET="nex-internal-dev-key-change-in-production"),
            patch("apps.repositories.services.git_delivery.GitHubAppService.get_installation_access_token", return_value="ghs_mock"),
            patch("apps.repositories.services.git_delivery.httpx.Client.request", side_effect=[branch_meta, ref_check, patch_ref]) as mock_req,
        ):
            resp = self.client.post(
                "/api/v1/internal/repositories/git-delivery/",
                {
                    "user_id": str(self.user_a.id),
                    "repository_id": str(self.repo.id),
                    "agent_run_id": str(self.run.id),
                    "action": "push_branch",
                    "branch_name": "nex/add-sub-1",
                    "base_sha": "base0000",
                    "commit_sha": "commit1111",
                    "idempotency_key": "idem-push-1",
                },
                format="json",
                **self.internal_headers,
            )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["push_status"], "pushed")
        patch_call = mock_req.call_args_list[-1]
        self.assertEqual(patch_call.kwargs["json"], {"sha": "commit1111", "force": False})
        self.assertTrue(
            SecurityAuditEvent.objects.filter(event_type=SecurityAuditEvent.EventType.CODING_GIT_OPERATION_EXECUTED).exists()
        )

    def test_user_review_and_delivery_endpoints_enforce_ownership_and_audit(self) -> None:
        # Cross-user access denied
        self.client.force_authenticate(user=self.user_b)
        other = self.client.get(f"/api/v1/agent-runs/{self.run.id}/review/")
        self.assertEqual(other.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_authenticate(user=self.user_a)
        with patch("apps.api.runtime_client.runtime_client.resume_execution", return_value={"status": "resuming"}) as mock_res:
            rev_resp = self.client.post(
                f"/api/v1/agent-runs/{self.run.id}/review/",
                {
                    "decision_type": "request_changes",
                    "reason": "Add tests",
                    "comments": [{"file_path": "src/calc.py", "line_number": 2, "body": "Add docstring"}],
                },
                format="json",
            )
        self.assertEqual(rev_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(mock_res.called)
        self.assertTrue(
            SecurityAuditEvent.objects.filter(event_type=SecurityAuditEvent.EventType.CODING_REVIEW_SUBMITTED).exists()
        )
