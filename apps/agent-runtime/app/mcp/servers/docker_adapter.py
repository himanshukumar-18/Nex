"""
NEX Built-in MCP Adapter — Read-Only Container Proxy Adapter (Step 16).

Security guarantees:
  - NEVER mounts or opens `/var/run/docker.sock` and NEVER invokes `docker` CLI.
  - Operates strictly via an explicitly configured opt-in read-only HTTP proxy
    (`mcp_docker_proxy_url`). Fails closed when disabled.
  - Exposes ONLY read-only container listing, inspection, and log tailing.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.security import scrub_secrets_from_text

_CONTAINER_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


def _validate_container_id(container_id: str) -> str:
    clean = (container_id or "").strip()
    if not _CONTAINER_ID_RE.match(clean):
        raise ValueError(f"Invalid container identifier '{clean}'.")
    return clean


def build_docker_mcp_server(
    *,
    cfg: Settings | None = None,
    proxy_url: str | None = None,
    proxy_transport: httpx.AsyncBaseTransport | None = None,
) -> FastMCP:
    """Construct a read-only container inspection FastMCP server backed by an HTTP proxy."""
    effective_cfg = cfg or global_settings
    raw_url = proxy_url if proxy_url is not None else (effective_cfg.mcp_docker_proxy_url or "")
    base_url = raw_url.strip().rstrip("/")

    def _require_proxy() -> str:
        if not base_url:
            raise RuntimeError(
                "Docker inspection MCP adapter is disabled (mcp_docker_proxy_url not configured)."
            )
        return base_url

    mcp_srv = FastMCP("nex-docker-adapter")

    @mcp_srv.tool()
    async def list_containers(include_stopped: bool = False) -> dict[str, Any]:
        """Read-only: List containers via the configured read-only Docker HTTP proxy."""
        url = _require_proxy()
        async with httpx.AsyncClient(
            base_url=url,
            timeout=effective_cfg.mcp_tool_timeout_seconds,
            transport=proxy_transport,
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                "/containers/json",
                params={"all": "1" if include_stopped else "0"},
            )
            if resp.status_code >= 400:
                return {"success": False, "status_code": resp.status_code, "error": scrub_secrets_from_text(resp.text[:300])}
            raw = resp.json()
            containers = [
                {
                    "id": str(c.get("Id", ""))[:12],
                    "names": c.get("Names", []),
                    "image": c.get("Image", ""),
                    "state": c.get("State", ""),
                    "status": c.get("Status", ""),
                }
                for c in (raw if isinstance(raw, list) else [])[:100]
                if isinstance(c, dict)
            ]
            return {"success": True, "containers": containers}

    @mcp_srv.tool()
    async def inspect_container(container_id: str) -> dict[str, Any]:
        """Read-only: Retrieve non-secret state and health metadata for a container."""
        url = _require_proxy()
        cid = _validate_container_id(container_id)
        async with httpx.AsyncClient(
            base_url=url,
            timeout=effective_cfg.mcp_tool_timeout_seconds,
            transport=proxy_transport,
            follow_redirects=False,
        ) as client:
            resp = await client.get(f"/containers/{cid}/json")
            if resp.status_code >= 400:
                return {"success": False, "status_code": resp.status_code, "error": scrub_secrets_from_text(resp.text[:300])}
            data = resp.json()
            # Never return raw Config.Env which can hold application secrets
            return {
                "success": True,
                "id": str(data.get("Id", ""))[:12],
                "name": data.get("Name", ""),
                "state": data.get("State", {}),
                "image": (data.get("Config") or {}).get("Image", ""),
                "health": (data.get("State") or {}).get("Health", {}),
            }

    @mcp_srv.tool()
    async def get_container_logs(container_id: str, tail: int = 100) -> dict[str, Any]:
        """Read-only: Fetch bounded, secret-scrubbed stdout/stderr container log lines."""
        url = _require_proxy()
        cid = _validate_container_id(container_id)
        safe_tail = max(1, min(int(tail), 500))
        async with httpx.AsyncClient(
            base_url=url,
            timeout=effective_cfg.mcp_tool_timeout_seconds,
            transport=proxy_transport,
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                f"/containers/{cid}/logs",
                params={"stdout": "1", "stderr": "1", "tail": str(safe_tail)},
            )
            if resp.status_code >= 400:
                return {"success": False, "status_code": resp.status_code, "error": scrub_secrets_from_text(resp.text[:300])}
            text = scrub_secrets_from_text(resp.text[:65536])
            return {"success": True, "container_id": cid, "logs": text}

    return mcp_srv
