"""NEX MCP — Credential Reference Isolation & Resolution Service (Step 16).

Handles non-plaintext credential references for MCP servers:
  - External environment variables (bearer_env, header_env, env_var_mappings)
  - Mounted secret files strictly bounded under settings.MCP_SECRETS_DIR
  - Reused NEX GitHub App installation tokens (never duplicated)
  - Optional Fernet-encrypted database secrets (requires MCP_CREDENTIALS_ENCRYPTION_KEY)

Raw secrets are NEVER returned by public serializers, logs, or audit events.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.utils import timezone

from apps.mcp.models import MCPServer, MCPServerCredentialReference


class MCPCredentialError(ValueError):
    """Raised when an MCP credential reference cannot be stored or resolved safely."""


_INSECURE_KEY_VALUES = frozenset(
    {"change-me", "changeme", "secret", "django-insecure", "dev-secret", "test-key", "placeholder"}
)

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,127}$")

_BLOCKED_PLATFORM_ENV_VARS = frozenset(
    {
        "DJANGO_SECRET_KEY",
        "SECRET_KEY",
        "DJANGO_ALLOWED_HOSTS",
        "DJANGO_SETTINGS_MODULE",
        "INTERNAL_SERVICE_SECRET",
        "INTERNAL_SERVICE_SECRET_FALLBACK",
        "MCP_CREDENTIALS_ENCRYPTION_KEY",
        "RATE_LIMIT_HMAC_SECRET",
        "DATABASE_URL",
        "CHECKPOINT_DATABASE_URL",
        "MCP_DATABASE_READONLY_URL",
        "POSTGRES_PASSWORD",
        "POSTGRES_USER",
        "POSTGRES_DB",
        "REDIS_URL",
        "REDIS_PASSWORD",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GITHUB_APP_ID",
        "GITHUB_APP_CLIENT_ID",
        "GITHUB_APP_CLIENT_SECRET",
        "GITHUB_APP_PRIVATE_KEY",
        "GITHUB_APP_PRIVATE_KEY_PATH",
        "GITHUB_WEBHOOK_SECRET",
        "GITHUB_TOKEN",
        "FIREBASE_CREDENTIALS_JSON",
        "FIREBASE_CREDENTIALS_PATH",
        "FIREBASE_PROJECT_ID",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "JWT_SECRET",
        "SIGNING_KEY",
        "PRIVATE_KEY",
        "ENCRYPTION_KEY",
        "PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "HOME",
        "TMPDIR",
    }
)

_BLOCKED_PLATFORM_ENV_PREFIXES: tuple[str, ...] = (
    "DJANGO_",
    "POSTGRES_",
    "REDIS_",
    "FIREBASE_",
    "GITHUB_APP_",
    "INTERNAL_SERVICE_",
    "MCP_CREDENTIALS_",
    "AWS_",
    "GCP_",
    "AZURE_",
    "GOOGLE_",
)

_BLOCKED_PLATFORM_ENV_SUFFIXES: tuple[str, ...] = (
    "_PRIVATE_KEY",
    "_SIGNING_KEY",
    "_SECRET_KEY",
    "_SERVICE_ACCOUNT",
    "_DATABASE_URL",
    "_PASSWORD",
    "_CREDENTIALS_JSON",
)


def is_blocked_platform_env_var(var_name: str) -> bool:
    """Return True if var_name targets a protected platform secret or runtime variable."""
    upper = (var_name or "").strip().upper()
    if not upper:
        return True
    if upper in _BLOCKED_PLATFORM_ENV_VARS:
        return True
    if any(upper.startswith(pref) for pref in _BLOCKED_PLATFORM_ENV_PREFIXES):
        return True
    if any(upper.endswith(suf) for suf in _BLOCKED_PLATFORM_ENV_SUFFIXES):
        return True
    return False


def validate_allowed_host_env_var(
    var_name: str,
    *,
    actor: Any = None,
    require_admin: bool = True,
) -> str:
    """Enforce admin-only access, platform-secret blocking, and explicit MCP_ALLOWED_ENV_VARS allowlist."""
    if require_admin and (actor is None or not getattr(actor, "is_admin", False)):
        raise MCPCredentialError(
            "Only administrators may configure or use host environment variable MCP credentials."
        )

    clean = (var_name or "").strip()
    if not _ENV_VAR_NAME_RE.match(clean):
        raise MCPCredentialError(
            "Environment variable name must match ^[A-Za-z][A-Za-z0-9_]{0,127}$."
        )

    if is_blocked_platform_env_var(clean):
        raise MCPCredentialError(
            f"Environment variable '{clean}' is blocked by NEX platform credential protection."
        )

    raw_allowed = getattr(settings, "MCP_ALLOWED_ENV_VARS", []) or []
    allowed = {str(entry).strip() for entry in raw_allowed if str(entry).strip()}
    if not allowed or clean not in allowed:
        raise MCPCredentialError(
            f"Environment variable '{clean}' is not explicitly permitted by MCP_ALLOWED_ENV_VARS."
        )
    return clean


def validate_fernet_key(raw_key: str) -> Fernet:
    """Validate canonical 32-byte URL-safe base64 Fernet encryption key without silent hashing fallback."""
    clean = (raw_key or "").strip()
    if not clean or clean.lower() in _INSECURE_KEY_VALUES:
        raise MCPCredentialError(
            "MCP_CREDENTIALS_ENCRYPTION_KEY is missing or uses an insecure placeholder."
        )
    try:
        decoded = base64.urlsafe_b64decode(clean.encode("ascii"))
    except Exception:
        raise MCPCredentialError(
            "MCP_CREDENTIALS_ENCRYPTION_KEY must be a valid URL-safe base64-encoded 32-byte Fernet key."
        ) from None
    if len(decoded) != 32 or base64.urlsafe_b64encode(decoded).decode("ascii") != clean:
        raise MCPCredentialError(
            "MCP_CREDENTIALS_ENCRYPTION_KEY must decode to exactly 32 bytes in canonical URL-safe base64 Fernet format."
        )
    try:
        return Fernet(clean.encode("ascii"))
    except Exception:
        raise MCPCredentialError(
            "MCP_CREDENTIALS_ENCRYPTION_KEY failed Fernet initialization."
        ) from None


def _get_fernet() -> Fernet:
    """Build a validated Fernet instance from MCP_CREDENTIALS_ENCRYPTION_KEY (dev fallback only when DEBUG=True and unset)."""
    raw_key = (getattr(settings, "MCP_CREDENTIALS_ENCRYPTION_KEY", "") or "").strip()
    if raw_key:
        return validate_fernet_key(raw_key)

    if getattr(settings, "DEBUG", False):
        dev_secret = getattr(settings, "SECRET_KEY", "nex-dev-mcp-key")
        digest = hashlib.sha256(f"nex-mcp-dev:{dev_secret}".encode()).digest()
        return Fernet(base64.urlsafe_b64encode(digest))

    raise MCPCredentialError(
        "MCP_CREDENTIALS_ENCRYPTION_KEY must be configured in production to store encrypted credentials."
    )


def compute_secret_fingerprint(secret_val: str) -> str:
    """Compute a non-reversible masked fingerprint for rotation tracking."""
    if not secret_val:
        return ""
    digest = hashlib.sha256(secret_val.encode("utf-8")).hexdigest()[:12]
    return f"sha256:{digest}"


def validate_secret_file_path(secret_path: str) -> Path:
    """Verify secret_path resolves strictly inside configured MCP_SECRETS_DIR."""
    clean = (secret_path or "").strip()
    if not clean or "\x00" in clean:
        raise MCPCredentialError("secret_path cannot be empty or contain NUL bytes for secret_file authentication.")

    secrets_root = Path(getattr(settings, "MCP_SECRETS_DIR", "/run/secrets/mcp")).resolve()
    candidate = Path(clean)
    if not candidate.is_absolute():
        candidate = secrets_root / candidate
    resolved = candidate.resolve()

    try:
        resolved.relative_to(secrets_root)
    except ValueError:
        raise MCPCredentialError(
            f"Secret path '{clean}' must reside strictly inside '{secrets_root}'."
        ) from None

    if resolved == secrets_root or (resolved.exists() and not resolved.is_file()):
        raise MCPCredentialError("MCP secret path must reference a regular file inside MCP_SECRETS_DIR.")

    return resolved


def configure_server_credential(
    *,
    server: MCPServer,
    auth_type: str = MCPServerCredentialReference.AuthType.NONE,
    header_name: str = "Authorization",
    env_var_name: str = "",
    secret_path: str = "",
    raw_secret: str = "",
    env_var_mappings: dict[str, str] | None = None,
    actor: Any = None,
) -> MCPServerCredentialReference:
    """Persist or rotate non-plaintext credential reference metadata for a server."""
    valid_types = {c[0] for c in MCPServerCredentialReference.AuthType.choices}
    if auth_type not in valid_types:
        raise MCPCredentialError(f"Unsupported credential auth_type '{auth_type}'.")

    encrypted_ciphertext = ""
    fingerprint = ""
    clean_env = ""

    if auth_type in (
        MCPServerCredentialReference.AuthType.BEARER_ENV,
        MCPServerCredentialReference.AuthType.HEADER_ENV,
    ):
        clean_env = validate_allowed_host_env_var(env_var_name, actor=actor, require_admin=True)
        fingerprint = compute_secret_fingerprint(f"env:{clean_env}")
    elif auth_type == MCPServerCredentialReference.AuthType.SECRET_FILE:
        resolved = validate_secret_file_path(secret_path)
        secret_path = str(resolved)
        fingerprint = compute_secret_fingerprint(f"file:{secret_path}")
    elif auth_type == MCPServerCredentialReference.AuthType.ENCRYPTED_TOKEN:
        if not raw_secret or not raw_secret.strip():
            raise MCPCredentialError("A non-empty secret token is required for encrypted_token auth.")
        fernet = _get_fernet()
        encrypted_ciphertext = fernet.encrypt(raw_secret.strip().encode("utf-8")).decode("utf-8")
        fingerprint = compute_secret_fingerprint(raw_secret.strip())
    elif auth_type == MCPServerCredentialReference.AuthType.GITHUB_APP:
        fingerprint = "github_app"

    clean_mappings: dict[str, str] = {}
    if env_var_mappings:
        if actor is None or not getattr(actor, "is_admin", False):
            raise MCPCredentialError(
                "Only administrators may configure host env_var_mappings for MCP servers."
            )
        for child_k, host_var in env_var_mappings.items():
            ck = str(child_k).strip()
            hv = str(host_var).strip()
            if not ck or not hv:
                continue
            if not _ENV_VAR_NAME_RE.match(ck) or is_blocked_platform_env_var(ck):
                raise MCPCredentialError(
                    f"Target child environment variable '{ck}' is invalid or restricted."
                )
            validated_host = validate_allowed_host_env_var(hv, actor=actor, require_admin=True)
            clean_mappings[ck] = validated_host

    cred_ref, _ = MCPServerCredentialReference.objects.update_or_create(
        server=server,
        defaults={
            "auth_type": auth_type,
            "header_name": (header_name or "Authorization").strip()[:128],
            "env_var_name": clean_env[:128],
            "secret_path": (secret_path or "").strip()[:512],
            "encrypted_secret": encrypted_ciphertext,
            "env_var_mappings": clean_mappings,
            "secret_fingerprint": fingerprint,
            "rotated_at": timezone.now(),
        },
    )
    return cred_ref


def resolve_runtime_credential_payload(
    server: MCPServer,
    *,
    user: Any = None,
    repository: Any = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Resolve ephemeral connection credential payload strictly for internal FastAPI runtime."""
    cred_ref = MCPServerCredentialReference.objects.filter(server_id=server.pk).first()
    if cred_ref is None:
        return {
            "auth_type": "none",
            "header_name": "Authorization",
            "secret_value": None,
            "expires_at": None,
            "env_vars": {},
        }

    auth_type = cred_ref.auth_type
    secret_val: str | None = None
    expires_at_iso: str | None = None
    runtime_auth_type = "none"
    owner = getattr(server, "owner", None)

    if auth_type in (
        MCPServerCredentialReference.AuthType.BEARER_ENV,
        MCPServerCredentialReference.AuthType.HEADER_ENV,
    ):
        validated_var = validate_allowed_host_env_var(
            cred_ref.env_var_name,
            actor=owner,
            require_admin=True,
        )
        runtime_auth_type = (
            "bearer"
            if auth_type == MCPServerCredentialReference.AuthType.BEARER_ENV
            else "custom_header"
        )
        secret_val = os.environ.get(validated_var)
        if not secret_val:
            raise MCPCredentialError(
                f"Configured MCP credential environment variable '{validated_var}' is not set."
            )
    elif auth_type == MCPServerCredentialReference.AuthType.SECRET_FILE:
        runtime_auth_type = "bearer"
        resolved = validate_secret_file_path(cred_ref.secret_path)
        if not resolved.exists() or not resolved.is_file():
            raise MCPCredentialError(f"Configured MCP secret file does not exist: '{resolved}'.")
        secret_val = resolved.read_text(encoding="utf-8").strip()
    elif auth_type == MCPServerCredentialReference.AuthType.ENCRYPTED_TOKEN:
        runtime_auth_type = "bearer" if cred_ref.header_name.lower() == "authorization" else "custom_header"
        if not cred_ref.encrypted_secret:
            raise MCPCredentialError("Encrypted MCP credential payload is empty.")
        try:
            fernet = _get_fernet()
            secret_val = fernet.decrypt(cred_ref.encrypted_secret.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise MCPCredentialError("Failed to decrypt stored MCP credential token.") from exc
    elif auth_type == MCPServerCredentialReference.AuthType.GITHUB_APP:
        runtime_auth_type = "github_app"
        target_repo = repository or server.repository
        if target_repo is not None:
            if user is not None and target_repo.owner_id != user.id and not getattr(user, "is_admin", False):
                raise MCPCredentialError("User is not authorized to access repository GitHub App token.")
            if getattr(target_repo, "installation", None):
                from apps.repositories.services.github_app import GitHubAppService

                secret_val, expires_dt = GitHubAppService.get_installation_token_with_expiry(
                    target_repo.installation.installation_id,
                    force_refresh=force_refresh,
                )
                expires_at_iso = expires_dt.isoformat() if expires_dt else None

    resolved_env_vars: dict[str, str] = {}
    raw_mappings = cred_ref.env_var_mappings or {}
    if raw_mappings:
        if owner is None or not getattr(owner, "is_admin", False):
            raise MCPCredentialError(
                "Only administrator-owned MCP servers may resolve host env_var_mappings."
            )
        for child_var, host_var in raw_mappings.items():
            ck = str(child_var).strip()
            if not _ENV_VAR_NAME_RE.match(ck) or is_blocked_platform_env_var(ck):
                raise MCPCredentialError(
                    f"Target child environment variable '{ck}' is invalid or restricted."
                )
            validated_host = validate_allowed_host_env_var(
                str(host_var),
                actor=owner,
                require_admin=True,
            )
            val = os.environ.get(validated_host)
            if val is not None:
                resolved_env_vars[ck] = val

    return {
        "auth_type": runtime_auth_type,
        "header_name": cred_ref.header_name or "Authorization",
        "secret_value": secret_val,
        "expires_at": expires_at_iso,
        "env_vars": resolved_env_vars,
    }
