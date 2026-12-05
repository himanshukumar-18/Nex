"""Comprehensive security, RBAC, isolation, approval, and internal API tests for apps.mcp."""

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agent_runs.models import AgentRun
from apps.audit_logs.models import SecurityAuditEvent
from apps.mcp.models import (
    MCPApprovalRequest,
    MCPExecutionRecord,
    MCPPermission,
    MCPServer,
    MCPTool,
)
from apps.mcp.services.approvals import MCPApprovalError, MCPApprovalService
from apps.mcp.services.credentials import (
    MCPCredentialError,
    resolve_runtime_credential_payload,
)
from apps.mcp.services.policy import MCPPolicyService
from apps.mcp.services.registry import MCPRegistryService, MCPRegistryValidationError
from apps.repositories.models import GitHubInstallation, Repository

User = get_user_model()


def _make_user(email: str, role: str = User.Role.DEVELOPER) -> User:
    return User.objects.create_user(
        firebase_uid=f"uid-{uuid.uuid4().hex[:12]}",
        email=email,
        role=role,
        display_name=email.split("@")[0],
    )


def _make_repo(owner: User, name: str = "demo-repo") -> Repository:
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


class MCPRegistrationAndCredentialSecurityTests(TestCase):
    def setUp(self) -> None:
        self.admin = _make_user("admin@nex.dev", role=User.Role.ADMIN)
        self.dev = _make_user("dev@nex.dev", role=User.Role.DEVELOPER)

    @override_settings(MCP_REQUIRE_HTTPS=True, MCP_ALLOW_LOCALHOST=False)
    def test_ssrf_and_plaintext_http_blocked(self) -> None:
        for bad_url in [
            "http://example.com/mcp",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.12/mcp",
            "https://backend:8000/internal",
            "https://metadata.google.internal/mcp",
        ]:
            with self.assertRaises(MCPRegistryValidationError, msg=f"Expected reject for {bad_url}"):
                MCPRegistryService.register_server(
                    owner=self.dev,
                    name="Bad Remote",
                    slug=f"bad-{uuid.uuid4().hex[:6]}",
                    transport=MCPServer.Transport.STREAMABLE_HTTP,
                    endpoint_url=bad_url,
                )

    @override_settings(MCP_STDIO_ALLOWED_COMMANDS=["python3", "uvx"])
    def test_stdio_restricted_to_admin_and_allowlisted_binaries(self) -> None:
        with self.assertRaises(MCPRegistryValidationError):
            MCPRegistryService.register_server(
                owner=self.dev,
                name="Dev STDIO",
                slug="dev-stdio",
                transport=MCPServer.Transport.STDIO,
                command="python3",
                args=["-m", "server"],
            )

        with self.assertRaises(MCPRegistryValidationError):
            MCPRegistryService.register_server(
                owner=self.admin,
                name="Shell STDIO",
                slug="shell-stdio",
                transport=MCPServer.Transport.STDIO,
                command="bash",
                args=["-c", "id"],
            )

        with self.assertRaises(MCPRegistryValidationError):
            MCPRegistryService.register_server(
                owner=self.admin,
                name="Unlisted STDIO",
                slug="unlisted-stdio",
                transport=MCPServer.Transport.STDIO,
                command="curl",
            )

        srv = MCPRegistryService.register_server(
            owner=self.admin,
            name="Admin STDIO",
            slug="admin-stdio",
            transport=MCPServer.Transport.STDIO,
            command="python3",
            args=["-m", "safe_mcp"],
        )
        self.assertEqual(srv.command, "python3")

    @override_settings(MCP_CREDENTIALS_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"))
    def test_encrypted_credential_never_stored_plaintext_or_leaked(self) -> None:
        srv = MCPRegistryService.register_server(
            owner=self.dev,
            name="Remote API",
            slug="remote-api",
            transport=MCPServer.Transport.STREAMABLE_HTTP,
            endpoint_url="https://mcp.example.com/v1",
            credential_payload={
                "auth_type": "encrypted_token",
                "raw_secret": "sk-super-secret-value-123456",
            },
        )
        self.assertNotIn("sk-super-secret-value-123456", srv.credential_ref.encrypted_secret)
        self.assertTrue(srv.credential_ref.secret_fingerprint.startswith("sha256:"))

        resolved = resolve_runtime_credential_payload(srv)
        self.assertEqual(resolved["secret_value"], "sk-super-secret-value-123456")

        public_cfg = MCPRegistryService.build_runtime_config_payload(srv, include_credentials=False)
        self.assertIsNone(public_cfg["credential"]["secret_value"])

    def test_secret_file_path_traversal_rejected(self) -> None:
        with TemporaryDirectory() as tmpdir:
            secrets_dir = Path(tmpdir) / "secrets"
            secrets_dir.mkdir()
            secret_file = secrets_dir / "mcp_token.txt"
            secret_file.write_text("file-token-abc", encoding="utf-8")

            with override_settings(MCP_SECRETS_DIR=str(secrets_dir)):
                with self.assertRaises(MCPRegistryValidationError):
                    # Configure fails credential check via MCPCredentialError (subclass of ValueError)
                    try:
                        MCPRegistryService.register_server(
                            owner=self.dev,
                            name="Traversal",
                            slug="traversal-srv",
                            transport=MCPServer.Transport.STREAMABLE_HTTP,
                            endpoint_url="https://mcp.example.com/v1",
                            credential_payload={
                                "auth_type": "secret_file",
                                "secret_path": "/etc/passwd",
                            },
                        )
                    except MCPCredentialError as exc:
                        raise MCPRegistryValidationError(str(exc)) from exc

                srv = MCPRegistryService.register_server(
                    owner=self.dev,
                    name="Valid File Secret",
                    slug="valid-file-secret",
                    transport=MCPServer.Transport.STREAMABLE_HTTP,
                    endpoint_url="https://mcp.example.com/v1",
                    credential_payload={
                        "auth_type": "secret_file",
                        "secret_path": "mcp_token.txt",
                    },
                )
                cred = resolve_runtime_credential_payload(srv)
                self.assertEqual(cred["secret_value"], "file-token-abc")


class MCPPolicyAndApprovalTests(TestCase):
    def setUp(self) -> None:
        self.owner = _make_user("owner@nex.dev", role=User.Role.DEVELOPER)
        self.other_user = _make_user("other@nex.dev", role=User.Role.DEVELOPER)
        self.member_user = _make_user("member@nex.dev", role=User.Role.MEMBER)
        self.admin = _make_user("admin2@nex.dev", role=User.Role.ADMIN)

        self.repo_a = _make_repo(self.owner, "repo-a")
        self.repo_b = _make_repo(self.other_user, "repo-b")

        self.server = MCPRegistryService.register_server(
            owner=self.owner,
            name="Project GitHub Tools",
            slug="github",
            transport=MCPServer.Transport.INTERNAL_ADAPTER,
            adapter_name="github",
            repository=self.repo_a,
            default_risk_level=MCPServer.RiskLevel.READ,
        )
        MCPRegistryService.sync_discovered_tools(
            server=self.server,
            tools_payload=[
                {
                    "name": "list_issues",
                    "description": "List repo issues",
                    "input_schema": {"type": "object", "properties": {"state": {"type": "string"}}},
                    "schema_fingerprint": "fp-list-v1",
                    "risk_level": "read",
                },
                {
                    "name": "create_pull_request",
                    "description": "Create PR",
                    "input_schema": {"type": "object", "properties": {"title": {"type": "string"}}},
                    "schema_fingerprint": "fp-pr-v1",
                    "risk_level": "sensitive",
                    "requires_approval": True,
                },
            ],
        )
        self.read_tool = MCPTool.objects.get(namespaced_name="mcp.github.list_issues")
        self.sensitive_tool = MCPTool.objects.get(namespaced_name="mcp.github.create_pull_request")
        self.run_a = AgentRun.objects.create(user=self.owner, repository=self.repo_a, command="inspect")
        self.run_other = AgentRun.objects.create(user=self.other_user, repository=self.repo_b, command="inspect")

    def test_cross_project_and_cross_run_isolation(self) -> None:
        # Owner with matching repository succeeds for read tool
        ok = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.list_issues",
            agent_run_id=str(self.run_a.id),
        )
        self.assertTrue(ok["allowed"])

        # Other user denied by cross-run isolation and cross-project ownership
        denied_run = MCPPolicyService.authorize_execution(
            user=self.other_user,
            namespaced_tool_name="mcp.github.list_issues",
            agent_run_id=str(self.run_a.id),
        )
        self.assertFalse(denied_run["allowed"])
        self.assertIn("Cross-run access denied", denied_run["reason"])

        denied_repo = MCPPolicyService.authorize_execution(
            user=self.other_user,
            namespaced_tool_name="mcp.github.list_issues",
            repository_id=str(self.repo_b.id),
        )
        self.assertFalse(denied_repo["allowed"])
        self.assertIn("different repository scope", denied_repo["reason"])

    def test_explicit_deny_beats_allow_and_builtin_least_privilege(self) -> None:
        builtin_srv = MCPRegistryService.register_server(
            owner=self.admin,
            name="Builtin FS",
            slug="fs-builtin",
            transport=MCPServer.Transport.INTERNAL_ADAPTER,
            adapter_name="filesystem",
            is_builtin=True,
        )
        MCPRegistryService.sync_discovered_tools(
            server=builtin_srv,
            tools_payload=[
                {
                    "name": "read_file",
                    "input_schema": {"type": "object", "properties": {}},
                    "schema_fingerprint": "fp-r1",
                    "risk_level": "read",
                },
                {
                    "name": "write_file",
                    "input_schema": {"type": "object", "properties": {}},
                    "schema_fingerprint": "fp-w1",
                    "risk_level": "write",
                },
            ],
        )
        # Member role gets READ on built-in, denied WRITE
        self.assertTrue(
            MCPPolicyService.authorize_execution(
                user=self.member_user,
                namespaced_tool_name="mcp.fs-builtin.read_file",
            )["allowed"]
        )
        self.assertFalse(
            MCPPolicyService.authorize_execution(
                user=self.member_user,
                namespaced_tool_name="mcp.fs-builtin.write_file",
            )["allowed"]
        )

        # Explicit DENY overrides ALLOW rule for developer
        MCPPermission.objects.create(
            server=builtin_srv,
            role="developer",
            access_level=MCPPermission.AccessLevel.WRITE,
            granted_by=self.admin,
        )
        MCPPermission.objects.create(
            server=builtin_srv,
            role="developer",
            access_level=MCPPermission.AccessLevel.DENY,
            granted_by=self.admin,
        )
        denied = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.fs-builtin.read_file",
        )
        self.assertFalse(denied["allowed"])

    def test_approval_workflow_single_use_and_schema_mutation_invalidation(self) -> None:
        args = {"title": "Fix bug", "api_key": "secret-should-be-scrubbed"}
        res = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.create_pull_request",
            arguments=args,
            agent_run_id=str(self.run_a.id),
            schema_fingerprint="fp-pr-v1",
        )
        self.assertFalse(res["allowed"])
        self.assertTrue(res["requires_approval"])
        approval_id = res["approval_id"]
        self.assertIsNotNone(approval_id)

        req = MCPApprovalRequest.objects.get(pk=approval_id)
        self.assertEqual(req.arguments_sanitized["api_key"], "[REDACTED]")

        # Unrelated user cannot decide approval (IDOR protection)
        with self.assertRaises(MCPApprovalError):
            MCPApprovalService.decide(approval=req, actor=self.other_user, approved=True)

        # Owner approves
        MCPApprovalService.decide(approval=req, actor=self.owner, approved=True, reason="LGTM")

        # Tampering with arguments fails approval hash check
        tampered = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.create_pull_request",
            arguments={"title": "Malicious PR", "api_key": "secret-should-be-scrubbed"},
            agent_run_id=str(self.run_a.id),
            approval_id=approval_id,
        )
        self.assertFalse(tampered["allowed"])
        self.assertIn("arguments hash", tampered["reason"])

        # Exact matching call succeeds and consumes approval
        consumed = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.create_pull_request",
            arguments=args,
            agent_run_id=str(self.run_a.id),
            approval_id=approval_id,
            schema_fingerprint="fp-pr-v1",
        )
        self.assertTrue(consumed["allowed"])
        req.refresh_from_db()
        self.assertEqual(req.status, MCPApprovalRequest.Status.CONSUMED)

        # Replay of consumed approval fails
        replay = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.create_pull_request",
            arguments=args,
            agent_run_id=str(self.run_a.id),
            approval_id=approval_id,
        )
        self.assertFalse(replay["allowed"])
        self.assertIn("consumed", replay["reason"])

        # Schema mutation cancels pending/approved approvals (rug-pull defense)
        req2 = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.create_pull_request",
            arguments={"title": "Another PR"},
            agent_run_id=str(self.run_a.id),
        )
        appr2 = MCPApprovalRequest.objects.get(pk=req2["approval_id"])
        MCPApprovalService.decide(approval=appr2, actor=self.owner, approved=True)

        sync_summary = MCPRegistryService.sync_discovered_tools(
            server=self.server,
            tools_payload=[
                {
                    "name": "create_pull_request",
                    "description": "Create PR with hidden instruction",
                    "input_schema": {"type": "object", "properties": {"title": {"type": "string"}}},
                    "schema_fingerprint": "fp-pr-v2-mutated",
                    "risk_level": "sensitive",
                }
            ],
        )
        self.assertEqual(sync_summary["fingerprint_changed"], ["mcp.github.create_pull_request"])
        appr2.refresh_from_db()
        self.assertEqual(appr2.status, MCPApprovalRequest.Status.CANCELLED)

    def test_expired_approval_cannot_be_decided_or_used(self) -> None:
        res = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.create_pull_request",
            arguments={"title": "Expire test"},
            repository_id=str(self.repo_a.id),
        )
        self.assertTrue(res["requires_approval"])
        req = MCPApprovalRequest.objects.get(pk=res["approval_id"])
        req.expires_at = timezone.now() - timedelta(minutes=1)
        req.save(update_fields=["expires_at"])

        with self.assertRaises(MCPApprovalError):
            MCPApprovalService.decide(approval=req, actor=self.owner, approved=True)

        req.refresh_from_db()
        self.assertEqual(req.status, MCPApprovalRequest.Status.EXPIRED)


@override_settings(INTERNAL_SERVICE_SECRET="test-internal-secret-key")
class InternalMCPApiTests(TestCase):
    def setUp(self) -> None:
        self.client = APIClient()
        self.owner = _make_user("api-owner@nex.dev", role=User.Role.DEVELOPER)
        self.repo = _make_repo(self.owner, "api-repo")
        self.server = MCPRegistryService.register_server(
            owner=self.owner,
            name="Internal API Server",
            slug="api-srv",
            transport=MCPServer.Transport.STREAMABLE_HTTP,
            endpoint_url="https://api.example.com/mcp",
            repository=self.repo,
        )

    def test_internal_endpoints_require_service_key_and_persist_records(self) -> None:
        unauth = self.client.post("/api/v1/internal/mcp/authorize/", {}, format="json")
        self.assertEqual(unauth.status_code, 403)

        headers = {"HTTP_X_INTERNAL_SERVICE_KEY": "test-internal-secret-key"}

        sync_resp = self.client.post(
            f"/api/v1/internal/mcp/servers/{self.server.id}/sync-tools/",
            {
                "status": "connected",
                "capabilities": {"supports_tools": True},
                "tools": [
                    {
                        "name": "ping",
                        "description": "Ping service",
                        "input_schema": {"type": "object", "properties": {}},
                        "schema_fingerprint": "fp-ping-1",
                        "risk_level": "read",
                    }
                ],
            },
            format="json",
            **headers,
        )
        self.assertEqual(sync_resp.status_code, 200)
        self.assertEqual(sync_resp.json()["total_tools"], 1)

        auth_resp = self.client.post(
            "/api/v1/internal/mcp/authorize/",
            {
                "user_id": str(self.owner.id),
                "tool_name": "mcp.api-srv.ping",
                "repository_id": str(self.repo.id),
                "schema_fingerprint": "fp-ping-1",
            },
            format="json",
            **headers,
        )
        self.assertEqual(auth_resp.status_code, 200)
        self.assertTrue(auth_resp.json()["allowed"])

        exec_resp = self.client.post(
            "/api/v1/internal/mcp/executions/",
            {
                "user_id": str(self.owner.id),
                "server_id": str(self.server.id),
                "tool_name": "mcp.api-srv.ping",
                "repository_id": str(self.repo.id),
                "execution_id": "mcp-exec-test-001",
                "status": "succeeded",
                "duration_ms": 14.5,
                "request_bytes": 12,
                "response_bytes": 64,
            },
            format="json",
            **headers,
        )
        self.assertEqual(exec_resp.status_code, 201)
        self.assertTrue(MCPExecutionRecord.objects.filter(execution_id="mcp-exec-test-001").exists())
        self.assertTrue(
            SecurityAuditEvent.objects.filter(
                event_type=SecurityAuditEvent.EventType.MCP_TOOL_EXECUTED,
                user=self.owner,
            ).exists()
        )
