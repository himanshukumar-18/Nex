"""
NEX Agent Runtime — Configuration Unit Tests.
"""

import pytest
from app.core.config import Settings
from pydantic import ValidationError


def test_default_settings():
    """Verify default configuration values."""
    s = Settings()
    assert s.app_name == "NEX Agent Runtime"
    assert s.app_version == "0.1.0"
    assert s.app_env in ["development", "production", "test"]
    assert s.backend_url.startswith("http")
    assert s.redis_url.startswith("redis")
    assert s.backend_timeout_seconds > 0
    assert s.redis_connect_timeout_seconds > 0
    assert s.max_request_body_size_bytes >= 1024


def test_invalid_backend_url():
    """Verify that an invalid backend_url scheme raises ValidationError."""
    with pytest.raises(ValidationError) as exc:
        Settings(backend_url="ftp://backend:8000")
    assert "backend_url must start with http:// or https://" in str(exc.value)


def test_invalid_redis_url():
    """Verify that an invalid redis_url scheme raises ValidationError."""
    with pytest.raises(ValidationError) as exc:
        Settings(redis_url="postgres://redis:6379/1")
    assert "redis_url must start with redis:// or rediss://" in str(exc.value)


def test_invalid_timeouts():
    """Verify that non-positive timeouts raise ValidationError."""
    with pytest.raises(ValidationError) as exc:
        Settings(backend_timeout_seconds=0.0)
    assert "Timeouts must be strictly positive" in str(exc.value)

    with pytest.raises(ValidationError) as exc:
        Settings(redis_connect_timeout_seconds=-1.0)
    assert "Timeouts must be strictly positive" in str(exc.value)


def test_invalid_body_size():
    """Verify that a body size limit below 1024 bytes is rejected."""
    with pytest.raises(ValidationError) as exc:
        Settings(max_request_body_size_bytes=500)
    assert "max_request_body_size_bytes must be at least 1024" in str(exc.value)


def test_mcp_list_settings_json_csv_and_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify JSON array, CSV, empty, and unset list settings parse consistently."""
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", '["mcp.example.com", "*.github.com"]')
    monkeypatch.setenv("MCP_STDIO_ALLOWED_COMMANDS", " python3 , uvx , python3 ")
    monkeypatch.setenv("MCP_BROWSER_ALLOWED_DOMAINS", "")
    monkeypatch.setenv("MCP_DATABASE_READONLY_URL", "")
    monkeypatch.setenv("MCP_DOCKER_PROXY_URL", "   ")

    s = Settings(_env_file=None)
    assert s.mcp_allowed_hosts == ["mcp.example.com", "*.github.com"]
    assert s.mcp_stdio_allowed_commands == ["python3", "uvx"]
    assert s.mcp_browser_allowed_domains == []
    assert s.mcp_database_readonly_url is None
    assert s.mcp_docker_proxy_url is None


def test_mcp_list_settings_unset_uses_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset MCP list vars retain secure defaults."""
    for var in (
        "MCP_ALLOWED_HOSTS",
        "MCP_STDIO_ALLOWED_COMMANDS",
        "MCP_BROWSER_ALLOWED_DOMAINS",
        "MCP_DATABASE_READONLY_URL",
        "MCP_DOCKER_PROXY_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    s = Settings(_env_file=None)
    assert s.mcp_allowed_hosts == []
    assert s.mcp_browser_allowed_domains == []
    assert s.mcp_stdio_allowed_commands == ["python", "python3", "uvx", "npx", "node"]
    assert s.mcp_database_readonly_url is None
    assert s.mcp_docker_proxy_url is None


@pytest.mark.parametrize(
    ("env_var", "bad_value"),
    [
        ("MCP_ALLOWED_HOSTS", '["mcp.example.com"'),
        ("MCP_ALLOWED_HOSTS", '{"host": "mcp.example.com"}'),
        ("MCP_ALLOWED_HOSTS", "[123, true]"),
        ("MCP_ALLOWED_HOSTS", "mcp.example.com api.example.com"),
        ("MCP_ALLOWED_HOSTS", '"mcp.example.com'),
        ("MCP_ALLOWED_HOSTS", ",,,"),
        ("MCP_ALLOWED_HOSTS", "https://mcp.example.com"),
        ("MCP_ALLOWED_HOSTS", "*"),
        ("MCP_BROWSER_ALLOWED_DOMAINS", "*. "),
        ("MCP_STDIO_ALLOWED_COMMANDS", '["python3"'),
        ("MCP_STDIO_ALLOWED_COMMANDS", "python3;rm"),
    ],
)
def test_mcp_list_settings_reject_malformed_values(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    bad_value: str,
) -> None:
    """Malformed JSON, CSV, or invalid host/command patterns must fail closed."""
    monkeypatch.setenv(env_var, bad_value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_mcp_docker_proxy_url_requires_http_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-HTTP scheme for optional Docker proxy URL fails closed."""
    monkeypatch.setenv("MCP_DOCKER_PROXY_URL", "unix:///var/run/docker.sock")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_nex_workspace_root_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """NEX_WORKSPACE_ROOT allows safe absolute roots and rejects traversal or system/secret directories."""
    monkeypatch.setenv("NEX_WORKSPACE_ROOT", "/workspaces")
    assert Settings(_env_file=None).nex_workspace_root == "/workspaces"

    monkeypatch.setenv("NEX_WORKSPACE_ROOT", "/srv/nex-workspaces")
    assert Settings(_env_file=None).nex_workspace_root == "/srv/nex-workspaces"

    for bad_root in ("", "workspaces", "/workspaces/../etc", "/", "/etc", "/run/secrets", "/var/run"):
        monkeypatch.setenv("NEX_WORKSPACE_ROOT", bad_root)
        with pytest.raises(ValidationError, match="NEX_WORKSPACE_ROOT|System"):
            Settings(_env_file=None)


