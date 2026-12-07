"""Policy, settings, and authentication tests for Sandbox Controller."""

from __future__ import annotations

import pytest
from app.core.config import Settings
from app.engine.contracts import CommandProfile, RuntimeProfile, SandboxExecutionRequest
from app.engine.policy import (
    SANDBOX_GID,
    SANDBOX_UID,
    SandboxPolicyError,
    assess_host_capabilities,
    build_command_argv,
    build_container_spec,
    build_sanitized_env,
    resolve_allowed_image,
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
