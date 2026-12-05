"""NEX MCP — Server & Tool Registry Service (Step 16).

Handles server validation, runtime configuration serialization, discovery
synchronization from FastAPI, schema fingerprint tampering invalidation,
and enable/disable lifecycle controls.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit_logs.models import SecurityAuditEvent
from apps.mcp.models import MCPApprovalRequest, MCPServer, MCPTool
from apps.mcp.services.credentials import (
    configure_server_credential,
    resolve_runtime_credential_payload,
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SHELL_METACHARS = re.compile(r"[;&|`$><\r\n\0]")
_DISALLOWED_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "csh", "fish", "cmd", "cmd.exe", "powershell", "pwsh"})
_BLOCKED_HOSTS = frozenset(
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


class MCPRegistryValidationError(ValueError):
    """Raised when server registration or configuration fails security validation."""


def _host_matches_allowlist(hostname: str, allowlist: list[str]) -> bool:
    """Check whether hostname matches an explicit allowlist (exact or *.subdomain)."""
    clean_host = hostname.lower().rstrip(".")
    for entry in allowlist:
        pattern = str(entry).strip().lower().rstrip(".")
        if not pattern:
            continue
        if pattern.startswith("*."):
            suffix = pattern[1:]
            if clean_host.endswith(suffix) and len(clean_host) > len(suffix):
                return True
        elif clean_host == pattern:
            return True
    return False


def validate_server_transport_config(
    *,
    transport: str,
    endpoint_url: str = "",
    command: str = "",
    args: list[str] | None = None,
    working_dir: str = "",
    adapter_name: str = "",
    user: Any = None,
) -> None:
    """Validate transport parameters at registration/update time (defense in depth)."""
    if transport == MCPServer.Transport.STREAMABLE_HTTP:
        clean_url = (endpoint_url or "").strip()
        if not clean_url:
            raise MCPRegistryValidationError("endpoint_url is required for streamable_http transport.")
        parsed = urlparse(clean_url)
        scheme = (parsed.scheme or "").lower()
        hostname = (parsed.hostname or "").strip().lower().rstrip(".")
        if scheme not in ("http", "https") or not hostname:
            raise MCPRegistryValidationError("endpoint_url must be a valid HTTP/HTTPS URL.")
        if parsed.username or parsed.password:
            raise MCPRegistryValidationError("Embedded credentials in endpoint_url are not allowed.")
        require_https = getattr(settings, "MCP_REQUIRE_HTTPS", True)
        allow_localhost = getattr(settings, "MCP_ALLOW_LOCALHOST", False)
        is_localhost = hostname in ("localhost", "127.0.0.1", "::1")
        if require_https and scheme != "https" and not (allow_localhost and is_localhost):
            raise MCPRegistryValidationError("HTTPS is required for remote MCP endpoints.")
        if hostname in _BLOCKED_HOSTS or hostname.endswith(".internal") or hostname.endswith(".local"):
            raise MCPRegistryValidationError(f"Blocked internal or metadata hostname '{hostname}'.")
        allowed_hosts = [
            str(entry).strip().lower()
            for entry in (getattr(settings, "MCP_ALLOWED_HOSTS", []) or [])
            if str(entry).strip()
        ]
        if allowed_hosts and not _host_matches_allowlist(hostname, allowed_hosts):
            raise MCPRegistryValidationError(
                f"MCP host '{hostname}' is not in the configured MCP_ALLOWED_HOSTS allowlist."
            )
        try:
            ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(hostname)
        except ValueError:
            ip_obj = None

        if ip_obj is not None:
            if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_reserved:
                raise MCPRegistryValidationError(f"Blocked IP address '{hostname}'.")
            if ip_obj.is_loopback and not allow_localhost:
                raise MCPRegistryValidationError(f"Loopback IP '{hostname}' is disallowed by policy.")
            if ip_obj.is_private and not (ip_obj.is_loopback and allow_localhost):
                raise MCPRegistryValidationError(f"Private network IP '{hostname}' is disallowed by SSRF policy.")
    elif transport == MCPServer.Transport.STDIO:
        if user is not None and not getattr(user, "is_admin", False):
            raise MCPRegistryValidationError("Only administrators may configure STDIO MCP servers.")
        clean_cmd = (command or "").strip()
        if not clean_cmd or any(c.isspace() for c in clean_cmd) or _SHELL_METACHARS.search(clean_cmd):
            raise MCPRegistryValidationError("STDIO command must be a valid single executable without shell characters.")
        base = Path(clean_cmd).name.lower()
        if base in _DISALLOWED_SHELLS:
            raise MCPRegistryValidationError(f"Shell binary '{base}' cannot be configured as an MCP STDIO command.")
        allowed = {x.strip().lower() for x in getattr(settings, "MCP_STDIO_ALLOWED_COMMANDS", []) if x.strip()}
        if not allowed or (clean_cmd.lower() not in allowed and base not in allowed):
            raise MCPRegistryValidationError(f"STDIO command '{clean_cmd}' is not in MCP_STDIO_ALLOWED_COMMANDS.")
        for item in args or []:
            if not isinstance(item, str) or "\x00" in item or "\n" in item or "\r" in item:
                raise MCPRegistryValidationError("STDIO args must be safe strings without control characters.")
        if working_dir and ".." in Path(working_dir).parts:
            raise MCPRegistryValidationError("working_dir cannot contain '..' directory traversal.")
    elif transport == MCPServer.Transport.INTERNAL_ADAPTER:
        clean_adapter = (adapter_name or "").strip().lower()
        if not clean_adapter:
            raise MCPRegistryValidationError("adapter_name is required for internal_adapter transport.")
        if clean_adapter == "filesystem" and (working_dir or "").strip():
            raise MCPRegistryValidationError(
                "Custom working_dir is not permitted for filesystem adapter; workspace root is resolved deterministically from authorized repository ID."
            )
        if working_dir:
            clean_wd = working_dir.strip()
            if ".." in Path(clean_wd).parts:
                raise MCPRegistryValidationError("working_dir cannot contain '..' directory traversal.")
            resolved_str = str(Path(clean_wd).resolve(strict=False))
            for forbidden in ("/", "/etc", "/proc", "/sys", "/root", "/run/secrets", "/var/run", "/boot", "/dev"):
                if resolved_str == forbidden or (forbidden != "/" and resolved_str.startswith(f"{forbidden}/")):
                    raise MCPRegistryValidationError(
                        f"working_dir '{clean_wd}' references a restricted system or secret path."
                    )
    else:
        raise MCPRegistryValidationError(f"Unsupported transport '{transport}'.")


class MCPRegistryService:
    """Authoritative Django service managing persisted MCP servers and discovered tools."""

    @classmethod
    def register_server(
        cls,
        *,
        owner: Any,
        name: str,
        slug: str,
        transport: str,
        repository: Any = None,
        description: str = "",
        endpoint_url: str = "",
        command: str = "",
        args: list[str] | None = None,
        working_dir: str = "",
        adapter_name: str = "",
        default_risk_level: str = MCPServer.RiskLevel.READ,
        allowed_domains: list[str] | None = None,
        connect_timeout_seconds: float = 10.0,
        tool_timeout_seconds: float = 30.0,
        credential_payload: dict[str, Any] | None = None,
        is_builtin: bool = False,
        request: Any = None,
    ) -> MCPServer:
        clean_slug = (slug or "").strip().lower()
        if not _SLUG_RE.match(clean_slug):
            raise MCPRegistryValidationError(
                "Server slug must match ^[a-z0-9][a-z0-9_-]{0,63}$."
            )
        if repository is not None and repository.owner_id != owner.id and not getattr(owner, "is_admin", False):
            raise MCPRegistryValidationError("You do not own the target repository.")

        validate_server_transport_config(
            transport=transport,
            endpoint_url=endpoint_url,
            command=command,
            args=args,
            working_dir=working_dir,
            adapter_name=adapter_name,
            user=owner,
        )

        with transaction.atomic():
            server = MCPServer.objects.create(
                owner=owner,
                repository=repository,
                name=name.strip(),
                slug=clean_slug,
                description=description.strip(),
                transport=transport,
                endpoint_url=endpoint_url.strip(),
                command=command.strip(),
                args=list(args or []),
                working_dir=working_dir.strip(),
                adapter_name=adapter_name.strip(),
                default_risk_level=default_risk_level,
                allowed_domains=list(allowed_domains or []),
                connect_timeout_seconds=float(connect_timeout_seconds),
                tool_timeout_seconds=float(tool_timeout_seconds),
                is_builtin=is_builtin,
            )
            cred = credential_payload or {}
            configure_server_credential(
                server=server,
                auth_type=cred.get("auth_type", "none"),
                header_name=cred.get("header_name", "Authorization"),
                env_var_name=cred.get("env_var_name", ""),
                secret_path=cred.get("secret_path", ""),
                raw_secret=cred.get("raw_secret", ""),
                env_var_mappings=cred.get("env_var_mappings"),
                actor=owner,
            )

        SecurityAuditEvent.record(
            SecurityAuditEvent.EventType.MCP_SERVER_CREATED,
            user=owner,
            request=request,
            metadata={"server_id": str(server.id), "slug": server.slug, "transport": server.transport},
        )
        return server

    @classmethod
    def build_runtime_config_payload(
        cls,
        server: MCPServer,
        *,
        user: Any = None,
        repository: Any = None,
        include_credentials: bool = True,
        force_refresh_credentials: bool = False,
    ) -> dict[str, Any]:
        """Build sanitized runtime configuration payload for FastAPI internal execution."""
        effective_repo = repository or server.repository
        credential_data = (
            resolve_runtime_credential_payload(
                server,
                user=user,
                repository=effective_repo,
                force_refresh=force_refresh_credentials,
            )
            if include_credentials
            else {
                "auth_type": "none",
                "header_name": "Authorization",
                "secret_value": None,
                "expires_at": None,
                "env_vars": {},
            }
        )
        return {
            "server_id": str(server.id),
            "slug": server.slug,
            "name": server.name,
            "transport": server.transport,
            "is_enabled": server.is_enabled,
            "is_builtin": server.is_builtin,
            "adapter_name": server.adapter_name,
            "repository_id": str(effective_repo.id) if effective_repo else None,
            "repository_full_name": effective_repo.full_name if effective_repo else "",
            "endpoint_url": server.endpoint_url,
            "command": server.command,
            "args": list(server.args or []),
            "working_dir": server.working_dir,
            "connect_timeout_seconds": server.connect_timeout_seconds,
            "tool_timeout_seconds": server.tool_timeout_seconds,
            "default_risk_level": server.default_risk_level,
            "allowed_domains": list(server.allowed_domains or []),
            "credential": credential_data,
        }

    @classmethod
    def sync_discovered_tools(
        cls,
        *,
        server: MCPServer,
        capabilities: dict[str, Any] | None = None,
        tools_payload: list[dict[str, Any]] | None = None,
        metadata_fingerprint: str = "",
        status: str = MCPServer.Status.CONNECTED,
        error_message: str = "",
    ) -> dict[str, Any]:
        """Synchronize discovered tools from FastAPI into PostgreSQL safely."""
        now = timezone.now()
        incoming = tools_payload or []
        seen_names: set[str] = set()
        fingerprint_changed: list[str] = []

        with transaction.atomic():
            srv = MCPServer.objects.select_for_update().get(pk=server.pk)
            srv.status = status
            srv.last_error = error_message[:1024]
            if capabilities is not None:
                srv.capabilities = capabilities
            if metadata_fingerprint:
                srv.metadata_fingerprint = metadata_fingerprint[:64]
            if status == MCPServer.Status.CONNECTED:
                srv.last_connected_at = now
            srv.save()

            existing_by_name = {t.name: t for t in srv.tools.all()}

            for item in incoming:
                raw_name = str(item.get("name", "")).strip()
                if not raw_name:
                    continue
                seen_names.add(raw_name)
                ns_name = f"mcp.{srv.slug}.{raw_name}"
                new_fp = str(item.get("schema_fingerprint", ""))[:64]
                risk = str(item.get("risk_level") or srv.default_risk_level)
                if risk not in {c[0] for c in MCPServer.RiskLevel.choices}:
                    risk = srv.default_risk_level

                existing = existing_by_name.get(raw_name)
                if existing is None:
                    MCPTool.objects.create(
                        server=srv,
                        name=raw_name,
                        namespaced_name=ns_name,
                        description=str(item.get("description", ""))[:4096],
                        input_schema=item.get("input_schema") or {"type": "object", "properties": {}},
                        schema_fingerprint=new_fp,
                        risk_level=risk,
                        requires_approval=bool(
                            item.get("requires_approval")
                            or risk in (MCPServer.RiskLevel.WRITE, MCPServer.RiskLevel.SENSITIVE)
                        ),
                        is_enabled=True,
                        is_available=True,
                        discovered_at=now,
                        annotations=item.get("annotations") or {},
                    )
                else:
                    schema_mutated = bool(existing.schema_fingerprint and new_fp and existing.schema_fingerprint != new_fp)
                    existing.namespaced_name = ns_name
                    existing.description = str(item.get("description", ""))[:4096]
                    existing.input_schema = item.get("input_schema") or {"type": "object", "properties": {}}
                    existing.schema_fingerprint = new_fp
                    existing.is_available = True
                    existing.discovered_at = now
                    existing.annotations = item.get("annotations") or {}
                    if schema_mutated:
                        # Rug-pull defense: force re-approval and invalidate pending approvals
                        existing.requires_approval = True
                        fingerprint_changed.append(ns_name)
                        MCPApprovalRequest.objects.filter(
                            tool=existing,
                            status__in=[
                                MCPApprovalRequest.Status.PENDING,
                                MCPApprovalRequest.Status.APPROVED,
                            ],
                        ).update(
                            status=MCPApprovalRequest.Status.CANCELLED,
                            decision_reason="Cancelled automatically due to MCP tool schema change.",
                        )
                    existing.save()

            # Mark disappeared tools unavailable without losing permission/audit FK history
            for old_name, old_tool in existing_by_name.items():
                if old_name not in seen_names and old_tool.is_available:
                    old_tool.is_available = False
                    old_tool.save(update_fields=["is_available", "updated_at"])

        return {
            "server_id": str(server.id),
            "total_tools": len(seen_names),
            "fingerprint_changed": sorted(fingerprint_changed),
        }
