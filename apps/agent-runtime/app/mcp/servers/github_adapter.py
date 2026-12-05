"""
NEX Built-in MCP Adapter — GitHub Adapter (Step 16).

Reuses NEX's existing Django GitHub App & Repository Intelligence layer rather
than duplicating GitHub App JWT/token minting inside agent-runtime. Optional direct
GitHub API read queries use only ephemerally injected installation/user tokens
from MCPCredentialReference and SSRF-validated HTTPS clients.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.security import scrub_secrets_from_text

from mcp.server.fastmcp import FastMCP

_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9._-]{1,100}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")

TokenRefresher = Callable[[bool], Awaitable[tuple[str | None, datetime | None]]]


def _validate_repo_segment(value: str, label: str) -> str:
    clean = (value or "").strip()
    if not _SEGMENT_RE.match(clean) or ".." in clean:
        raise ValueError(f"Invalid GitHub {label}: '{clean}'.")
    return clean


class GitHubInstallationTokenManager:
    """Manages short-lived GitHub App installation tokens with expiry checks and refresh."""

    def __init__(
        self,
        *,
        initial_token: str | None = None,
        expires_at: datetime | None = None,
        refresher: TokenRefresher | None = None,
        refresh_skew_seconds: int = 60,
    ) -> None:
        self._token = initial_token
        self._expires_at = expires_at
        self._refresher = refresher
        self._skew = timedelta(seconds=max(0, int(refresh_skew_seconds)))
        self._lock = asyncio.Lock()

    def update(self, token: str | None, expires_at: datetime | None = None) -> None:
        """Update cached credential from an authoritative policy authorization."""
        if token:
            self._token = token
        if expires_at is not None:
            self._expires_at = expires_at

    def _needs_refresh(self) -> bool:
        if not self._token:
            return self._refresher is not None
        if self._expires_at is None:
            return False
        exp = (
            self._expires_at.replace(tzinfo=UTC)
            if self._expires_at.tzinfo is None
            else self._expires_at.astimezone(UTC)
        )
        return datetime.now(UTC) >= (exp - self._skew)

    async def get_token(self, *, force_refresh: bool = False) -> str | None:
        """Return valid cached token or refresh when missing, expired, or explicitly forced."""
        if not force_refresh and not self._needs_refresh():
            return self._token
        if self._refresher is None:
            if not force_refresh and self._token and not self._needs_refresh():
                return self._token
            if self._expires_at is not None:
                exp = (
                    self._expires_at.replace(tzinfo=UTC)
                    if self._expires_at.tzinfo is None
                    else self._expires_at.astimezone(UTC)
                )
                if datetime.now(UTC) >= exp:
                    raise PermissionError("GitHub App installation token expired and no refresher is available.")
            return self._token

        async with self._lock:
            if not force_refresh and not self._needs_refresh():
                return self._token
            new_token, new_exp = await self._refresher(True)
            if not new_token:
                raise PermissionError("Failed to refresh GitHub App installation token.")
            self._token = new_token
            self._expires_at = new_exp
            return self._token


def build_github_mcp_server(
    *,
    cfg: Settings | None = None,
    github_token: str | None = None,
    token_expires_at: datetime | None = None,
    token_refresher: TokenRefresher | None = None,
    bound_repository_id: str | None = None,
    bound_repository_full_name: str | None = None,
    bound_run_id: str | None = None,
    bound_user_id: str | None = None,
    require_bound_scope: bool = False,
    github_api_base: str = "https://api.github.com",
    backend_transport: httpx.AsyncBaseTransport | None = None,
    github_transport: httpx.AsyncBaseTransport | None = None,
) -> FastMCP:
    """Construct an in-memory FastMCP server wrapping repository-isolated GitHub & NEX Repo tools."""
    effective_cfg = cfg or global_settings
    token_mgr = GitHubInstallationTokenManager(
        initial_token=github_token,
        expires_at=token_expires_at,
        refresher=token_refresher,
    )
    mcp_srv = FastMCP("nex-github-adapter")
    mcp_srv._nex_token_manager = token_mgr  # type: ignore[attr-defined]

    clean_bound_repo_id = (bound_repository_id or "").strip() or None
    clean_bound_full_name = (bound_repository_full_name or "").strip() or None
    clean_bound_run_id = (bound_run_id or "").strip() or None
    clean_bound_user_id = (bound_user_id or "").strip() or None

    def _resolve_owner_repo(req_owner: str, req_repo: str) -> tuple[str, str]:
        if clean_bound_full_name and "/" in clean_bound_full_name:
            raw_owner, raw_repo = clean_bound_full_name.split("/", 1)
            auth_owner = _validate_repo_segment(raw_owner, "owner")
            auth_repo = _validate_repo_segment(raw_repo, "repo")
            supplied_owner = (req_owner or "").strip()
            supplied_repo = (req_repo or "").strip()
            if supplied_owner and supplied_owner.lower() != auth_owner.lower():
                raise PermissionError(
                    "Requested GitHub owner does not match authorized repository scope."
                )
            if supplied_repo and supplied_repo.lower() != auth_repo.lower():
                raise PermissionError(
                    "Requested GitHub repository does not match authorized repository scope."
                )
            return auth_owner, auth_repo

        if require_bound_scope:
            raise PermissionError("GitHub MCP operation requires an authorized repository binding.")

        return _validate_repo_segment(req_owner, "owner"), _validate_repo_segment(req_repo, "repo")

    async def _github_get(path: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
        base = github_api_base.rstrip("/")
        if not base.startswith("https://") and github_transport is None:
            raise ValueError("GitHub API endpoint must use HTTPS.")

        async def _send(tok: str | None) -> httpx.Response:
            headers: dict[str, str] = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
            async with httpx.AsyncClient(
                base_url=base,
                timeout=effective_cfg.mcp_tool_timeout_seconds,
                transport=github_transport,
                follow_redirects=False,
            ) as client:
                return await client.get(path, params=params, headers=headers)

        active_token = await token_mgr.get_token(force_refresh=False)
        resp = await _send(active_token)
        if resp.status_code == 401 and token_refresher is not None:
            refreshed = await token_mgr.get_token(force_refresh=True)
            resp = await _send(refreshed)
        return resp

    @mcp_srv.tool()
    async def get_repository_intelligence(repository_id: str = "") -> dict[str, Any]:
        """Read-only: Fetch NEX indexed repository architecture, symbols, and metadata."""
        supplied_id = (repository_id or "").strip()
        if clean_bound_repo_id:
            if supplied_id and supplied_id.lower() != clean_bound_repo_id.lower():
                raise PermissionError(
                    "Requested repository_id does not match authorized MCP repository scope."
                )
            target_repo_id = clean_bound_repo_id
        elif require_bound_scope:
            raise PermissionError(
                "GitHub repository intelligence tool requires an authorized repository scope."
            )
        else:
            if not _UUID_RE.match(supplied_id):
                raise ValueError("Invalid repository_id UUID format.")
            target_repo_id = supplied_id

        if not _UUID_RE.match(target_repo_id):
            raise ValueError("Invalid repository_id UUID format.")

        params: dict[str, str] | None = None
        if require_bound_scope or clean_bound_run_id or clean_bound_user_id:
            if not clean_bound_run_id or not clean_bound_user_id:
                raise PermissionError(
                    "GitHub repository intelligence tool requires authorized run_id and user_id context."
                )
            params = {
                "run_id": clean_bound_run_id,
                "user_id": clean_bound_user_id,
                "source": "mcp",
            }

        async with httpx.AsyncClient(
            base_url=effective_cfg.backend_url,
            timeout=effective_cfg.backend_timeout_seconds,
            transport=backend_transport,
        ) as client:
            resp = await client.get(
                f"/api/v1/internal/repositories/{target_repo_id}/intelligence/",
                params=params,
                headers={"X-Internal-Service-Key": effective_cfg.internal_service_secret},
            )
            if resp.status_code >= 400:
                return {
                    "success": False,
                    "status_code": resp.status_code,
                    "error": scrub_secrets_from_text(resp.text[:300]),
                }
            data = resp.json()
            return {"success": True, "repository_id": target_repo_id, "intelligence": data}

    @mcp_srv.tool()
    async def list_pull_requests(
        owner: str = "",
        repo: str = "",
        state: str = "open",
        limit: int = 20,
    ) -> dict[str, Any]:
        """Read-only: List pull requests for the authorized GitHub repository (bounded results)."""
        clean_owner, clean_repo = _resolve_owner_repo(owner, repo)
        clean_state = state if state in ("open", "closed", "all") else "open"
        per_page = max(1, min(int(limit), 50))

        resp = await _github_get(
            f"/repos/{clean_owner}/{clean_repo}/pulls",
            params={"state": clean_state, "per_page": per_page},
        )
        if resp.status_code >= 400:
            return {
                "success": False,
                "status_code": resp.status_code,
                "error": scrub_secrets_from_text(resp.text[:300]),
            }
        items = resp.json()
        if not isinstance(items, list):
            items = []
        return {
            "success": True,
            "repository": f"{clean_owner}/{clean_repo}",
            "pull_requests": [
                {
                    "number": pr.get("number"),
                    "title": scrub_secrets_from_text(str(pr.get("title", "")))[:200],
                    "state": pr.get("state"),
                    "author": ((pr.get("user") or {}).get("login") or ""),
                    "html_url": pr.get("html_url"),
                    "head_ref": ((pr.get("head") or {}).get("ref") or ""),
                    "base_ref": ((pr.get("base") or {}).get("ref") or ""),
                }
                for pr in items[:per_page]
                if isinstance(pr, dict)
            ],
        }

    @mcp_srv.tool()
    async def get_pull_request_detail(
        owner: str = "",
        repo: str = "",
        pull_number: int = 1,
    ) -> dict[str, Any]:
        """Read-only: Fetch metadata summary for a single GitHub pull request in the authorized repo."""
        clean_owner, clean_repo = _resolve_owner_repo(owner, repo)
        num = int(pull_number)
        if num <= 0:
            raise ValueError("pull_number must be positive.")

        resp = await _github_get(f"/repos/{clean_owner}/{clean_repo}/pulls/{num}")
        if resp.status_code >= 400:
            return {
                "success": False,
                "status_code": resp.status_code,
                "error": scrub_secrets_from_text(resp.text[:300]),
            }
        pr = resp.json()
        return {
            "success": True,
            "repository": f"{clean_owner}/{clean_repo}",
            "number": pr.get("number"),
            "title": scrub_secrets_from_text(str(pr.get("title", "")))[:250],
            "body": scrub_secrets_from_text(str(pr.get("body", "")))[:2000],
            "state": pr.get("state"),
            "mergeable": pr.get("mergeable"),
            "changed_files": pr.get("changed_files"),
            "additions": pr.get("additions"),
            "deletions": pr.get("deletions"),
        }

    return mcp_srv
