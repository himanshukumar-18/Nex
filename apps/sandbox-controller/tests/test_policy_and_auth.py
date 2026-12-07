"""Policy, settings, and authentication tests for Sandbox Controller."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from app.core.config import Settings
from app.engine.contracts import CommandProfile, RuntimeProfile, SandboxExecutionRequest
from app.engine.docker_client import DockerEngineClient
from app.engine.policy import (
    NAMESPACE_CLONE_MASK,
    SANDBOX_GID,
    SANDBOX_UID,
    SandboxPolicyError,
    assess_host_capabilities,
    build_command_argv,
    build_container_spec,
    build_sanitized_env,
    load_compact_seccomp_profile,
    resolve_allowed_image,
    validate_seccomp_profile,
)
from app.main import create_app
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.conftest import make_docker_info


def test_request_forbids_raw_docker_fields() -> None:
    """Extra Docker Engine fields must be rejected at schema validation time."""
    with pytest.raises(ValidationError):
        SandboxExecutionRequest(
            run_id="run-1",
            user_id="user-1",
            repository_id="11111111-1111-4111-8111-111111111111",
            privileged=True,  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        SandboxExecutionRequest(
            run_id="run-1",
            user_id="user-1",
            repository_id="11111111-1111-4111-8111-111111111111",
            binds=["/:/host"],  # type: ignore[call-arg]
        )


@pytest.mark.parametrize("bad_path", ["/etc/passwd", "../secret", "a/../b", "foo\\bar", "a\x00b"])
def test_request_rejects_path_traversal(bad_path: str) -> None:
    with pytest.raises(ValidationError):
        SandboxExecutionRequest(
            run_id="run-1",
            user_id="user-1",
            repository_id="11111111-1111-4111-8111-111111111111",
            target_path=bad_path,
        )


def test_command_profile_enforces_safe_argv() -> None:
    req = SandboxExecutionRequest(
        run_id="run-1",
        user_id="user-1",
        repository_id="11111111-1111-4111-8111-111111111111",
        runtime_profile=RuntimeProfile.PYTHON,
        command_profile=CommandProfile.PYTEST,
        extra_args=["tests/unit", "-k", "test_auth"],
    )
    argv = build_command_argv(req)
    assert argv == ["python3", "-m", "pytest", "-q", "--tb=short", "tests/unit", "-k", "test_auth"]


@pytest.mark.parametrize(
    "bad_args",
    [
        ["-c", "import os"],
        ["--eval=1"],
        ["; rm -rf /"],
        ["$(id)"],
        ["../outside"],
        ["/etc/shadow"],
    ],
)
def test_command_profile_rejects_shell_or_eval_injection(bad_args: list[str]) -> None:
    req = SandboxExecutionRequest(
        run_id="run-1",
        user_id="user-1",
        repository_id="11111111-1111-4111-8111-111111111111",
        extra_args=bad_args,
    )
    with pytest.raises(SandboxPolicyError):
        build_command_argv(req)


def test_env_allowlist_strips_secrets_and_defaults_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DJANGO_SECRET_KEY", "super-secret-value")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-key-123")
    monkeypatch.setenv("SAFE_BUILD_FLAG", "1")

    s_default = Settings(app_env="test", internal_service_key="test-key-123")
    env_default = build_sanitized_env(s_default)
    joined_default = "\n".join(env_default)
    assert "DJANGO_SECRET_KEY" not in joined_default
    assert "OPENAI_API_KEY" not in joined_default
    assert "SAFE_BUILD_FLAG" not in joined_default

    s_misconfigured = Settings(
        app_env="test",
        internal_service_key="test-key-123",
        sandbox_env_allowlist=["DJANGO_SECRET_KEY", "OPENAI_API_KEY", "SAFE_BUILD_FLAG"],
    )
    env_filtered = build_sanitized_env(s_misconfigured)
    joined_filtered = "\n".join(env_filtered)
    assert "DJANGO_SECRET_KEY" not in joined_filtered
    assert "OPENAI_API_KEY" not in joined_filtered
    assert "SAFE_BUILD_FLAG=1" in joined_filtered


def test_container_spec_enforces_hardened_flags() -> None:
    settings = Settings(app_env="test", internal_service_key="test-key-123")
    caps = assess_host_capabilities(
        make_docker_info(seccomp=True, apparmor=True, rootless=True),
        settings,
        {"python": True, "node": True},
    )
    req = SandboxExecutionRequest(
        run_id="run-1",
        user_id="user-1",
        repository_id="11111111-1111-4111-8111-111111111111",
    )
    spec, summary = build_container_spec(
        req=req,
        execution_id="exec-12345678",
        image_ref=resolve_allowed_image(req, settings),
        argv=build_command_argv(req),
        settings=settings,
        capabilities=caps,
        workspace_mount={"Type": "volume", "Source": "v", "Target": "/workspace", "ReadOnly": True},
    )
    hc = spec["HostConfig"]
    assert spec["User"] == f"{SANDBOX_UID}:{SANDBOX_GID}"
    assert spec["NetworkDisabled"] is True
    assert hc["Privileged"] is False
    assert hc["CapDrop"] == ["ALL"]
    assert hc["CapAdd"] == []
    assert hc["ReadonlyRootfs"] is True
    assert hc["NetworkMode"] == "none"
    assert hc["PidsLimit"] == 64
    assert hc["Memory"] == hc["MemorySwap"] == 512 * 1024 * 1024
    assert "no-new-privileges:true" in hc["SecurityOpt"]
    assert any(opt.startswith("seccomp=") for opt in hc["SecurityOpt"])
    assert "apparmor=docker-default" in hc["SecurityOpt"]
    assert summary.seccomp_applied is True
    assert summary.apparmor_applied is True
    assert summary.rootless_daemon is True


def test_fail_closed_when_required_capability_missing() -> None:
    settings = Settings(
        app_env="test",
        internal_service_key="test-key-123",
        sandbox_require_apparmor=True,
        sandbox_require_rootless=True,
    )
    caps = assess_host_capabilities(
        make_docker_info(seccomp=True, apparmor=False, rootless=False),
        settings,
        {"python": True},
    )
    assert caps.policy_ready is False
    assert set(caps.missing_required_controls) == {"apparmor", "rootless"}


def test_production_rejects_latest_tag_or_missing_digest() -> None:
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            internal_service_key="strong-prod-key-not-default",
            sandbox_require_image_digest=True,
            sandbox_python_image="nex-sandbox-python:dev",
        )


def test_internal_auth_middleware_blocks_unauthenticated_calls() -> None:
    cfg = Settings(app_env="test", internal_service_key="secret-internal-key")
    app = create_app(settings_override=cfg)
    client = TestClient(app, raise_server_exceptions=False)

    # /health exempt
    assert client.get("/health").status_code == 200

    # /api/v1/sandbox/executions rejected without key or wrong key
    res_missing = client.post(
        "/api/v1/sandbox/executions",
        json={
            "run_id": "run-1",
            "user_id": "user-1",
            "repository_id": "11111111-1111-4111-8111-111111111111",
        },
    )
    assert res_missing.status_code == 401

    res_wrong = client.post(
        "/api/v1/sandbox/executions",
        headers={"X-Internal-Service-Key": "wrong-key"},
        json={
            "run_id": "run-1",
            "user_id": "user-1",
            "repository_id": "11111111-1111-4111-8111-111111111111",
        },
    )
    assert res_wrong.status_code == 403


def test_seccomp_profile_blocks_clone3_and_filters_clone_namespaces() -> None:
    profile = json.loads(load_compact_seccomp_profile())
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"

    allowed_unconditional: set[str] = set()
    clone_rules = []
    clone3_rules = []
    for rule in profile["syscalls"]:
        action = rule.get("action")
        names = rule.get("names", [])
        if action == "SCMP_ACT_ALLOW" and not rule.get("args"):
            allowed_unconditional.update(names)
        if "clone" in names:
            clone_rules.append(rule)
        if "clone3" in names:
            clone3_rules.append(rule)

    for forbidden in ("clone", "clone3", "unshare", "setns"):
        assert forbidden not in allowed_unconditional

    assert len(clone_rules) == 1
    assert clone_rules[0]["action"] == "SCMP_ACT_ALLOW"
    assert clone_rules[0]["args"] == [
        {
            "index": 0,
            "value": NAMESPACE_CLONE_MASK,
            "valueTwo": 0,
            "op": "SCMP_CMP_MASKED_EQ",
        }
    ]
    assert len(clone3_rules) == 1
    assert clone3_rules[0]["action"] == "SCMP_ACT_ERRNO"


@pytest.mark.parametrize(
    "bad_rule",
    [
        {"names": ["clone3"], "action": "SCMP_ACT_ALLOW"},
        {"names": ["clone"], "action": "SCMP_ACT_ALLOW"},
        {"names": ["unshare"], "action": "SCMP_ACT_ALLOW"},
        {"names": ["setns"], "action": "SCMP_ACT_ALLOW"},
    ],
)
def test_validate_seccomp_profile_fails_closed_on_unsafe_rules(bad_rule: dict) -> None:
    with pytest.raises(SandboxPolicyError):
        validate_seccomp_profile(
            {
                "defaultAction": "SCMP_ACT_ERRNO",
                "syscalls": [bad_rule],
            }
        )


def test_production_settings_fail_closed_on_insecure_defaults() -> None:
    digest = "a" * 64
    py_pinned = f"ghcr.io/nex/sandbox-python@sha256:{digest}"
    node_pinned = f"ghcr.io/nex/sandbox-node@sha256:{digest}"

    # Must require digest pinning in production
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            internal_service_key="strong-prod-key-not-default",
            sandbox_require_image_digest=False,
            sandbox_python_image=py_pinned,
            sandbox_node_image=node_pinned,
        )

    # Must require seccomp in production
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            internal_service_key="strong-prod-key-not-default",
            sandbox_require_image_digest=True,
            sandbox_require_seccomp=False,
            sandbox_python_image=py_pinned,
            sandbox_node_image=node_pinned,
        )

    # Must reject :dev mutable image tags in production
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            internal_service_key="strong-prod-key-not-default",
            sandbox_require_image_digest=True,
            sandbox_python_image=f"nex-sandbox-python:dev@sha256:{digest}",
            sandbox_node_image=node_pinned,
        )

    # Must accept fully digest-pinned non-dev production config
    prod = Settings(
        app_env="production",
        internal_service_key="strong-prod-key-not-default",
        sandbox_require_image_digest=True,
        sandbox_require_seccomp=True,
        sandbox_python_image=py_pinned,
        sandbox_node_image=node_pinned,
    )
    assert prod.resolved_image_allowlist()["python"] == py_pinned


def test_remote_docker_host_requires_complete_mtls_and_valid_files(tmp_path: Path) -> None:
    digest = "b" * 64
    py_pinned = f"ghcr.io/nex/sandbox-python@sha256:{digest}"
    node_pinned = f"ghcr.io/nex/sandbox-node@sha256:{digest}"

    # Invalid scheme rejected
    with pytest.raises(ValidationError):
        Settings(
            app_env="test",
            internal_service_key="strong-test-key",
            sandbox_docker_host="http://docker:2375",
        )

    # Missing client cert/key with TLS verify enabled fails closed
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            internal_service_key="strong-prod-key-not-default",
            sandbox_require_image_digest=True,
            sandbox_python_image=py_pinned,
            sandbox_node_image=node_pinned,
            sandbox_docker_host="tcp://sandbox-docker:2376",
            sandbox_docker_tls_verify=True,
            sandbox_docker_tls_ca_cert="/run/secrets/sandbox_tls/ca.pem",
        )

    # Non-existent mTLS files fail closed in production
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            internal_service_key="strong-prod-key-not-default",
            sandbox_require_image_digest=True,
            sandbox_python_image=py_pinned,
            sandbox_node_image=node_pinned,
            sandbox_docker_host="tcp://sandbox-docker:2376",
            sandbox_docker_tls_verify=True,
            sandbox_docker_tls_ca_cert=str(tmp_path / "missing-ca.pem"),
            sandbox_docker_tls_client_cert=str(tmp_path / "missing-cert.pem"),
            sandbox_docker_tls_client_key=str(tmp_path / "missing-key.pem"),
        )

    # Valid ephemeral certs allow constructing mTLS client cleanly
    ca_key = tmp_path / "ca.key"
    ca_cert = tmp_path / "ca.pem"
    cli_key = tmp_path / "client.key"
    cli_cert = tmp_path / "client.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(ca_key),
            "-out",
            str(ca_cert),
            "-days",
            "1",
            "-subj",
            "/CN=nex-test-ca",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(cli_key),
            "-out",
            str(cli_cert),
            "-days",
            "1",
            "-subj",
            "/CN=nex-test-client",
        ],
        check=True,
        capture_output=True,
    )

    prod_mtls = Settings(
        app_env="production",
        internal_service_key="strong-prod-key-not-default",
        sandbox_require_image_digest=True,
        sandbox_python_image=py_pinned,
        sandbox_node_image=node_pinned,
        sandbox_docker_host="tcp://sandbox-docker:2376",
        sandbox_docker_tls_verify=True,
        sandbox_docker_tls_ca_cert=str(ca_cert),
        sandbox_docker_tls_client_cert=str(cli_cert),
        sandbox_docker_tls_client_key=str(cli_key),
    )
    client = DockerEngineClient(prod_mtls)
    assert client is not None
    import asyncio

    asyncio.run(client.close())
