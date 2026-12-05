"""Tests for Django Public MCP REST APIs (/api/v1/mcp/*)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from apps.mcp.models import MCPApprovalRequest, MCPPermission, MCPTool
from apps.mcp.services.policy import MCPPolicyService
from apps.repositories.models import GitHubInstallation, Repository

User = get_user_model()


def _make_user(email: str, role: str) -> User:
    return User.objects.create_user(
        firebase_uid=f"uid-{uuid.uuid4().hex[:10]}",
        email=email,
        role=role,
        display_name=email.split("@")[0],
    )


def _make_repo(owner: User, name: str = "web-app") -> Repository:
    inst = GitHubInstallation.objects.create(
        user=owner,
        installation_id=int(uuid.uuid4().int % 900_000) + 1000,
        account_login=f"{owner.display_name}-org",
    )
    return Repository.objects.create(
        installation=inst,
        owner=owner,
        github_repo_id=int(uuid.uuid4().int % 90_000_000) + 1000,
        name=name,
        full_name=f"{owner.display_name}/{name}",
        owner_login=owner.display_name,
        html_url=f"https://github.com/{owner.display_name}/{name}",
        clone_url=f"https://github.com/{owner.display_name}/{name}.git",
    )


@override_settings(
    MCP_CREDENTIALS_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
    MCP_STDIO_ALLOWED_COMMANDS=["python3"],
)
class MCPPublicAPITests(TestCase):
    def setUp(self) -> None:
        self.admin = _make_user("admin-pub@nex.dev", User.Role.ADMIN)
        self.dev = _make_user("dev-pub@nex.dev", User.Role.DEVELOPER)
        self.other_dev = _make_user("other-pub@nex.dev", User.Role.DEVELOPER)
        self.member = _make_user("member-pub@nex.dev", User.Role.MEMBER)
        self.repo = _make_repo(self.dev)

    def test_authentication_and_rbac_on_server_registration(self) -> None:
        anon = APIClient()
        self.assertEqual(anon.get("/api/v1/mcp/servers/").status_code, status.HTTP_401_UNAUTHORIZED)

        # Member cannot create MCP server
        member_client = APIClient()
        member_client.force_authenticate(user=self.member)
        r_mem = member_client.post(
            "/api/v1/mcp/servers/",
            {
                "name": "Member Attempt",
                "slug": "member-try",
                "transport": "streamable_http",
                "endpoint_url": "https://mcp.example.com/v1",
            },
            format="json",
        )
        self.assertEqual(r_mem.status_code, status.HTTP_403_FORBIDDEN)

        # Developer can create HTTPS server with encrypted credential and ZERO secret leakage
        dev_client = APIClient()
        dev_client.force_authenticate(user=self.dev)
        r_dev = dev_client.post(
            "/api/v1/mcp/servers/",
            {
                "name": "Docs MCP",
                "slug": "docs-mcp",
                "transport": "streamable_http",
                "endpoint_url": "https://docs.example.com/mcp",
                "repository_id": str(self.repo.id),
                "credential": {
                    "auth_type": "encrypted_token",
                    "raw_secret": "sk-secret-token-never-returned",
                },
            },
            format="json",
        )
        self.assertEqual(r_dev.status_code, status.HTTP_201_CREATED)
        payload = r_dev.json()
        self.assertNotIn("sk-secret-token-never-returned", str(payload))
        self.assertTrue(payload["credential_summary"]["has_credentials"])
        self.assertEqual(payload["credential_summary"]["auth_type"], "encrypted_token")

        # Non-admin developer cannot register STDIO server
        r_stdio = dev_client.post(
            "/api/v1/mcp/servers/",
            {
                "name": "Local Py",
                "slug": "local-py",
                "transport": "stdio",
                "command": "python3",
                "args": ["-m", "srv"],
            },
            format="json",
        )
        self.assertEqual(r_stdio.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("apps.mcp.views.runtime_client")
    def test_idor_isolation_connect_tools_permissions_and_approvals(self, mock_rt) -> None:
        dev_client = APIClient()
        dev_client.force_authenticate(user=self.dev)
        other_client = APIClient()
        other_client.force_authenticate(user=self.other_dev)

        create_resp = dev_client.post(
            "/api/v1/mcp/servers/",
            {
                "name": "Project GitHub",
                "slug": "proj-gh",
                "transport": "internal_adapter",
                "adapter_name": "github",
                "repository_id": str(self.repo.id),
            },
            format="json",
        )
        self.assertEqual(create_resp.status_code, status.HTTP_201_CREATED)
        srv_id = create_resp.json()["id"]

        # IDOR protection: unrelated user cannot see or mutate private server
        self.assertEqual(other_client.get(f"/api/v1/mcp/servers/{srv_id}/").status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(other_client.delete(f"/api/v1/mcp/servers/{srv_id}/").status_code, status.HTTP_404_NOT_FOUND)

        # Connect syncs discovered tools
        mock_rt.mcp_connect_server.return_value = {
            "capabilities": {"supports_tools": True},
            "metadata_fingerprint": "fp-meta-1",
            "tools": [
                {
                    "name": "list_issues",
                    "description": "List issues",
                    "input_schema": {"type": "object", "properties": {}},
                    "schema_fingerprint": "fp-issues-1",
                    "risk_level": "read",
                },
                {
                    "name": "merge_pr",
                    "description": "Merge pull request",
                    "input_schema": {"type": "object", "properties": {"pr": {"type": "integer"}}},
                    "schema_fingerprint": "fp-merge-1",
                    "risk_level": "sensitive",
                    "requires_approval": True,
                },
            ],
        }
        conn_resp = dev_client.post(f"/api/v1/mcp/servers/{srv_id}/connect/")
        self.assertEqual(conn_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(conn_resp.json()["sync"]["total_tools"], 2)

        tools_resp = dev_client.get(f"/api/v1/mcp/tools/?server_id={srv_id}")
        self.assertEqual(tools_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(tools_resp.json()["tools"]), 2)

        list_tool = MCPTool.objects.get(namespaced_name="mcp.proj-gh.list_issues")
        toggle_resp = dev_client.patch(
            f"/api/v1/mcp/tools/{list_tool.id}/",
            {"is_enabled": False},
            format="json",
        )
        self.assertEqual(toggle_resp.status_code, status.HTTP_200_OK)
        self.assertFalse(toggle_resp.json()["is_enabled"])

        # Permission rule creation (read-only first -> denies sensitive tool; then write -> requires approval)
        perm_ro = dev_client.post(
            "/api/v1/mcp/permissions/",
            {
                "server_id": srv_id,
                "role": "developer",
                "repository_id": str(self.repo.id),
                "access_level": MCPPermission.AccessLevel.READ,
            },
            format="json",
        )
        self.assertEqual(perm_ro.status_code, status.HTTP_201_CREATED)
        perm_ro_id = perm_ro.json()["id"]
        denied_sensitive = MCPPolicyService.authorize_execution(
            user=self.dev,
            namespaced_tool_name="mcp.proj-gh.merge_pr",
            arguments={"pr": 12},
            repository_id=str(self.repo.id),
        )
        self.assertFalse(denied_sensitive["allowed"])
        self.assertFalse(denied_sensitive["requires_approval"])
        self.assertEqual(dev_client.delete(f"/api/v1/mcp/permissions/{perm_ro_id}/").status_code, status.HTTP_204_NO_CONTENT)

        perm_resp = dev_client.post(
            "/api/v1/mcp/permissions/",
            {
                "server_id": srv_id,
                "role": "developer",
                "repository_id": str(self.repo.id),
                "access_level": MCPPermission.AccessLevel.WRITE,
            },
            format="json",
        )
        self.assertEqual(perm_resp.status_code, status.HTTP_201_CREATED)
        perm_id = perm_resp.json()["id"]
        self.assertEqual(dev_client.get("/api/v1/mcp/permissions/").status_code, status.HTTP_200_OK)

        # Approval request creation & HTTP decision endpoint
        auth = MCPPolicyService.authorize_execution(
            user=self.dev,
            namespaced_tool_name="mcp.proj-gh.merge_pr",
            arguments={"pr": 12},
            repository_id=str(self.repo.id),
        )
        self.assertTrue(auth["requires_approval"])
        appr_id = auth["approval_id"]
        self.assertEqual(other_client.post(f"/api/v1/mcp/approvals/{appr_id}/decide/", {"approved": True}, format="json").status_code, status.HTTP_404_NOT_FOUND)

        decide_resp = dev_client.post(
            f"/api/v1/mcp/approvals/{appr_id}/decide/",
            {"approved": True, "reason": "Reviewed diff"},
            format="json",
        )
        self.assertEqual(decide_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(decide_resp.json()["status"], MCPApprovalRequest.Status.APPROVED)

        # Health, test, disconnect & delete
        mock_rt.mcp_test_server.return_value = {"ok": True, "tool_count": 2}
        self.assertTrue(dev_client.post(f"/api/v1/mcp/servers/{srv_id}/test/").json()["ok"])

        mock_rt.mcp_server_health.return_value = {"server_id": srv_id, "healthy": True}
        self.assertTrue(dev_client.get(f"/api/v1/mcp/servers/{srv_id}/health/").json()["healthy"])

        self.assertEqual(dev_client.post(f"/api/v1/mcp/servers/{srv_id}/disconnect/").status_code, status.HTTP_200_OK)
        self.assertEqual(dev_client.get("/api/v1/mcp/executions/").status_code, status.HTTP_200_OK)
        self.assertEqual(dev_client.delete(f"/api/v1/mcp/permissions/{perm_id}/").status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(dev_client.delete(f"/api/v1/mcp/servers/{srv_id}/").status_code, status.HTTP_204_NO_CONTENT)
