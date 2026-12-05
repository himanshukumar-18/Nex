"""
NEX Agent Runtime — MCP Transport, Schema & Prompt-Injection Security (Step 16).

Centralizes defensive security controls for external MCP connections:
  - Streamable HTTP SSRF defense (HTTPS enforcement, private/metadata IP blocking, DNS re-check)
  - Controlled STDIO process restrictions (allowlist, shell blocking, env secret isolation)
  - Untrusted content escaping and response byte bounding
  - Secret pattern redaction across outputs and error text
  - Strict JSON Schema definition & tool argument validation
  - Deterministic SHA-256 fingerprinting for schema/approval integrity
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import jsonschema  # type: ignore[import-untyped]
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.contracts import MCPCredentialReference, MCPServerConfig
from app.mcp.exceptions import MCPSchemaValidationError, MCPTransportSecurityError

_SHELL_DISALLOWED_COMMANDS: frozenset[str] = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "csh", "fish", "cmd", "cmd.exe", "powershell", "pwsh"}
)

_SHELL_META_PATTERN = re.compile(r"[;&|`$><\r\n\0]")

_INTERNAL_HOSTNAMES: frozenset[str] = frozenset(
    {
        "postgres",
        "redis",
        "backend",
        "agent-runtime",
        "nginx",
        "frontend",
        "metadata",
        "metadata.google.internal",
        "metadata.aws.internal",
        "host.docker.internal",
    }
)

_BLOCKED_SENSITIVE_ENV_VARS: frozenset[str] = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "PATH",
        "INTERNAL_SERVICE_SECRET",
        "INTERNAL_SERVICE_SECRET_FALLBACK",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DJANGO_SECRET_KEY",
        "DATABASE_URL",
        "CHECKPOINT_DATABASE_URL",
        "REDIS_URL",
        "GITHUB_APP_PRIVATE_KEY",
        "FIREBASE_CREDENTIALS_JSON",
    }
)

_SAFE_STDIO_BASE_ENV_KEYS: tuple[str, ...] = ("PATH", "LANG", "LC_ALL")

_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{12,}"),
    re.compile(r"nex_cli_[A-Za-z0-9_\-]{8,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-]{16,}"),
)

_FORBIDDEN_STDIO_WORKDIRS: tuple[str, ...] = ("/etc", "/proc", "/sys", "/root", "/run/secrets", "/var/run")


def scrub_secrets_from_text(text: str) -> str:
    """Redact credential/token patterns from MCP tool output or diagnostic text."""
    if not text:
        return ""
    cleaned = text
    for pattern in _SECRET_VALUE_PATTERNS:
        if pattern.groups >= 1:
            cleaned = pattern.sub(r"\1[REDACTED]", cleaned)
        else:
            cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def sanitize_attr(val: str) -> str:
    """Sanitize XML-like tag attributes to prevent tag or quote breakout."""
    return re.sub(r'["\'<>\r\n]+', "_", val or "").strip()


def escape_untrusted_tags(text: str) -> str:
    """Neutralize closing untrusted boundary tags inside external MCP text."""
    if not text:
        return ""
    escaped = re.sub(
        r"</\s*untrusted_mcp_content\s*>",
        "</untrusted_mcp_content_escaped>",
        text,
        flags=re.IGNORECASE,
    )
    escaped = re.sub(
        r"</\s*untrusted_file_content\s*>",
        "</untrusted_file_content_escaped>",
        escaped,
        flags=re.IGNORECASE,
    )
    return escaped


def truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """Truncate text cleanly at UTF-8 byte boundary returning (text, truncated, bytes)."""
    raw = text.encode("utf-8", errors="replace")
    total_len = len(raw)
    if total_len <= max_bytes:
        return text, False, total_len
    trimmed = raw[:max_bytes].decode("utf-8", errors="ignore")
    return trimmed + "\n... [TRUNCATED]", True, max_bytes


def wrap_untrusted_mcp_content(
    *,
    server_slug: str,
    tool_name: str,
    content: str,
    max_bytes: int = 65536,
) -> tuple[str, bool, int]:
    """Scrub secrets, escape boundary tags, and bound untrusted MCP output."""
    scrubbed = scrub_secrets_from_text(content)
    escaped = escape_untrusted_tags(scrubbed)
    bounded, truncated, byte_count = truncate_utf8_bytes(escaped, max_bytes)
    safe_server = sanitize_attr(server_slug)
    safe_tool = sanitize_attr(tool_name)
    wrapped = (
        f'<untrusted_mcp_content server="{safe_server}" tool="{safe_tool}">\n'
        f"{bounded}\n"
        f"</untrusted_mcp_content>"
    )
    return wrapped, truncated, byte_count


def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_localhost: bool) -> bool:
    """Return True if an IP address is disallowed by SSRF policy."""
    if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
        return True
    if ip_obj.is_loopback:
        return not allow_localhost
    if ip_obj.is_private or ip_obj.is_reserved:
        return True
    return False


def _host_matches_allowlist(hostname: str, allowlist: list[str]) -> bool:
    """Check whether hostname matches an explicit host allowlist (exact or subdomain)."""
    clean_host = hostname.lower().rstrip(".")
    for entry in allowlist:
        pattern = entry.strip().lower().rstrip(".")
        if not pattern:
            continue
        if pattern.startswith("*."):
            suffix = pattern[1:]  # ".example.com"
            if clean_host.endswith(suffix) and len(clean_host) > len(suffix):
                return True
        elif clean_host == pattern:
            return True
    return False


def validate_http_endpoint(
    url: str,
    *,
    cfg: Settings | None = None,
    resolve_dns: bool = True,
) -> str:
    """Validate an MCP Streamable HTTP endpoint against HTTPS, allowlist, and SSRF policies."""
    effective_cfg = cfg or global_settings
    clean_url = (url or "").strip()
    if not clean_url:
        raise MCPTransportSecurityError("MCP HTTP endpoint URL cannot be empty.")

    parsed = urlparse(clean_url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise MCPTransportSecurityError(
            f"Unsupported MCP HTTP scheme '{scheme}'. Only https (or policy-approved http) is allowed."
        )

    if parsed.username or parsed.password:
        raise MCPTransportSecurityError("Embedded credentials in MCP endpoint URL are forbidden.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise MCPTransportSecurityError("MCP HTTP endpoint URL is missing a hostname.")

    is_localhost_name = hostname in ("localhost", "127.0.0.1", "::1")

    if effective_cfg.mcp_require_https and scheme != "https":
        if not (effective_cfg.mcp_allow_localhost and is_localhost_name):
            raise MCPTransportSecurityError(
                f"HTTPS is required for remote MCP endpoint '{hostname}'."
            )

    if hostname in _INTERNAL_HOSTNAMES or hostname.endswith(".internal") or hostname.endswith(".local"):
        raise MCPTransportSecurityError(
            f"Access to internal or metadata hostname '{hostname}' is blocked by SSRF policy."
        )

    if effective_cfg.mcp_allowed_hosts:
        if not _host_matches_allowlist(hostname, effective_cfg.mcp_allowed_hosts):
            raise MCPTransportSecurityError(
                f"MCP host '{hostname}' is not in the configured mcp_allowed_hosts allowlist."
            )

    # Direct IP literal check
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_blocked_ip(literal_ip, allow_localhost=effective_cfg.mcp_allow_localhost):
            raise MCPTransportSecurityError(
                f"Target IP '{literal_ip}' is blocked by MCP SSRF policy."
            )
        return clean_url

    if resolve_dns:
        port = parsed.port or (443 if scheme == "https" else 80)
        try:
            addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise MCPTransportSecurityError(
                f"DNS resolution failed for MCP endpoint host '{hostname}': {exc}"
            ) from exc

        if not addr_infos:
            raise MCPTransportSecurityError(f"DNS returned no addresses for '{hostname}'.")

        for info in addr_infos:
            raw_ip = str(info[4][0]).split("%")[0]
            try:
                resolved_ip = ipaddress.ip_address(raw_ip)
            except ValueError as exc:
                raise MCPTransportSecurityError(f"Unparseable resolved IP '{raw_ip}'.") from exc
            if _is_blocked_ip(resolved_ip, allow_localhost=effective_cfg.mcp_allow_localhost):
                raise MCPTransportSecurityError(
                    f"Resolved address '{resolved_ip}' for '{hostname}' is blocked by MCP SSRF policy."
                )

    return clean_url


def build_ssrf_safe_httpx_client(
    *,
    endpoint_url: str,
    headers: dict[str, str] | None = None,
    timeout_seconds: float = 30.0,
    cfg: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient disabling redirects and enforcing SSRF target checks."""
    effective_cfg = cfg or global_settings

    async def _on_request(request: httpx.Request) -> None:
        if transport is None:
            validate_http_endpoint(str(request.url), cfg=effective_cfg, resolve_dns=True)

    return httpx.AsyncClient(
        headers=headers or {},
        timeout=httpx.Timeout(
            timeout=timeout_seconds,
            connect=min(effective_cfg.mcp_connect_timeout_seconds, timeout_seconds),
        ),
        follow_redirects=False,
        transport=transport,
        event_hooks={"request": [_on_request]},
    )


def validate_stdio_config(config: MCPServerConfig, *, cfg: Settings | None = None) -> None:
    """Validate STDIO executable, static args, and working directory against isolation rules."""
    effective_cfg = cfg or global_settings
    if not effective_cfg.mcp_allow_stdio:
        raise MCPTransportSecurityError(
            "STDIO MCP servers are disabled by runtime security policy (mcp_allow_stdio=False)."
        )

    command = (config.command or "").strip()
    if not command:
        raise MCPTransportSecurityError("STDIO MCP server requires an explicit executable command.")

    if any(ch.isspace() for ch in command) or _SHELL_META_PATTERN.search(command):
        raise MCPTransportSecurityError(
            "STDIO command must be a single executable without spaces or shell metacharacters."
        )

    basename = Path(command).name.lower()
    if basename in _SHELL_DISALLOWED_COMMANDS:
        raise MCPTransportSecurityError(
            f"Shell interpreter '{basename}' is forbidden as an MCP STDIO command."
        )

    allowed = {entry.strip().lower() for entry in effective_cfg.mcp_stdio_allowed_commands if entry.strip()}
    if command.lower() not in allowed and basename not in allowed:
        raise MCPTransportSecurityError(
            f"STDIO command '{command}' is not in the configured mcp_stdio_allowed_commands allowlist."
        )

    for idx, arg in enumerate(config.args):
        if "\x00" in arg or "\n" in arg or "\r" in arg:
            raise MCPTransportSecurityError(f"Illegal control character in STDIO arg[{idx}].")
        if len(arg) > 1024:
            raise MCPTransportSecurityError(f"STDIO arg[{idx}] exceeds maximum length of 1024 characters.")

    if config.working_dir:
        raw_wd = config.working_dir.strip()
        if ".." in Path(raw_wd).parts:
            raise MCPTransportSecurityError("STDIO working_dir must not contain '..' traversal.")
        resolved_wd = str(Path(raw_wd).resolve())
        for forbidden in _FORBIDDEN_STDIO_WORKDIRS:
            if resolved_wd == forbidden or resolved_wd.startswith(f"{forbidden}/"):
                raise MCPTransportSecurityError(
                    f"STDIO working_dir '{resolved_wd}' is inside restricted path '{forbidden}'."
                )
        if not os.path.isdir(resolved_wd):
            raise MCPTransportSecurityError(f"STDIO working_dir does not exist: '{resolved_wd}'.")


def build_sanitized_stdio_env(credential: MCPCredentialReference) -> dict[str, str]:
    """Construct a minimal subprocess environment stripping all host secrets."""
    safe_env: dict[str, str] = {
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "PYTHONUNBUFFERED": "1",
    }
    for key in _SAFE_STDIO_BASE_ENV_KEYS:
        val = os.environ.get(key)
        if val:
            safe_env[key] = val

    for env_key, secret_val in credential.env_vars.items():
        clean_key = env_key.strip()
        if not clean_key or "=" in clean_key or clean_key.upper() in _BLOCKED_SENSITIVE_ENV_VARS:
            raise MCPTransportSecurityError(
                f"Environment variable override '{clean_key}' is forbidden for STDIO subprocesses."
            )
        safe_env[clean_key] = secret_val.get_secret_value()

    return safe_env


def validate_json_schema_definition(schema: Any, *, max_bytes: int = 32768) -> dict[str, Any]:
    """Verify an external tool's JSON Schema is well-formed and within byte limits."""
    if schema is None:
        return {"type": "object", "properties": {}}
    if not isinstance(schema, dict):
        raise MCPSchemaValidationError("MCP tool inputSchema must be a JSON object.")

    try:
        serialized = json.dumps(schema, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise MCPSchemaValidationError(f"MCP tool inputSchema is not JSON serializable: {exc}") from exc

    if len(serialized.encode("utf-8")) > max_bytes:
        raise MCPSchemaValidationError(
            f"MCP tool inputSchema exceeds maximum size of {max_bytes} bytes."
        )

    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise MCPSchemaValidationError(f"Invalid JSON Schema in MCP tool definition: {exc.message}") from exc

    return schema


def validate_tool_arguments(arguments: Any, input_schema: dict[str, Any]) -> dict[str, Any]:
    """Strictly validate tool invocation arguments against the discovered JSON schema."""
    if arguments is None:
        normalized: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        normalized = arguments
    else:
        raise MCPSchemaValidationError("MCP tool arguments must be a JSON object.")

    try:
        jsonschema.validate(instance=normalized, schema=input_schema)
    except jsonschema.ValidationError as exc:
        path_str = ".".join(str(p) for p in exc.absolute_path) or "<root>"
        raise MCPSchemaValidationError(
            f"Invalid arguments at '{path_str}': {exc.message}",
            detail={"path": path_str, "validator": exc.validator},
        ) from exc
    except jsonschema.SchemaError as exc:
        raise MCPSchemaValidationError(f"Tool schema is invalid: {exc.message}") from exc

    return normalized


def compute_schema_fingerprint(
    *,
    tool_name: str,
    description: str,
    input_schema: dict[str, Any],
) -> str:
    """Compute canonical SHA-256 fingerprint of a tool's definition to detect tampering."""
    payload = json.dumps(
        {
            "name": tool_name,
            "description": description,
            "input_schema": input_schema,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_arguments_hash(arguments: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest of invocation arguments for approval binding."""
    payload = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
