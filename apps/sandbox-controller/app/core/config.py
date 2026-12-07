"""NEX Sandbox Controller — Configuration (Step 17).

Strict fail-closed Pydantic v2 settings controlling Docker Engine connection,
immutable image allowlists, workspace staging limits, kernel security flags,
resource bounds, and environment forwarding restrictions.
"""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from typing import Any

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_SHA256_DIGEST_RE = re.compile(r"@sha256:[a-f0-9]{64}$")

DEFAULT_SANDBOX_IMAGE_ALLOWLIST: dict[str, str] = {
    "python": "nex-sandbox-python:dev",
    "node": "nex-sandbox-node:dev",
}


class Settings(BaseSettings):
    """Fail-closed sandbox controller settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=None,
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = Field(default="NEX Sandbox Controller")
    app_version: str = Field(default="0.1.0")
    app_env: str = Field(default="development")
    app_debug: bool = Field(default=False)

    # Service-to-service shared authentication (matches FastAPI / Django)
    internal_service_key: SecretStr = Field(
        default=SecretStr("change-me-internal-service-secret-development"),
        validation_alias=AliasChoices("INTERNAL_SERVICE_SECRET", "INTERNAL_SERVICE_KEY"),
    )
    internal_service_key_previous: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("INTERNAL_SERVICE_SECRET_FALLBACK", "INTERNAL_SERVICE_KEY_PREVIOUS"),
    )

    # Master switch
    sandbox_enabled: bool = Field(default=True)

    # Docker Engine connection (ONLY inside sandbox-controller)
    sandbox_docker_socket: str = Field(default="/var/run/docker.sock")
    sandbox_docker_host: str | None = Field(default=None)
    sandbox_docker_tls_verify: bool = Field(default=True)
    sandbox_docker_tls_ca_cert: str | None = Field(default=None)
    sandbox_docker_tls_client_cert: str | None = Field(default=None)
    sandbox_docker_tls_client_key: str | None = Field(default=None)
    sandbox_docker_api_timeout_seconds: float = Field(default=30.0)

    # Workspace & clean-room staging paths
    sandbox_workspace_root: str = Field(default="/workspaces")
    sandbox_staging_dir: str = Field(default="/sandbox-staging")
    sandbox_staging_volume: str = Field(default="nex_sandbox_staging")

    # Immutable allowlisted image map (runtime_profile -> full image ref)
    sandbox_image_allowlist_json: str = Field(default="")
    sandbox_python_image: str = Field(default="nex-sandbox-python:dev")
    sandbox_node_image: str = Field(default="nex-sandbox-node:dev")
    sandbox_require_image_digest: bool = Field(default=False)
    sandbox_enforce_registry_pull_disabled: bool = Field(default=True)

    # Security policy enforcement (fail-closed options for production hosts)
    sandbox_require_seccomp: bool = Field(default=True)
    sandbox_require_apparmor: bool = Field(default=False)
    sandbox_apparmor_profile: str = Field(default="docker-default")
    sandbox_require_rootless: bool = Field(default=False)
    sandbox_allow_network_egress: bool = Field(default=False)
    sandbox_egress_network_name: str = Field(default="")

    # Execution resource hard caps
    sandbox_default_timeout_seconds: int = Field(default=60)
    sandbox_max_timeout_seconds: int = Field(default=300)
    sandbox_default_memory_mb: int = Field(default=512)
    sandbox_max_memory_mb: int = Field(default=2048)
    sandbox_default_cpu_cores: float = Field(default=1.0)
    sandbox_max_cpu_cores: float = Field(default=2.0)
    sandbox_default_pids_limit: int = Field(default=64)
    sandbox_max_pids_limit: int = Field(default=128)
    sandbox_tmpfs_size_mb: int = Field(default=64)
    sandbox_max_output_bytes: int = Field(default=65536)
    sandbox_max_workspace_files: int = Field(default=5000)
    sandbox_max_workspace_bytes: int = Field(default=50 * 1024 * 1024)
    sandbox_max_file_bytes: int = Field(default=5 * 1024 * 1024)
    sandbox_max_concurrent_executions: int = Field(default=8)
    sandbox_orphan_max_age_seconds: int = Field(default=900)

    # Explicitly allowlisted host environment variable names forwarded into
    # containers. MUST default to empty and NEVER includes secrets.
    sandbox_env_allowlist: list[str] = Field(default_factory=list)

    @field_validator("app_env", mode="before")
    @classmethod
    def normalize_env(cls, v: Any) -> str:
        val = str(v or "development").strip().lower()
        if val not in {"development", "production", "test"}:
            raise ValueError("app_env must be development, production, or test.")
        return val

    @field_validator("sandbox_docker_host", mode="before")
    @classmethod
    def normalize_empty_host(cls, v: Any) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("sandbox_env_allowlist", mode="before")
    @classmethod
    def parse_allowlist(cls, v: Any) -> list[str]:
        if v is None or v == "":
            return []
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                loaded = json.loads(stripped)
                if not isinstance(loaded, list):
                    raise ValueError("SANDBOX_ENV_ALLOWLIST JSON must be a list.")
                return [str(item).strip() for item in loaded if str(item).strip()]
            return [part.strip() for part in stripped.split(",") if part.strip()]
        if isinstance(v, list):
            return [str(item).strip() for item in v if str(item).strip()]
        raise ValueError("Invalid SANDBOX_ENV_ALLOWLIST value.")

    @field_validator(
        "sandbox_default_timeout_seconds",
        "sandbox_max_timeout_seconds",
        "sandbox_default_memory_mb",
        "sandbox_max_memory_mb",
        "sandbox_default_pids_limit",
        "sandbox_max_pids_limit",
        "sandbox_tmpfs_size_mb",
        "sandbox_max_output_bytes",
        "sandbox_max_concurrent_executions",
    )
    @classmethod
    def positive_int(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("Numeric sandbox limit must be strictly positive.")
        return v

    @model_validator(mode="after")
    def validate_cross_fields(self) -> Settings:
        if self.sandbox_default_timeout_seconds > self.sandbox_max_timeout_seconds:
            raise ValueError("sandbox_default_timeout_seconds exceeds sandbox_max_timeout_seconds.")
        if self.sandbox_default_memory_mb > self.sandbox_max_memory_mb:
            raise ValueError("sandbox_default_memory_mb exceeds sandbox_max_memory_mb.")
        if self.sandbox_default_cpu_cores > self.sandbox_max_cpu_cores or self.sandbox_default_cpu_cores <= 0:
            raise ValueError("Invalid sandbox CPU limits.")
        if self.sandbox_default_pids_limit > self.sandbox_max_pids_limit:
            raise ValueError("sandbox_default_pids_limit exceeds sandbox_max_pids_limit.")

        if self.app_env == "production":
            key = self.internal_service_key.get_secret_value().strip()
            if not key or key.startswith(("nex-internal-dev", "change-me-internal")) or "change-in-prod" in key.lower():
                raise ValueError("Production requires a non-default INTERNAL_SERVICE_SECRET.")
            if self.sandbox_docker_host and not self.sandbox_docker_host.startswith("unix://") and not self.sandbox_docker_tls_verify:
                raise ValueError("Production TCP Docker hosts must enforce TLS verification.")
            if self.sandbox_require_image_digest:
                for profile, ref in self.resolved_image_allowlist().items():
                    if not _SHA256_DIGEST_RE.search(ref):
                        raise ValueError(
                            f"Production digest policy requires '@sha256:...' pin for sandbox profile '{profile}', got '{ref}'."
                        )

        return self

    def resolved_image_allowlist(self) -> dict[str, str]:
        """Build immutable runtime_profile -> Docker image reference map."""
        allowlist = {
            "python": self.sandbox_python_image.strip(),
            "node": self.sandbox_node_image.strip(),
        }
        if self.sandbox_image_allowlist_json.strip():
            raw = json.loads(self.sandbox_image_allowlist_json)
            if not isinstance(raw, dict):
                raise ValueError("SANDBOX_IMAGE_ALLOWLIST_JSON must be a JSON object.")
            allowlist = {
                str(k).strip().lower(): str(v).strip()
                for k, v in raw.items()
                if str(k).strip() and str(v).strip()
            }
        for profile, ref in allowlist.items():
            if ref.endswith(":latest"):
                raise ValueError(f"Mutable ':latest' tag is forbidden for sandbox profile '{profile}'.")
            if self.sandbox_require_image_digest and not _SHA256_DIGEST_RE.search(ref):
                raise ValueError(f"Pinned sha256 digest required for sandbox profile '{profile}'.")
        return allowlist


@lru_cache
def get_settings() -> Settings:
    """Return cached controller Settings instance."""
    return Settings()


def reset_settings_cache() -> None:
    """Clear settings cache (used in tests)."""
    get_settings.cache_clear()


# Eager validate when imported normally in app container (allow test imports via PYTEST check)
def _init_global_settings() -> Settings:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return Settings()
    return get_settings()
