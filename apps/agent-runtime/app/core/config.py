"""
NEX Agent Runtime — Application Configuration.

All settings are loaded from environment variables and validated at startup
using Pydantic Settings. Production environments strictly disallow insecure
or missing settings.
"""

import json
from typing import Annotated, Any, Literal

from pydantic import SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def parse_mcp_list_setting(
    raw_value: Any,
    *,
    field_name: str,
    default: list[str] | None = None,
    validate_hosts: bool = False,
) -> list[str]:
    """Parse a JSON array or CSV list setting consistently, failing closed on malformed input."""
    if raw_value is None:
        items: list[Any] = list(default or [])
    elif isinstance(raw_value, (list, tuple)):
        items = list(raw_value)
    elif isinstance(raw_value, str):
        trimmed = raw_value.strip()
        if not trimmed:
            return []
        if trimmed.startswith("{") or (trimmed.startswith("[") != trimmed.endswith("]")):
            raise ValueError(
                f"Malformed list syntax for {field_name}; expected a JSON string array or comma-separated list."
            )
        if trimmed.startswith("["):
            try:
                parsed = json.loads(trimmed)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Malformed JSON array for {field_name}: {exc.msg}") from None
            if not isinstance(parsed, list) or any(not isinstance(item, str) for item in parsed):
                raise ValueError(f"{field_name} JSON value must be an array of strings.")
            items = parsed
        else:
            if any(ch in trimmed for ch in '[]{}";\x00\n\r\''):
                raise ValueError(f"Malformed characters in list configuration for {field_name}.")
            raw_parts = [part.strip() for part in trimmed.split(",")]
            if all(not part for part in raw_parts):
                raise ValueError(f"Malformed empty comma list for {field_name}.")
            items = [part for part in raw_parts if part]
    else:
        raise ValueError(f"Invalid type for {field_name}; expected list or string.")

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw_item in items:
        if not isinstance(raw_item, str):
            raise ValueError(f"{field_name} entries must be strings.")
        item = raw_item.strip()
        if not item:
            continue
        if any(ch.isspace() or ch in '[]{}";\x00\n\r\'' for ch in item):
            raise ValueError(
                f"Invalid entry in {field_name}; entries cannot contain whitespace, quotes, or brackets."
            )
        if validate_hosts:
            host_item = item.lower().rstrip(".")
            if not host_item or "://" in host_item or "/" in host_item or host_item in ("*", "*."):
                raise ValueError(f"Invalid host allowlist entry '{item}' in {field_name}.")
            item = host_item
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    return cleaned


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application metadata & environment
    app_name: str = "NEX Agent Runtime"
    app_version: str = "0.1.0"
    app_env: Literal["development", "production", "test"] = "development"
    app_debug: bool = False

    # API Documentation (disabled by default in internal service)
    docs_enabled: bool = False
    api_prefix: str = "/api/v1"

    # Backend service (internal Docker network DNS)
    backend_url: str = "http://backend:8000"
    backend_timeout_seconds: float = 10.0

    # Redis configuration (isolated runtime DB 1)
    redis_url: str = "redis://redis:6379/1"
    redis_connect_timeout_seconds: float = 2.0
    redis_socket_timeout_seconds: float = 2.0
    redis_max_connections: int = 50

    # Security & resource boundaries
    max_request_body_size_bytes: int = 10 * 1024 * 1024  # 10 MB bound
    cors_origins: list[str] = []

    # Inter-Service Authentication (Django Backend -> FastAPI Agent Runtime)
    internal_service_secret: str = "change-me-internal-service-secret-development"
    internal_service_secret_fallback: str | None = None

    # Execution Coordinator Boundaries & Timeouts (Phase 2)
    default_execution_timeout_seconds: float = 300.0
    min_execution_timeout_seconds: float = 5.0
    max_execution_timeout_seconds: float = 1800.0
    cancellation_grace_period_seconds: float = 10.0
    execution_lease_ttl_seconds: int = 60
    execution_lease_renewal_interval_seconds: float = 15.0
    terminal_cache_ttl_seconds: int = 3600

    # ---------------------------------------------------------------------------
    # Phase 3 — LLM Provider Configuration
    # ---------------------------------------------------------------------------

    # Which LLM provider to use: openai | anthropic | mock
    # Defaults to "mock" — safe in development and tests (no API key required).
    # In production set to "openai" or "anthropic" and supply the matching key.
    llm_provider: Literal["openai", "anthropic", "mock"] = "mock"

    # Default model name used when no command-specific override is set.
    llm_model_default: str = "gpt-4o-mini"

    # Per-command model overrides (Phase 4+ workflows can override per command).
    llm_model_inspect: str = "gpt-4o-mini"
    llm_model_review: str = "gpt-4o-mini"
    llm_model_fix: str = "gpt-4o"
    llm_model_test: str = "gpt-4o-mini"
    llm_model_security: str = "gpt-4o"

    # Task-specific model selection (Step 13 Centralized LLM Integration)
    llm_model_repository_understanding: str = "gpt-4o-mini"
    llm_model_planning: str = "gpt-4o"
    llm_model_code_generation: str = "gpt-4o"
    llm_model_debugging: str = "gpt-4o"
    llm_model_verification: str = "gpt-4o-mini"

    # Explicit fallback model (None by default; NO silent model fallback is allowed)
    llm_fallback_model: str | None = None

    # Provider API keys — stored as SecretStr to prevent accidental logging.
    # NEVER log, print, or include in error messages.
    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None

    # LLM generation & reliability parameters
    llm_max_tokens: int = 4096
    llm_temperature: float = 0.0
    llm_request_timeout_seconds: float = 30.0
    llm_max_retries: int = 2
    llm_retry_backoff_factor: float = 1.5
    llm_max_retry_delay_seconds: float = 10.0

    # Graph execution boundaries & safety
    graph_recursion_limit: int = 50
    max_context_bytes: int = 512 * 1024

    # ---------------------------------------------------------------------------
    # Step 14 — Repository Intelligence & Semantic Embedding Configuration
    # ---------------------------------------------------------------------------

    # Embedding model name (OpenAI text-embedding-3-small is default 1536-dim)
    llm_model_embedding: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    embedding_batch_size: int = 64
    embedding_max_retries: int = 2

    # Real OpenAI integration tests opt-in flag (disabled by default in CI/CD)
    run_real_openai_tests: bool = False

    # ---------------------------------------------------------------------------
    # Phase 3 — LangGraph Checkpoint Configuration
    # ---------------------------------------------------------------------------

    # PostgreSQL DSN for LangGraph checkpoint persistence.
    # Uses the same `nex` database as Django (different tables with langgraph_ prefix).
    # Required in Docker when checkpoint_enabled=True.
    # Stored as SecretStr — contains DB credentials.
    checkpoint_database_url: SecretStr | None = None

    # Table prefix for LangGraph checkpoint tables in PostgreSQL.
    # Default "langgraph_" creates: langgraph_checkpoints, langgraph_checkpoint_blobs, etc.
    checkpoint_table_prefix: str = "langgraph_"

    # Set False to use MemorySaver instead of PostgreSQL (unit tests only).
    # Loses state on restart — never set False in production.
    checkpoint_enabled: bool = True

    # ---------------------------------------------------------------------------
    # Step 16 — MCP Tool System Configuration
    # ---------------------------------------------------------------------------

    mcp_enabled: bool = True
    mcp_allow_stdio: bool = False
    mcp_stdio_allowed_commands: Annotated[list[str], NoDecode] = ["python", "python3", "uvx", "npx", "node"]
    mcp_require_https: bool = True
    mcp_allow_localhost: bool = False
    mcp_allowed_hosts: Annotated[list[str], NoDecode] = []
    mcp_max_connections: int = 16
    mcp_connect_timeout_seconds: float = 10.0
    mcp_tool_timeout_seconds: float = 30.0
    mcp_max_tool_calls_per_run: int = 15
    mcp_max_consecutive_failures: int = 3
    mcp_max_response_bytes: int = 64 * 1024
    mcp_max_schema_bytes: int = 32 * 1024
    mcp_database_readonly_url: SecretStr | None = None
    mcp_docker_proxy_url: str | None = None
    mcp_browser_allowed_domains: Annotated[list[str], NoDecode] = []
    nex_workspace_root: str = "/workspaces"
    # Step 18.5 — Controlled Coding Agent Writable Workspace Root
    nex_coding_workspace_root: str = "/coding-workspaces"
    nex_coding_workspace_max_files: int = 5000
    nex_coding_workspace_max_bytes: int = 100 * 1024 * 1024
    coding_patch_approval_ttl_seconds: int = 900

    # ---------------------------------------------------------------------------
    # Step 17 — Isolated Docker Code Sandbox Client Configuration
    # ---------------------------------------------------------------------------
    sandbox_enabled: bool = True
    sandbox_controller_url: str = "http://sandbox-controller:8002"
    sandbox_max_concurrent_per_user: int = 4
    sandbox_max_concurrent_global: int = 16
    sandbox_slot_lease_ttl_seconds: int = 90
    sandbox_slot_renew_interval_seconds: float = 10.0
    sandbox_default_timeout_seconds: int = 60
    sandbox_max_timeout_seconds: int = 300
    sandbox_default_memory_mb: int = 512
    sandbox_default_cpu_cores: float = 1.0
    sandbox_default_pids_limit: int = 64

    @field_validator("internal_service_secret")
    @classmethod
    def validate_service_secret(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("internal_service_secret cannot be empty")
        return v

    @field_validator("backend_url", "sandbox_controller_url")
    @classmethod
    def validate_backend_url(cls, v: str) -> str:
        v = v.strip()
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("backend_url must start with http:// or https://")
        return v

    @field_validator("redis_url")
    @classmethod
    def validate_redis_url(cls, v: str) -> str:
        v = v.strip()
        if not (v.startswith("redis://") or v.startswith("rediss://")):
            raise ValueError("redis_url must start with redis:// or rediss://")
        return v

    @field_validator("backend_timeout_seconds", "redis_connect_timeout_seconds", "redis_socket_timeout_seconds")
    @classmethod
    def validate_positive_timeout(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("Timeouts must be strictly positive floats")
        return v

    @field_validator("max_request_body_size_bytes")
    @classmethod
    def validate_body_size(cls, v: int) -> int:
        if v < 1024:
            raise ValueError("max_request_body_size_bytes must be at least 1024 bytes")
        return v

    @field_validator("llm_temperature")
    @classmethod
    def validate_temperature(cls, v: float) -> float:
        if not (0.0 <= v <= 2.0):
            raise ValueError("llm_temperature must be between 0.0 and 2.0")
        return v

    @field_validator("llm_max_tokens")
    @classmethod
    def validate_max_tokens(cls, v: int) -> int:
        if v < 1:
            raise ValueError("llm_max_tokens must be at least 1")
        return v

    @field_validator("llm_request_timeout_seconds")
    @classmethod
    def validate_llm_timeout(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("llm_request_timeout_seconds must be positive float")
        return v

    @field_validator("llm_max_retries")
    @classmethod
    def validate_max_retries(cls, v: int) -> int:
        if v < 0:
            raise ValueError("llm_max_retries must be non-negative integer")
        return v

    @field_validator("graph_recursion_limit")
    @classmethod
    def validate_recursion_limit(cls, v: int) -> int:
        if not (5 <= v <= 200):
            raise ValueError("graph_recursion_limit must be between 5 and 200")
        return v

    @field_validator("llm_model_embedding")
    @classmethod
    def validate_embedding_model(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("llm_model_embedding cannot be empty")
        return v

    @field_validator("embedding_dimensions")
    @classmethod
    def validate_embedding_dimensions(cls, v: int) -> int:
        if not (1 <= v <= 3072):
            raise ValueError("embedding_dimensions must be between 1 and 3072")
        return v

    @field_validator("embedding_batch_size")
    @classmethod
    def validate_embedding_batch_size(cls, v: int) -> int:
        if not (1 <= v <= 512):
            raise ValueError("embedding_batch_size must be between 1 and 512")
        return v

    @field_validator("embedding_max_retries")
    @classmethod
    def validate_embedding_max_retries(cls, v: int) -> int:
        if not (0 <= v <= 10):
            raise ValueError("embedding_max_retries must be between 0 and 10")
        return v

    @field_validator("mcp_max_connections", "mcp_max_tool_calls_per_run", "mcp_max_consecutive_failures")
    @classmethod
    def validate_mcp_positive_bounds(cls, v: int) -> int:
        if v < 1:
            raise ValueError("MCP positive limit settings must be at least 1")
        return v

    @field_validator("mcp_connect_timeout_seconds", "mcp_tool_timeout_seconds")
    @classmethod
    def validate_mcp_timeouts(cls, v: float) -> float:
        if v <= 0 or v > 300:
            raise ValueError("MCP timeouts must be > 0 and <= 300 seconds")
        return v

    @field_validator("mcp_stdio_allowed_commands", mode="before")
    @classmethod
    def validate_mcp_stdio_allowed_commands(cls, v: Any) -> list[str]:
        return parse_mcp_list_setting(
            v,
            field_name="MCP_STDIO_ALLOWED_COMMANDS",
            default=["python", "python3", "uvx", "npx", "node"],
            validate_hosts=False,
        )

    @field_validator("mcp_allowed_hosts", mode="before")
    @classmethod
    def validate_mcp_allowed_hosts(cls, v: Any) -> list[str]:
        return parse_mcp_list_setting(
            v,
            field_name="MCP_ALLOWED_HOSTS",
            default=[],
            validate_hosts=True,
        )

    @field_validator("mcp_browser_allowed_domains", mode="before")
    @classmethod
    def validate_mcp_browser_allowed_domains(cls, v: Any) -> list[str]:
        return parse_mcp_list_setting(
            v,
            field_name="MCP_BROWSER_ALLOWED_DOMAINS",
            default=[],
            validate_hosts=True,
        )

    @field_validator("mcp_database_readonly_url", "mcp_docker_proxy_url", mode="before")
    @classmethod
    def normalize_optional_mcp_adapter_urls(cls, v: Any) -> Any:
        if isinstance(v, str):
            trimmed = v.strip()
            return trimmed if trimmed else None
        return v

    @field_validator("mcp_docker_proxy_url")
    @classmethod
    def validate_mcp_docker_proxy_url(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(("http://", "https://")):
            raise ValueError("MCP_DOCKER_PROXY_URL must start with http:// or https://")
        return v

    @field_validator("nex_workspace_root", "nex_coding_workspace_root")
    @classmethod
    def validate_nex_workspace_root(cls, v: str, info: ValidationInfo) -> str:
        field_label = (info.field_name or "NEX_WORKSPACE_ROOT").upper()
        clean = (v or "").strip()
        if not clean or "\x00" in clean or ".." in clean or not clean.startswith("/"):
            raise ValueError(f"{field_label} must be an absolute path without '..' segments")
        norm = clean.rstrip("/") or "/"
        for forbidden in ("/", "/etc", "/proc", "/sys", "/root", "/run/secrets", "/var/run", "/boot", "/dev"):
            if norm == forbidden or (forbidden != "/" and norm.startswith(f"{forbidden}/")):
                raise ValueError(f"{field_label} cannot target restricted path '{forbidden}'")
        return norm

    @field_validator("mcp_max_response_bytes", "mcp_max_schema_bytes")
    @classmethod
    def validate_mcp_byte_limits(cls, v: int) -> int:
        if v < 1024 or v > 2 * 1024 * 1024:
            raise ValueError("MCP byte limits must be between 1024 and 2097152 bytes")
        return v


# Singleton settings instance initialized from environment
settings = Settings()
