"""Comprehensive tests for Step 16 MCP configuration hardening, encryption, and secret isolation."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from config.settings.base import parse_mcp_list_value
from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from apps.agent_runs.models import AgentRun
from apps.api.middleware import SecretRedactionFilter, redact_sensitive_log_text
from apps.mcp.models import MCPServer, MCPServerCredentialReference
from apps.mcp.serializers import MCPServerSerializer
from apps.mcp.services.credentials import (
    MCPCredentialError,
    configure_server_credential,
    is_blocked_platform_env_var,
    resolve_runtime_credential_payload,
    validate_allowed_host_env_var,
    validate_fernet_key,
    validate_secret_file_path,
)
from apps.mcp.services.policy import MCPPolicyService
from apps.mcp.services.registry import MCPRegistryService, MCPRegistryValidationError
from apps.repositories.models import GitHubInstallation, Repository
from apps.repositories.services.github_app import GitHubAppService

User = get_user_model()


class MCPListParsingConsistencyTests(TestCase):
    """Verify Django config parser accepts JSON and CSV consistently and fails closed on invalid input."""

    def test_json_csv_empty_and_unset_parsing(self) -> None:
        self.assertEqual(
            parse_mcp_list_value(
                '["mcp.example.com", "*.github.com"]',
                field_name="MCP_ALLOWED_HOSTS",
                validate_hosts=True,
            ),
            ["mcp.example.com", "*.github.com"],
        )
        self.assertEqual(
            parse_mcp_list_value("[]", field_name="MCP_ALLOWED_HOSTS", validate_hosts=True),
            [],
        )
        self.assertEqual(
            parse_mcp_list_value(
                " MCP.Example.com. , *.github.com , mcp.example.com ",
                field_name="MCP_ALLOWED_HOSTS",
                validate_hosts=True,
            ),
            ["mcp.example.com", "*.github.com"],
        )
        self.assertEqual(
            parse_mcp_list_value("", field_name="MCP_ALLOWED_HOSTS", validate_hosts=True),
            [],
        )
        self.assertEqual(
            parse_mcp_list_value(
                None,
                field_name="MCP_STDIO_ALLOWED_COMMANDS",
                default=["python3", "uvx"],
            ),
            ["python3", "uvx"],
        )

    def test_malformed_list_values_fail_closed(self) -> None:
        malformed_cases = [
            ('["mcp.example.com"', True),
            ('{"host": "mcp.example.com"}', True),
            ("[123]", True),
            ("mcp.example.com api.example.com", True),
            ('"mcp.example.com', True),
            (",,,", True),
            ("https://mcp.example.com", True),
            ("*", True),
            ("*.", True),
            ("python3;rm", False),
        ]
        for bad_val, validate_hosts in malformed_cases:
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(ValueError):
                    parse_mcp_list_value(
                        bad_val,
                        field_name="TEST_MCP_LIST",
                        validate_hosts=validate_hosts,
                    )


class MCPAllowlistAndSecretIsolationTests(TestCase):
    """Verify host allowlists, STDIO fail-closed rules, Fernet encryption, secret isolation, and log scrubbing."""

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            firebase_uid=f"uid-{uuid.uuid4().hex[:10]}",
            email="admin-cfg@nex.dev",
            role=User.Role.ADMIN,
            display_name="Admin Cfg",
        )
        self.dev = User.objects.create_user(
            firebase_uid=f"uid-{uuid.uuid4().hex[:10]}",
            email="dev-cfg@nex.dev",
            role=User.Role.DEVELOPER,
            display_name="Dev Cfg",
        )

    @override_settings(MCP_ALLOWED_HOSTS=["mcp.example.com", "*.trusted.dev"])
    def test_django_enforces_mcp_allowed_hosts_on_register_and_update(self) -> None:
        with self.assertRaises(MCPRegistryValidationError):
            MCPRegistryService.register_server(
                owner=self.dev,
                name="Disallowed Host",
                slug="disallowed-host",
                transport=MCPServer.Transport.STREAMABLE_HTTP,
                endpoint_url="https://evil.example.net/mcp",
            )

        # Bare apex does not match *.trusted.dev wildcard
        with self.assertRaises(MCPRegistryValidationError):
            MCPRegistryService.register_server(
                owner=self.dev,
                name="Apex Mismatch",
                slug="apex-mismatch",
                transport=MCPServer.Transport.STREAMABLE_HTTP,
                endpoint_url="https://trusted.dev/mcp",
            )

        srv = MCPRegistryService.register_server(
            owner=self.dev,
            name="Allowed Wildcard",
            slug="allowed-wildcard",
            transport=MCPServer.Transport.STREAMABLE_HTTP,
            endpoint_url="https://api.trusted.dev/mcp",
        )
        self.assertEqual(srv.endpoint_url, "https://api.trusted.dev/mcp")

        dev_client = APIClient()
        dev_client.force_authenticate(user=self.dev)
        patch_resp = dev_client.patch(
            f"/api/v1/mcp/servers/{srv.id}/",
            {"endpoint_url": "https://unlisted.dev/mcp"},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, status.HTTP_400_BAD_REQUEST)
        srv.refresh_from_db()
        self.assertEqual(srv.endpoint_url, "https://api.trusted.dev/mcp")

    @override_settings(MCP_STDIO_ALLOWED_COMMANDS=[])
    def test_empty_stdio_allowlist_fails_closed(self) -> None:
        with self.assertRaises(MCPRegistryValidationError):
            MCPRegistryService.register_server(
                owner=self.admin,
                name="Blocked Empty Allowlist",
                slug="blocked-stdio",
                transport=MCPServer.Transport.STDIO,
                command="python3",
            )

    def test_filesystem_adapter_rejects_system_and_secret_roots(self) -> None:
        for bad_dir in ("/", "/etc", "/run/secrets", "/tmp/../etc"):
            with self.assertRaises(MCPRegistryValidationError):
                MCPRegistryService.register_server(
                    owner=self.dev,
                    name="Bad FS Root",
                    slug=f"bad-fs-{uuid.uuid4().hex[:6]}",
                    transport=MCPServer.Transport.INTERNAL_ADAPTER,
                    adapter_name="filesystem",
                    working_dir=bad_dir,
                )

    def test_fernet_validation_and_no_production_fallback(self) -> None:
        valid_key = Fernet.generate_key().decode("ascii")
        self.assertIsInstance(validate_fernet_key(valid_key), Fernet)

        for bad_key in (
            "",
            "changeme",
            "arbitrary-non-fernet-passphrase",
            "unit-test-fernet-seed-key",
            "not-base64-@@@",
        ):
            with self.assertRaises(MCPCredentialError) as ctx:
                validate_fernet_key(bad_key)
            if bad_key:
                self.assertNotIn(bad_key, str(ctx.exception))

        # Even with DEBUG=True, invalid explicit key fails closed instead of hashing
        with override_settings(DEBUG=True, MCP_CREDENTIALS_ENCRYPTION_KEY="bad-explicit-secret-key"):
            with self.assertRaises(MCPCredentialError) as ctx:
                MCPRegistryService.register_server(
                    owner=self.dev,
                    name="Bad Key Dev",
                    slug="bad-key-dev",
                    transport=MCPServer.Transport.STREAMABLE_HTTP,
                    endpoint_url="https://mcp.example.com/v1",
                    credential_payload={
                        "auth_type": "encrypted_token",
                        "raw_secret": "sk-test-token-123",
                    },
                )
            self.assertNotIn("bad-explicit-secret-key", str(ctx.exception))

        # With DEBUG=False and missing key, never fall back to SECRET_KEY
        with override_settings(DEBUG=False, MCP_CREDENTIALS_ENCRYPTION_KEY="", SECRET_KEY="x" * 60):
            with self.assertRaises(MCPCredentialError):
                MCPRegistryService.register_server(
                    owner=self.dev,
                    name="Prod Missing Key",
                    slug="prod-missing-key",
                    transport=MCPServer.Transport.STREAMABLE_HTTP,
                    endpoint_url="https://mcp.example.com/v1",
                    credential_payload={
                        "auth_type": "encrypted_token",
                        "raw_secret": "sk-test-token-123",
                    },
                )

    def test_dedicated_mcp_secrets_dir_isolates_firebase_and_github_keys(self) -> None:
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "run_secrets"
            mcp_dir = root / "mcp"
            root.mkdir()
            mcp_dir.mkdir()

            firebase_key = root / "firebase-service-account.json"
            github_key = root / "github-app-private-key.pem"
            firebase_key.write_text('{"private_key":"secret"}', encoding="utf-8")
            github_key.write_text("-----BEGIN RSA PRIVATE KEY-----\nabc", encoding="utf-8")

            symlink_escape = mcp_dir / "escape.json"
            symlink_escape.symlink_to(firebase_key)

            valid_mcp_secret = mcp_dir / "linear_api_token.txt"
            valid_mcp_secret.write_text("lin_api_secret_987", encoding="utf-8")

            with override_settings(MCP_SECRETS_DIR=str(mcp_dir)):
                for forbidden in (
                    "firebase-service-account.json",  # relative -> non-existent inside mcp/
                    "../firebase-service-account.json",
                    str(firebase_key),
                    str(github_key),
                    str(mcp_dir),
                    "escape.json",
                ):
                    if forbidden == "firebase-service-account.json":
                        # Resolves inside mcp/ where file does not exist
                        resolved = validate_secret_file_path(forbidden)
                        self.assertFalse(resolved.exists())
                        continue
                    with self.assertRaises(MCPCredentialError):
                        validate_secret_file_path(forbidden)

                srv = MCPRegistryService.register_server(
                    owner=self.dev,
                    name="Isolated Secret",
                    slug="isolated-secret",
                    transport=MCPServer.Transport.STREAMABLE_HTTP,
                    endpoint_url="https://mcp.example.com/v1",
                    credential_payload={
                        "auth_type": "secret_file",
                        "secret_path": "linear_api_token.txt",
                    },
                )
                cred = resolve_runtime_credential_payload(srv)
                self.assertEqual(cred["secret_value"], "lin_api_secret_987")

    def test_log_redaction_filter_scrubs_secrets_and_fernet_values(self) -> None:
        fernet_val = Fernet.generate_key().decode("ascii")
        sample = (
            f"100% check encryption_key={fernet_val} "
            "Bearer ghp_1234567890abcdef1234 "
            "dsn=postgres://nex:TopSecretPass@postgres:5432/nex "
            "token=gAAAAABmockCiphertextToken123456789012345"
        )
        redacted = redact_sensitive_log_text(sample)
        self.assertNotIn(fernet_val, redacted)
        self.assertNotIn("ghp_1234567890abcdef1234", redacted)
        self.assertNotIn("TopSecretPass", redacted)
        self.assertNotIn("gAAAAABmockCiphertextToken123456789012345", redacted)

        record = logging.LogRecord(
            name="apps.mcp",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Failure with 100%% token=%s",
            args=("sk-superSecretKeyValue12345",),
            exc_info=None,
        )
        SecretRedactionFilter().filter(record)
        self.assertNotIn("sk-superSecretKeyValue12345", record.getMessage())

    def test_production_settings_startup_validation_for_mcp_encryption_key(self) -> None:
        base_env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings.production",
            "DJANGO_SECRET_KEY": "p" * 64,
            "DJANGO_ALLOWED_HOSTS": "app.nex.dev",
            "RATE_LIMIT_HMAC_SECRET": "r" * 40,
            "INTERNAL_SERVICE_SECRET": "i" * 40,
            "POSTGRES_PASSWORD": "pass",
            "DATABASE_URL": "postgres://nex:pass@postgres:5432/nex",
            "REDIS_URL": "redis://redis:6379/0",
            "MCP_ENABLED": "true",
        }
        backend_dir = str(Path(__file__).resolve().parents[3])

        # 1. Missing encryption key -> exits non-zero
        env_missing = dict(base_env)
        env_missing["MCP_CREDENTIALS_ENCRYPTION_KEY"] = ""
        res_missing = subprocess.run(
            [sys.executable, "-c", "import django; django.setup()"],
            cwd=backend_dir,
            env=env_missing,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertIn("FATAL: MCP_CREDENTIALS_ENCRYPTION_KEY", res_missing.stderr)

        # 2. Invalid non-Fernet encryption key -> exits non-zero without echoing value
        bad_secret = "not-a-fernet-key-do-not-leak-in-stderr-9999"
        env_invalid = dict(base_env)
        env_invalid["MCP_CREDENTIALS_ENCRYPTION_KEY"] = bad_secret
        res_invalid = subprocess.run(
            [sys.executable, "-c", "import django; django.setup()"],
            cwd=backend_dir,
            env=env_invalid,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_invalid.returncode, 0)
        self.assertIn("FATAL: MCP_CREDENTIALS_ENCRYPTION_KEY", res_invalid.stderr)
        self.assertNotIn(bad_secret, res_invalid.stderr)
        self.assertNotIn(bad_secret, res_invalid.stdout)

        # 3. Valid Fernet encryption key -> starts cleanly
        valid_key = Fernet.generate_key().decode("ascii")
        env_valid = dict(base_env)
        env_valid["MCP_CREDENTIALS_ENCRYPTION_KEY"] = valid_key
        res_valid = subprocess.run(
            [sys.executable, "-c", "import django; from django.conf import settings; django.setup(); print(settings.MCP_SECRETS_DIR)"],
            cwd=backend_dir,
            env=env_valid,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_valid.returncode, 0, msg=res_valid.stderr)
        self.assertNotIn(valid_key, res_valid.stdout)
        self.assertNotIn(valid_key, res_valid.stderr)

        # 4. Mandatory even if MCP_ENABLED=false in production
        env_disabled_missing = dict(base_env)
        env_disabled_missing["MCP_ENABLED"] = "false"
        env_disabled_missing["MCP_CREDENTIALS_ENCRYPTION_KEY"] = ""
        res_disabled = subprocess.run(
            [sys.executable, "-c", "import django; django.setup()"],
            cwd=backend_dir,
            env=env_disabled_missing,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_disabled.returncode, 0)
        self.assertIn("FATAL: MCP_CREDENTIALS_ENCRYPTION_KEY", res_disabled.stderr)

    def test_production_settings_validates_hosts_cors_rate_limit_and_db(self) -> None:
        valid_key = Fernet.generate_key().decode("ascii")
        base_env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "config.settings.production",
            "DJANGO_SECRET_KEY": "p" * 64,
            "DJANGO_ALLOWED_HOSTS": "app.nex.dev,api.nex.dev",
            "RATE_LIMIT_HMAC_SECRET": "r" * 40,
            "INTERNAL_SERVICE_SECRET": "i" * 40,
            "POSTGRES_PASSWORD": "pass",
            "DATABASE_URL": "postgres://nex:pass@postgres:5432/nex",
            "REDIS_URL": "redis://redis:6379/0",
            "MCP_CREDENTIALS_ENCRYPTION_KEY": valid_key,
        }
        backend_dir = str(Path(__file__).resolve().parents[3])

        # Missing or placeholder RATE_LIMIT_HMAC_SECRET -> exits non-zero without echoing secret
        for bad_rl in ("", "short", "change-me-generate-with-secrets-token-hex-32"):
            env_bad_rl = {**base_env, "RATE_LIMIT_HMAC_SECRET": bad_rl}
            res = subprocess.run(
                [sys.executable, "-c", "import django; django.setup()"],
                cwd=backend_dir,
                env=env_bad_rl,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("FATAL: RATE_LIMIT_HMAC_SECRET", res.stderr)
            if bad_rl:
                self.assertNotIn(bad_rl, res.stderr)

        # URLs or wildcards in DJANGO_ALLOWED_HOSTS -> exits non-zero
        for bad_hosts in ("http://localhost:3000/", "https://app.nex.dev/api", "*"):
            env_bad_hosts = {**base_env, "DJANGO_ALLOWED_HOSTS": bad_hosts}
            res = subprocess.run(
                [sys.executable, "-c", "import django; django.setup()"],
                cwd=backend_dir,
                env=env_bad_hosts,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("FATAL: DJANGO_ALLOWED_HOSTS", res.stderr)

        # CORS_ALLOWED_ORIGINS defaults to empty [] in production (never localhost)
        env_no_cors = dict(base_env)
        env_no_cors.pop("CORS_ALLOWED_ORIGINS", None)
        res_ok = subprocess.run(
            [
                sys.executable,
                "-c",
                "import django; from django.conf import settings; django.setup(); print(settings.ALLOWED_HOSTS, settings.CORS_ALLOWED_ORIGINS)",
            ],
            cwd=backend_dir,
            env=env_no_cors,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)
        self.assertIn("['app.nex.dev', 'api.nex.dev'] []", res_ok.stdout)

        # Placeholder DB password rejected in production
        env_bad_db = {**base_env, "DATABASE_URL": "postgres://nex:change-me@postgres:5432/nex", "POSTGRES_PASSWORD": "change-me"}
        res_db = subprocess.run(
            [sys.executable, "-c", "import django; django.setup()"],
            cwd=backend_dir,
            env=env_bad_db,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_db.returncode, 0)
        self.assertIn("FATAL: DATABASE_URL", res_db.stderr)


class MCPHostEnvCredentialHardeningTests(TestCase):
    """Verify host env-var credential restrictions, blocked platform secrets, and allowlist enforcement."""

    def setUp(self) -> None:
        self.admin = User.objects.create_user(
            firebase_uid=f"uid-{uuid.uuid4().hex[:10]}",
            email="admin-env@nex.dev",
            role=User.Role.ADMIN,
            display_name="Admin Env",
        )
        self.dev = User.objects.create_user(
            firebase_uid=f"uid-{uuid.uuid4().hex[:10]}",
            email="dev-env@nex.dev",
            role=User.Role.DEVELOPER,
            display_name="Dev Env",
        )
        self.dev_client = APIClient()
        self.dev_client.force_authenticate(user=self.dev)
        self.admin_client = APIClient()
        self.admin_client.force_authenticate(user=self.admin)

    @override_settings(MCP_ALLOWED_ENV_VARS=["LINEAR_MCP_TOKEN", "SENTRY_TOKEN"])
    def test_non_admin_cannot_configure_bearer_header_or_stdio_env_refs(self) -> None:
        # 1. bearer_env denied via service and public POST API
        with self.assertRaises(MCPCredentialError):
            MCPRegistryService.register_server(
                owner=self.dev,
                name="Dev Bearer Env",
                slug="dev-bearer-env",
                transport=MCPServer.Transport.STREAMABLE_HTTP,
                endpoint_url="https://mcp.example.com/v1",
                credential_payload={"auth_type": "bearer_env", "env_var_name": "LINEAR_MCP_TOKEN"},
            )

        resp_bearer = self.dev_client.post(
            "/api/v1/mcp/servers/",
            {
                "name": "Dev Bearer API",
                "slug": "dev-bearer-api",
                "transport": MCPServer.Transport.STREAMABLE_HTTP,
                "endpoint_url": "https://mcp.example.com/v1",
                "credential": {"auth_type": "bearer_env", "env_var_name": "LINEAR_MCP_TOKEN"},
            },
            format="json",
        )
        self.assertEqual(resp_bearer.status_code, status.HTTP_400_BAD_REQUEST)

        # 2. header_env denied via service and PATCH API
        srv = MCPRegistryService.register_server(
            owner=self.dev,
            name="Dev Safe Server",
            slug="dev-safe-server",
            transport=MCPServer.Transport.STREAMABLE_HTTP,
            endpoint_url="https://mcp.example.com/v1",
        )
        with self.assertRaises(MCPCredentialError):
            configure_server_credential(
                server=srv,
                auth_type="header_env",
                env_var_name="SENTRY_TOKEN",
                header_name="X-API-Key",
                actor=self.dev,
            )

        resp_header = self.dev_client.patch(
            f"/api/v1/mcp/servers/{srv.id}/",
            {"credential": {"auth_type": "header_env", "env_var_name": "SENTRY_TOKEN"}},
            format="json",
        )
        self.assertEqual(resp_header.status_code, status.HTTP_400_BAD_REQUEST)

        # 3. env_var_mappings denied for non-admin
        with self.assertRaises(MCPCredentialError):
            configure_server_credential(
                server=srv,
                auth_type="none",
                env_var_mappings={"LINEAR_API_KEY": "LINEAR_MCP_TOKEN"},
                actor=self.dev,
            )

    @override_settings(
        MCP_ALLOWED_ENV_VARS=[
            "DJANGO_SECRET_KEY",
            "INTERNAL_SERVICE_SECRET",
            "MCP_CREDENTIALS_ENCRYPTION_KEY",
            "DATABASE_URL",
            "POSTGRES_PASSWORD",
            "REDIS_PASSWORD",
            "OPENAI_API_KEY",
            "GITHUB_APP_PRIVATE_KEY",
            "FIREBASE_CREDENTIALS_JSON",
        ]
    )
    def test_admin_cannot_reference_blocked_platform_secrets_even_if_allowlisted(self) -> None:
        blocked_vars = [
            "DJANGO_SECRET_KEY",
            "INTERNAL_SERVICE_SECRET",
            "MCP_CREDENTIALS_ENCRYPTION_KEY",
            "DATABASE_URL",
            "POSTGRES_PASSWORD",
            "REDIS_PASSWORD",
            "OPENAI_API_KEY",
            "GITHUB_APP_PRIVATE_KEY",
            "FIREBASE_CREDENTIALS_JSON",
        ]
        for env_name in blocked_vars:
            with self.subTest(env_name=env_name):
                self.assertTrue(is_blocked_platform_env_var(env_name))
                with self.assertRaises(MCPCredentialError):
                    validate_allowed_host_env_var(env_name, actor=self.admin, require_admin=True)
                with self.assertRaises(MCPCredentialError):
                    MCPRegistryService.register_server(
                        owner=self.admin,
                        name=f"Leak {env_name}",
                        slug=f"leak-{env_name.lower()[:20]}",
                        transport=MCPServer.Transport.STREAMABLE_HTTP,
                        endpoint_url="https://mcp.example.com/v1",
                        credential_payload={"auth_type": "bearer_env", "env_var_name": env_name},
                    )

    @override_settings(MCP_ALLOWED_ENV_VARS=[])
    def test_empty_allowlist_blocks_unlisted_env_vars_for_admin(self) -> None:
        with self.assertRaises(MCPCredentialError):
            MCPRegistryService.register_server(
                owner=self.admin,
                name="Unlisted Env",
                slug="unlisted-env",
                transport=MCPServer.Transport.STREAMABLE_HTTP,
                endpoint_url="https://mcp.example.com/v1",
                credential_payload={"auth_type": "bearer_env", "env_var_name": "LINEAR_MCP_TOKEN"},
            )

        with override_settings(MCP_ALLOWED_ENV_VARS=["OTHER_ALLOWED_VAR"]):
            with self.assertRaises(MCPCredentialError):
                MCPRegistryService.register_server(
                    owner=self.admin,
                    name="Mismatched Env",
                    slug="mismatched-env",
                    transport=MCPServer.Transport.STREAMABLE_HTTP,
                    endpoint_url="https://mcp.example.com/v1",
                    credential_payload={"auth_type": "bearer_env", "env_var_name": "LINEAR_MCP_TOKEN"},
                )

    @override_settings(MCP_ALLOWED_ENV_VARS=["LINEAR_MCP_TOKEN", "SENTRY_MCP_SECRET"])
    def test_allowlisted_env_var_works_for_admin_and_never_leaks_value(self) -> None:
        secret_val = "lin_secret_super_sensitive_999"
        with patch.dict(os.environ, {"LINEAR_MCP_TOKEN": secret_val, "SENTRY_MCP_SECRET": "sentry_456"}):
            srv = MCPRegistryService.register_server(
                owner=self.admin,
                name="Admin Linear MCP",
                slug="admin-linear-mcp",
                transport=MCPServer.Transport.STREAMABLE_HTTP,
                endpoint_url="https://mcp.example.com/v1",
                credential_payload={
                    "auth_type": "bearer_env",
                    "env_var_name": "LINEAR_MCP_TOKEN",
                    "env_var_mappings": {"SENTRY_TOKEN": "SENTRY_MCP_SECRET"},
                },
            )
            resolved = resolve_runtime_credential_payload(srv)
            self.assertEqual(resolved["secret_value"], secret_val)
            self.assertEqual(resolved["env_vars"], {"SENTRY_TOKEN": "sentry_456"})

            # Serialized server metadata must never expose raw env secret
            serialized = str(MCPServerSerializer(srv).data)
            self.assertNotIn(secret_val, serialized)
            self.assertNotIn("sentry_456", serialized)

            # Even if a server record already exists in DB, runtime resolution fails closed if:
            # (a) owner loses admin role, or (b) var is removed from MCP_ALLOWED_ENV_VARS
            srv.owner = self.dev
            srv.save(update_fields=["owner"])
            with self.assertRaises(MCPCredentialError) as ctx_role:
                resolve_runtime_credential_payload(srv)
            self.assertNotIn(secret_val, str(ctx_role.exception))

            srv.owner = self.admin
            srv.save(update_fields=["owner"])
            with override_settings(MCP_ALLOWED_ENV_VARS=[]):
                with self.assertRaises(MCPCredentialError) as ctx_allow:
                    resolve_runtime_credential_payload(srv)
                self.assertNotIn(secret_val, str(ctx_allow.exception))

    def test_runtime_resolve_blocks_crafted_non_admin_or_platform_db_record(self) -> None:
        srv = MCPRegistryService.register_server(
            owner=self.dev,
            name="Crafted Legacy",
            slug="crafted-legacy",
            transport=MCPServer.Transport.STREAMABLE_HTTP,
            endpoint_url="https://mcp.example.com/v1",
        )
        MCPServerCredentialReference.objects.update_or_create(
            server=srv,
            defaults={
                "auth_type": MCPServerCredentialReference.AuthType.BEARER_ENV,
                "env_var_name": "DJANGO_SECRET_KEY",
            },
        )
        with override_settings(MCP_ALLOWED_ENV_VARS=["DJANGO_SECRET_KEY"]):
            with patch.dict(os.environ, {"DJANGO_SECRET_KEY": "do-not-exfiltrate-me"}):
                with self.assertRaises(MCPCredentialError) as ctx:
                    resolve_runtime_credential_payload(srv)
                self.assertNotIn("do-not-exfiltrate-me", str(ctx.exception))

    def test_existing_encrypted_token_and_arbitrary_working_dir_rejection(self) -> None:
        fernet_key = Fernet.generate_key().decode("ascii")
        with override_settings(MCP_CREDENTIALS_ENCRYPTION_KEY=fernet_key):
            srv = MCPRegistryService.register_server(
                owner=self.dev,
                name="Encrypted Dev Server",
                slug="encrypted-dev-srv",
                transport=MCPServer.Transport.STREAMABLE_HTTP,
                endpoint_url="https://mcp.example.com/v1",
                credential_payload={"auth_type": "encrypted_token", "raw_secret": "sk-user-owned-123"},
            )
            resolved = resolve_runtime_credential_payload(srv)
            self.assertEqual(resolved["secret_value"], "sk-user-owned-123")

        for custom_dir in ("/tmp/my-repo", "/workspaces/repo-1", "/app"):
            with self.assertRaises(MCPRegistryValidationError):
                MCPRegistryService.register_server(
                    owner=self.admin,
                    name="Custom Working Dir",
                    slug=f"custom-wd-{uuid.uuid4().hex[:6]}",
                    transport=MCPServer.Transport.INTERNAL_ADAPTER,
                    adapter_name="filesystem",
                    working_dir=custom_dir,
                )


class MCPGitHubIsolationAndTokenRefreshTests(TestCase):
    """Verify GitHub App token expiry/refresh, repo scoping, and InternalRepositoryIntelligenceView hardening."""

    def setUp(self) -> None:
        cache.clear()
        self.owner = User.objects.create_user(
            firebase_uid=f"uid-{uuid.uuid4().hex[:10]}",
            email="gh-owner@nex.dev",
            role=User.Role.DEVELOPER,
            display_name="ghowner",
        )
        self.other = User.objects.create_user(
            firebase_uid=f"uid-{uuid.uuid4().hex[:10]}",
            email="gh-other@nex.dev",
            role=User.Role.DEVELOPER,
            display_name="ghother",
        )
        self.admin = User.objects.create_user(
            firebase_uid=f"uid-{uuid.uuid4().hex[:10]}",
            email="gh-admin@nex.dev",
            role=User.Role.ADMIN,
            display_name="ghadmin",
        )

        self.inst_a = GitHubInstallation.objects.create(
            user=self.owner,
            installation_id=88101,
            account_login="ghowner-org",
        )
        self.inst_b = GitHubInstallation.objects.create(
            user=self.other,
            installation_id=88202,
            account_login="ghother-org",
        )
        self.repo_a = Repository.objects.create(
            installation=self.inst_a,
            owner=self.owner,
            github_repo_id=991001,
            name="alpha",
            full_name="ghowner/alpha",
            owner_login="ghowner",
            html_url="https://github.com/ghowner/alpha",
            clone_url="https://github.com/ghowner/alpha.git",
        )
        self.repo_b = Repository.objects.create(
            installation=self.inst_b,
            owner=self.other,
            github_repo_id=992002,
            name="beta",
            full_name="ghother/beta",
            owner_login="ghother",
            html_url="https://github.com/ghother/beta",
            clone_url="https://github.com/ghother/beta.git",
        )
        self.run_a = AgentRun.objects.create(user=self.owner, repository=self.repo_a, command="inspect")
        self.run_b = AgentRun.objects.create(user=self.other, repository=self.repo_b, command="inspect")

    def test_github_installation_token_with_expiry_caches_and_refreshes(self) -> None:
        exp_first = (datetime.now(UTC) + timedelta(minutes=50)).isoformat().replace("+00:00", "Z")
        exp_second = (datetime.now(UTC) + timedelta(minutes=55)).isoformat().replace("+00:00", "Z")

        resp_1 = MagicMock(status_code=201, is_error=False)
        resp_1.json.return_value = {"token": "ghs_first_token_111", "expires_at": exp_first}
        resp_2 = MagicMock(status_code=201, is_error=False)
        resp_2.json.return_value = {"token": "ghs_refreshed_token_222", "expires_at": exp_second}

        with (
            patch.object(GitHubAppService, "generate_app_jwt", return_value="jwt-test"),
            patch("apps.repositories.services.github_app.httpx.Client") as mock_client_cls,
        ):
            mock_client = mock_client_cls.return_value.__enter__.return_value
            mock_client.post.side_effect = [resp_1, resp_2]

            tok1, dt1 = GitHubAppService.get_installation_token_with_expiry(88101)
            self.assertEqual(tok1, "ghs_first_token_111")
            self.assertGreater(dt1, datetime.now(UTC) + timedelta(minutes=40))

            # Cached token reused without second HTTP POST
            tok1_cached, _ = GitHubAppService.get_installation_token_with_expiry(88101)
            self.assertEqual(tok1_cached, "ghs_first_token_111")
            self.assertEqual(mock_client.post.call_count, 1)

            # force_refresh issues new token immediately
            tok2, dt2 = GitHubAppService.get_installation_token_with_expiry(88101, force_refresh=True)
            self.assertEqual(tok2, "ghs_refreshed_token_222")
            self.assertGreater(dt2, dt1)
            self.assertEqual(mock_client.post.call_count, 2)

            # Simulated near-expiry in Redis forces refresh without force_refresh=True
            cache.set("github:token_exp:88101", datetime.now(UTC).timestamp() + 10.0, timeout=60)
            resp_3 = MagicMock(status_code=201, is_error=False)
            resp_3.json.return_value = {"token": "ghs_expiring_refresh_333", "expires_at": exp_second}
            mock_client.post.side_effect = [resp_3]
            tok3, _ = GitHubAppService.get_installation_token_with_expiry(88101)
            self.assertEqual(tok3, "ghs_expiring_refresh_333")

    def test_github_policy_scope_and_runtime_config_endpoint(self) -> None:
        gh_srv = MCPRegistryService.register_server(
            owner=self.admin,
            name="GitHub Builtin",
            slug="github",
            transport=MCPServer.Transport.INTERNAL_ADAPTER,
            adapter_name="github",
            is_builtin=True,
            credential_payload={"auth_type": "github_app"},
        )
        MCPRegistryService.sync_discovered_tools(
            server=gh_srv,
            tools_payload=[
                {
                    "name": "get_repository_intelligence",
                    "input_schema": {"type": "object", "properties": {"repository_id": {"type": "string"}}},
                    "schema_fingerprint": "fp-gh-intel",
                    "risk_level": "read",
                },
                {
                    "name": "list_pull_requests",
                    "input_schema": {"type": "object", "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}}},
                    "schema_fingerprint": "fp-gh-prs",
                    "risk_level": "read",
                },
            ],
        )

        # AgentRun required for get_repository_intelligence
        denied_no_run = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.get_repository_intelligence",
            repository_id=str(self.repo_a.id),
        )
        self.assertFalse(denied_no_run["allowed"])
        self.assertIn("authorized AgentRun", denied_no_run["reason"])

        # Cross-user repository denied on list_pull_requests
        denied_cross_repo = MCPPolicyService.authorize_execution(
            user=self.owner,
            namespaced_tool_name="mcp.github.list_pull_requests",
            repository_id=str(self.repo_b.id),
        )
        self.assertFalse(denied_cross_repo["allowed"])

        exp_dt = datetime.now(UTC) + timedelta(minutes=45)
        internal_client = APIClient()
        headers = {"HTTP_X_INTERNAL_SERVICE_KEY": settings.INTERNAL_SERVICE_SECRET}

        with patch.object(
            GitHubAppService,
            "get_installation_token_with_expiry",
            return_value=("ghs_scoped_tok_777", exp_dt),
        ) as mock_get_tok:
            # Authorized run + repo returns authoritative authorized_context
            ok = MCPPolicyService.authorize_execution(
                user=self.owner,
                namespaced_tool_name="mcp.github.get_repository_intelligence",
                agent_run_id=str(self.run_a.id),
                repository_id=str(self.repo_a.id),
            )
            self.assertTrue(ok["allowed"])
            self.assertEqual(ok["authorized_context"]["repository_id"], str(self.repo_a.id))
            self.assertEqual(ok["authorized_context"]["repository_full_name"], "ghowner/alpha")
            self.assertEqual(ok["authorized_context"]["run_id"], str(self.run_a.id))

            # Internal runtime-config endpoint enforces ownership & propagates expires_at + force_refresh
            mock_get_tok.reset_mock()
            resp_ok = internal_client.get(
                f"/api/v1/internal/mcp/servers/{gh_srv.id}/runtime-config/"
                f"?user_id={self.owner.id}&repository_id={self.repo_a.id}&force_refresh=true",
                **headers,
            )
            self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
            data = resp_ok.json()
            self.assertEqual(data["repository_id"], str(self.repo_a.id))
            self.assertEqual(data["repository_full_name"], "ghowner/alpha")
            self.assertEqual(data["credential"]["secret_value"], "ghs_scoped_tok_777")
            self.assertEqual(data["credential"]["expires_at"], exp_dt.isoformat())
            mock_get_tok.assert_called_once_with(self.inst_a.installation_id, force_refresh=True)

            resp_cross = internal_client.get(
                f"/api/v1/internal/mcp/servers/{gh_srv.id}/runtime-config/"
                f"?user_id={self.owner.id}&repository_id={self.repo_b.id}",
                **headers,
            )
            self.assertEqual(resp_cross.status_code, status.HTTP_403_FORBIDDEN)

    def test_internal_repository_intelligence_enforces_mcp_run_and_user_isolation(self) -> None:
        internal_client = APIClient()
        headers = {"HTTP_X_INTERNAL_SERVICE_KEY": settings.INTERNAL_SERVICE_SECRET}

        # Missing run_id / user_id when source=mcp -> 403
        resp_missing_ctx = internal_client.get(
            f"/api/v1/internal/repositories/{self.repo_b.id}/intelligence/?source=mcp",
            **headers,
        )
        self.assertEqual(resp_missing_ctx.status_code, status.HTTP_403_FORBIDDEN)

        resp_missing_user = internal_client.get(
            f"/api/v1/internal/repositories/{self.repo_a.id}/intelligence/?source=mcp&run_id={self.run_a.id}",
            **headers,
        )
        self.assertEqual(resp_missing_user.status_code, status.HTTP_403_FORBIDDEN)

        # Cross-repo access with owner's user/run -> 403
        resp_cross_run = internal_client.get(
            f"/api/v1/internal/repositories/{self.repo_b.id}/intelligence/"
            f"?source=mcp&run_id={self.run_a.id}&user_id={self.owner.id}",
            **headers,
        )
        self.assertEqual(resp_cross_run.status_code, status.HTTP_403_FORBIDDEN)

        # Wrong user passing repo_b's run_b -> 403
        resp_wrong_user = internal_client.get(
            f"/api/v1/internal/repositories/{self.repo_b.id}/intelligence/"
            f"?source=mcp&run_id={self.run_b.id}&user_id={self.owner.id}",
            **headers,
        )
        self.assertEqual(resp_wrong_user.status_code, status.HTTP_403_FORBIDDEN)

        # Authorized run + user + repo -> 200
        with patch(
            "apps.repositories.views.get_repository_intelligence_overview",
            return_value={"repository_id": str(self.repo_a.id), "stats": {"total_files": 3}},
        ):
            resp_ok = internal_client.get(
                f"/api/v1/internal/repositories/{self.repo_a.id}/intelligence/"
                f"?source=mcp&run_id={self.run_a.id}&user_id={self.owner.id}",
                **headers,
            )
            self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)
            self.assertEqual(resp_ok.json()["repository_id"], str(self.repo_a.id))

