"""
NEX Built-in MCP Adapter — Domain-Allowlisted Browser/Web Inspector Adapter (Step 16).

Security guarantees:
  - Never bundles Chromium/Playwright inside agent-runtime.
  - Enforces explicit domain allowlists (`allowed_domains` / `mcp_browser_allowed_domains`)
    failing closed when no domains are allowlisted.
  - Enforces full SSRF validation (`validate_http_endpoint`) blocking private/link-local/
    metadata IPs and internal hostnames.
  - Disables implicit HTTP redirects (`follow_redirects=False`) and caps response bytes.
"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlparse

import httpx
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.exceptions import MCPTransportSecurityError
from app.mcp.security import (
    _host_matches_allowlist,
    build_ssrf_safe_httpx_client,
    scrub_secrets_from_text,
    validate_http_endpoint,
)

from mcp.server.fastmcp import FastMCP

_TAG_STRIP_RE = re.compile(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>|<[^>]+>", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_TITLE_RE = re.compile(r"<title[^>]*>([\s\S]*?)</title>", re.IGNORECASE)


def validate_browser_url(
    url: str,
    *,
    allowed_domains: list[str],
    cfg: Settings,
    resolve_dns: bool = True,
) -> str:
    """Validate target URL against browser domain allowlist AND SSRF protection."""
    clean_domains = [d.strip().lower() for d in allowed_domains if d and d.strip()]
    if not clean_domains:
        raise MCPTransportSecurityError(
            "Browser MCP adapter blocked URL because no allowed domains are configured."
        )

    browser_cfg = cfg.model_copy(update={"mcp_allowed_hosts": clean_domains})
    validated = validate_http_endpoint(url, cfg=browser_cfg, resolve_dns=resolve_dns)
    hostname = (urlparse(validated).hostname or "").strip().lower().rstrip(".")
    if not _host_matches_allowlist(hostname, clean_domains):
        raise MCPTransportSecurityError(
            f"Domain '{hostname}' is not in the configured mcp_browser_allowed_domains allowlist."
        )
    return str(validated)


def _extract_safe_page_summary(raw_html: str) -> tuple[str, str]:
    title_m = _TITLE_RE.search(raw_html)
    title = html.unescape(title_m.group(1)).strip()[:200] if title_m else ""
    stripped = _TAG_STRIP_RE.sub(" ", raw_html)
    text = _WHITESPACE_RE.sub(" ", html.unescape(stripped)).strip()
    return scrub_secrets_from_text(title), scrub_secrets_from_text(text)


def build_browser_mcp_server(
    *,
    cfg: Settings | None = None,
    allowed_domains: list[str] | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> FastMCP:
    """Construct a domain-allowlisted, SSRF-guarded Browser/Web inspection FastMCP server."""
    effective_cfg = cfg or global_settings
    domains = list(
        allowed_domains
        if allowed_domains is not None
        else effective_cfg.mcp_browser_allowed_domains
    )

    mcp_srv = FastMCP("nex-browser-adapter")

    @mcp_srv.tool()
    def check_url_policy(url: str) -> dict[str, Any]:
        """Read-only: Verify whether a target URL satisfies NEX domain allowlist and SSRF rules."""
        try:
            clean = validate_browser_url(
                url,
                allowed_domains=domains,
                cfg=effective_cfg,
                resolve_dns=(http_transport is None),
            )
            return {"allowed": True, "url": clean}
        except Exception as exc:
            return {"allowed": False, "url": url, "reason": scrub_secrets_from_text(str(exc))}

    @mcp_srv.tool()
    async def fetch_page_summary(url: str, max_chars: int = 8000) -> dict[str, Any]:
        """Read-only: Fetch bounded, untrusted page text from an allowlisted HTTPS domain."""
        clean_url = validate_browser_url(
            url,
            allowed_domains=domains,
            cfg=effective_cfg,
            resolve_dns=(http_transport is None),
        )
        char_cap = max(500, min(int(max_chars), 32000))
        byte_cap = min(effective_cfg.mcp_max_response_bytes, 262_144)

        browser_cfg = effective_cfg.model_copy(update={"mcp_allowed_hosts": list(domains)})
        async with build_ssrf_safe_httpx_client(
            endpoint_url=clean_url,
            headers={"User-Agent": "NEX-MCP-Browser-Inspector/1.0", "Accept": "text/html,application/json,text/plain"},
            timeout_seconds=effective_cfg.mcp_tool_timeout_seconds,
            cfg=browser_cfg,
            transport=http_transport,
        ) as client:
            resp = await client.get(clean_url)
            if 300 <= resp.status_code < 400:
                raise MCPTransportSecurityError(
                    f"HTTP redirect from '{clean_url}' blocked by browser SSRF policy."
                )
            content_type = (resp.headers.get("content-type") or "").lower()
            raw_bytes = resp.content[:byte_cap]
            raw_text = raw_bytes.decode("utf-8", errors="replace")
            if "html" in content_type or "<html" in raw_text[:256].lower():
                title, text = _extract_safe_page_summary(raw_text)
            else:
                title = ""
                text = scrub_secrets_from_text(raw_text)

            return {
                "url": clean_url,
                "status_code": resp.status_code,
                "content_type": content_type,
                "title": title,
                "text": text[:char_cap],
                "truncated": len(text) > char_cap or len(resp.content) > byte_cap,
            }

    return mcp_srv
