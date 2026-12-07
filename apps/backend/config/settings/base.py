"""
NEX Backend — base settings.

Shared configuration imported by all environment-specific settings modules.
Do not import this module directly; import development.py or production.py.
"""

import json
from pathlib import Path
from typing import Any

import environ
from django.core.exceptions import ImproperlyConfigured

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# apps/backend/
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------

env = environ.Env()

# ---------------------------------------------------------------------------
# Security — SECRET_KEY is always required from environment
# ---------------------------------------------------------------------------

SECRET_KEY = env("DJANGO_SECRET_KEY")

# ---------------------------------------------------------------------------
# Application definition
# ---------------------------------------------------------------------------

DJANGO_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "corsheaders",
    "pgvector.django",
]

LOCAL_APPS: list[str] = [
    "apps.core",
    "apps.api",
    "apps.accounts",
    "apps.audit_logs",
    "apps.repositories",
    "apps.agent_runs",
    "apps.mcp",
    "apps.sandbox",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

AUTH_USER_MODEL = "accounts.User"

MIDDLEWARE = [
    # Correlation ID must be first so all downstream handlers can access it.
    "apps.api.middleware.CorrelationIdMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.middleware.common.CommonMiddleware",
]

ROOT_URLCONF = "config.urls"

WSGI_APPLICATION = "config.wsgi.application"

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default="postgres://nex:nex@postgres:5432/nex",
    )
}

# Connection management & reliability
# Persistent connections (60s default) to avoid per-request connection overhead.
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=60)
DATABASES["default"]["CONN_HEALTH_CHECKS"] = env.bool("DB_CONN_HEALTH_CHECKS", default=True)

# Safe PostgreSQL connection options & timeouts
db_options = DATABASES["default"].get("OPTIONS", {})
db_options.setdefault("connect_timeout", env.int("DB_CONNECT_TIMEOUT", default=10))

# Safe session timeouts:
# - statement_timeout: limits query execution time to protect against runaway queries
# - lock_timeout: prevents transactions from waiting indefinitely on row/table locks
# - idle_in_transaction_session_timeout: drops orphaned transactions holding locks
statement_timeout_ms = env.int("DB_STATEMENT_TIMEOUT_MS", default=30000)
lock_timeout_ms = env.int("DB_LOCK_TIMEOUT_MS", default=10000)
idle_in_tx_timeout_ms = env.int("DB_IDLE_TRANSACTION_TIMEOUT_MS", default=60000)

db_options.setdefault(
    "options",
    f"-c statement_timeout={statement_timeout_ms} "
    f"-c lock_timeout={lock_timeout_ms} "
    f"-c idle_in_transaction_session_timeout={idle_in_tx_timeout_ms}",
)
DATABASES["default"]["OPTIONS"] = db_options

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# Redis cache configuration
# ---------------------------------------------------------------------------
#
# Two named cache aliases:
#
#   "default"     — General-purpose Django cache (sessions, view cache).
#                   Use this for application-level caching.
#
#   "rate_limit"  — Dedicated cache for the distributed sliding-window rate
#                   limiter. Isolated to prevent cache stampedes in the default
#                   cache from affecting rate-limit atomicity.
#                   Key namespace: "rl:" to distinguish from other aliases.
#
# Both aliases connect to the same Redis instance in development.
# In production, point them at separate Redis databases or instances if needed.
#
# Connection pooling:
#   CONNECTION_POOL_KWARGS sets max_connections=20 per worker to prevent
#   connection exhaustion under high concurrency.
#
# Timeout:
#   SOCKET_CONNECT_TIMEOUT and SOCKET_TIMEOUT limit how long Django will wait
#   for Redis before failing.  Values match the PostgreSQL connect_timeout.
#
_REDIS_URL = env("REDIS_URL", default="redis://redis:6379/0")

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "SOCKET_CONNECT_TIMEOUT": 5,
            "SOCKET_TIMEOUT": 5,
            "CONNECTION_POOL_KWARGS": {"max_connections": 20},
            "IGNORE_EXCEPTIONS": True,  # Cache miss on Redis failure; does not affect rate limiter
        },
        "KEY_PREFIX": "nex",
    },
    "rate_limit": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "SOCKET_CONNECT_TIMEOUT": 5,
            "SOCKET_TIMEOUT": 5,
            "CONNECTION_POOL_KWARGS": {"max_connections": 20},
            # IGNORE_EXCEPTIONS is False for rate_limit: the throttle's own
            # fail-open/fail-closed policy handles Redis unavailability.
            "IGNORE_EXCEPTIONS": False,
        },
        "KEY_PREFIX": "rl",
    },
}

# ---------------------------------------------------------------------------
# Rate limiting configuration
# ---------------------------------------------------------------------------
#
# RATE_LIMIT_CACHE_ALIAS   — must match a key in CACHES above
# RATE_LIMIT_FAIL_OPEN     — True: allow requests when Redis is unreachable
#                            False: block requests when Redis is unreachable
# NUM_PROXIES              — Number of trusted upstream reverse proxies.
#                            0 = direct connection (trust REMOTE_ADDR only)
#                            1 = one proxy (Nginx in Docker Compose)
#                            Adjust when behind a load balancer or CDN.
# RATE_LIMIT_HMAC_SECRET   — Secret used to HMAC-mask client IDs in Redis keys.
#                            Override in production with a strong random value.
#

RATE_LIMIT_CACHE_ALIAS: str = "rate_limit"
RATE_LIMIT_FAIL_OPEN: bool = env.bool("RATE_LIMIT_FAIL_OPEN", default=True)
NUM_PROXIES: int = env.int("NUM_PROXIES", default=1)
RATE_LIMIT_HMAC_SECRET: str = env("RATE_LIMIT_HMAC_SECRET", default="nex-rate-limit-dev-change-me")

# ---------------------------------------------------------------------------
# Internationalisation
# ---------------------------------------------------------------------------

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = False
USE_TZ = True

# ---------------------------------------------------------------------------
# Static files
# ---------------------------------------------------------------------------

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"

# ---------------------------------------------------------------------------
# Logging — stdout/stderr only; no file handlers; no sensitive data
# ---------------------------------------------------------------------------

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        # Injects correlation_id into every log record during a request.
        # Records produced outside a request context (management commands)
        # receive correlation_id = "no-request".
        "add_correlation_id": {
            "()": "apps.api.middleware.CorrelationIdFilter",
        },
        "redact_secrets": {
            "()": "apps.api.middleware.SecretRedactionFilter",
        },
    },
    "formatters": {
        "json_line": {
            "format": (
                '{"time":"%(asctime)s","level":"%(levelname)s",'
                '"logger":"%(name)s","correlation_id":"%(correlation_id)s",'
                '"message":"%(message)s"}'
            ),
        },
    },
    "handlers": {
        "stdout": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "json_line",
            "filters": ["add_correlation_id", "redact_secrets"],
        },
        "stderr": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
            "formatter": "json_line",
            "filters": ["add_correlation_id", "redact_secrets"],
        },
    },
    "root": {
        "handlers": ["stdout"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["stdout"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["stderr"],
            "level": "WARNING",
            "propagate": False,
        },
        "apps": {
            "handlers": ["stdout"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

# ---------------------------------------------------------------------------
# Django REST Framework — production-grade base configuration
# ---------------------------------------------------------------------------
#
# Authentication and permission classes are intentionally left empty at the
# framework default for now. Step 5B (authentication) will configure:
#   DEFAULT_AUTHENTICATION_CLASSES with JWT/session authentication
#   DEFAULT_PERMISSION_CLASSES with IsAuthenticatedUser
#
# The exception handler, pagination, and renderer settings are set here
# because they are architecture-level, not authentication-level concerns.
#

REST_FRAMEWORK: dict = {
    # All responses are JSON-only; browser API is disabled for security.
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
    ],
    # Centralized exception handler normalizes all errors into the NEX envelope.
    "EXCEPTION_HANDLER": "apps.api.exceptions.nex_exception_handler",
    # Default pagination for all list views; views can override with cursor pagination.
    "DEFAULT_PAGINATION_CLASS": "apps.api.pagination.NexPageNumberPagination",
    "PAGE_SIZE": 20,
    # Default throttle classes applied to all views.
    # Views must override this with policy-specific throttle classes.
    "DEFAULT_THROTTLE_CLASSES": [
        "apps.api.throttling.AnonymousRateThrottle",
        "apps.api.throttling.AuthenticatedRateThrottle",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.accounts.authentication.FirebaseAuthentication",
        "apps.accounts.authentication.CliTokenAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "apps.api.permissions.IsAuthenticatedUser",
    ],
}

# ---------------------------------------------------------------------------
# Inter-Service Communication — FastAPI Agent Runtime
# ---------------------------------------------------------------------------

AGENT_RUNTIME_URL: str = env("AGENT_RUNTIME_URL", default="http://agent-runtime:8001")
INTERNAL_SERVICE_SECRET: str = env("INTERNAL_SERVICE_SECRET", default="")
INTERNAL_SERVICE_SECRET_FALLBACK: str = env("INTERNAL_SERVICE_SECRET_FALLBACK", default="")

# Bounded connection & request timeouts (seconds)
AGENT_RUNTIME_CONNECT_TIMEOUT: float = 3.0
AGENT_RUNTIME_READ_TIMEOUT: float = 15.0
AGENT_RUNTIME_WRITE_TIMEOUT: float = 10.0
AGENT_RUNTIME_POOL_TIMEOUT: float = 5.0

# ---------------------------------------------------------------------------
# Repository Intelligence & pgvector Embedding Configuration (Step 15)
# ---------------------------------------------------------------------------

EMBEDDING_MODEL: str = env("LLM_MODEL_EMBEDDING", default="text-embedding-3-small")
EMBEDDING_DIMENSIONS: int = env.int("EMBEDDING_DIMENSIONS", default=1536)

# ---------------------------------------------------------------------------
# Firebase Authentication & Identity Provider Configuration
# ---------------------------------------------------------------------------

FIREBASE_PROJECT_ID: str = env("FIREBASE_PROJECT_ID", default="")
FIREBASE_CREDENTIALS_PATH: str = env("FIREBASE_CREDENTIALS_PATH", default="")
FIREBASE_CREDENTIALS_JSON: str = env("FIREBASE_CREDENTIALS_JSON", default="")

# ---------------------------------------------------------------------------
# GitHub App Configuration (Step 11 — Repository Authorization & Integration)
# ---------------------------------------------------------------------------

GITHUB_APP_ID: str = env("GITHUB_APP_ID", default="")
GITHUB_APP_SLUG: str = env("GITHUB_APP_SLUG", default="nex-engineering-assistant")
GITHUB_APP_CLIENT_ID: str = env("GITHUB_APP_CLIENT_ID", default="")
GITHUB_APP_CLIENT_SECRET: str = env("GITHUB_APP_CLIENT_SECRET", default="")
GITHUB_APP_PRIVATE_KEY_PATH: str = env(
    "GITHUB_APP_PRIVATE_KEY_PATH", default="/run/secrets/github-app-private-key.pem"
)
GITHUB_APP_PRIVATE_KEY: str = env("GITHUB_APP_PRIVATE_KEY", default="")
GITHUB_WEBHOOK_SECRET: str = env("GITHUB_WEBHOOK_SECRET", default="")
GITHUB_APP_CALLBACK_URL: str = env(
    "GITHUB_APP_CALLBACK_URL", default="http://localhost:3000/settings"
)

# ---------------------------------------------------------------------------
# MCP Tool System Configuration (Step 16)
# ---------------------------------------------------------------------------

def parse_mcp_list_value(
    raw_value: Any,
    *,
    field_name: str,
    default: list[str] | None = None,
    validate_hosts: bool = False,
) -> list[str]:
    """Parse a JSON array or CSV MCP list configuration value, failing closed on malformed input."""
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


def _load_mcp_list_env(
    var_name: str,
    *,
    default: list[str],
    validate_hosts: bool = False,
) -> list[str]:
    """Read raw environment variable without django-environ comma mangling and parse safely."""
    raw = env.get_value(var_name, default=None)
    try:
        return parse_mcp_list_value(
            raw,
            field_name=var_name,
            default=default,
            validate_hosts=validate_hosts,
        )
    except ValueError as exc:
        raise ImproperlyConfigured(str(exc)) from exc


MCP_ENABLED: bool = env.bool("MCP_ENABLED", default=True)
MCP_ALLOW_STDIO: bool = env.bool("MCP_ALLOW_STDIO", default=False)
MCP_STDIO_ALLOWED_COMMANDS: list[str] = _load_mcp_list_env(
    "MCP_STDIO_ALLOWED_COMMANDS",
    default=["python", "python3", "uvx", "npx", "node"],
    validate_hosts=False,
)
MCP_REQUIRE_HTTPS: bool = env.bool("MCP_REQUIRE_HTTPS", default=True)
MCP_ALLOW_LOCALHOST: bool = env.bool("MCP_ALLOW_LOCALHOST", default=False)
MCP_ALLOWED_HOSTS: list[str] = _load_mcp_list_env(
    "MCP_ALLOWED_HOSTS",
    default=[],
    validate_hosts=True,
)
MCP_SECRETS_DIR: str = env("MCP_SECRETS_DIR", default="/run/secrets/mcp")
MCP_CREDENTIALS_ENCRYPTION_KEY: str = env("MCP_CREDENTIALS_ENCRYPTION_KEY", default="")
MCP_ALLOWED_ENV_VARS: list[str] = _load_mcp_list_env(
    "MCP_ALLOWED_ENV_VARS",
    default=[],
    validate_hosts=False,
)
MCP_APPROVAL_TTL_SECONDS: int = env.int("MCP_APPROVAL_TTL_SECONDS", default=900)

# ---------------------------------------------------------------------------
# Code Sandbox Configuration (Step 17 — Gateway Governance Only, No Docker Sock)
# ---------------------------------------------------------------------------

SANDBOX_ENABLED: bool = env.bool("SANDBOX_ENABLED", default=True)
SANDBOX_MAX_CONCURRENT_PER_USER: int = env.int("SANDBOX_MAX_CONCURRENT_PER_USER", default=4)
SANDBOX_DEFAULT_TIMEOUT_SECONDS: int = env.int("SANDBOX_DEFAULT_TIMEOUT_SECONDS", default=60)
SANDBOX_MAX_TIMEOUT_SECONDS: int = env.int("SANDBOX_MAX_TIMEOUT_SECONDS", default=300)

# ---------------------------------------------------------------------------
# Cross-Origin Resource Sharing (CORS) Configuration
# ---------------------------------------------------------------------------

CORS_ALLOWED_ORIGINS: list[str] = env.list(
    "CORS_ALLOWED_ORIGINS",
    default=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://0.0.0.0:3000",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "http://0.0.0.0:8080",
    ],
)

CORS_ALLOW_CREDENTIALS: bool = True

CORS_ALLOW_METHODS: list[str] = [
    "DELETE",
    "GET",
    "OPTIONS",
    "PATCH",
    "POST",
    "PUT",
]

CORS_ALLOW_HEADERS: list[str] = [
    "accept",
    "accept-encoding",
    "authorization",
    "content-type",
    "dnt",
    "origin",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
    "x-correlation-id",
]

CORS_EXPOSE_HEADERS: list[str] = [
    "x-correlation-id",
]

CORS_PREFLIGHT_MAX_AGE: int = 86400




