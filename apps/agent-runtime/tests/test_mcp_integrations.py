"""Tests for Stage 16F: Built-in NEX MCP Adapters & FastAPI Internal MCP Router."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.core.config import Settings, settings
from app.main import app
from app.mcp.contracts import (
    MCPPolicyContext,
    MCPServerConfig,
    MCPToolCallRequest,
    MCPTransportType,
)
from app.mcp.exceptions import MCPPolicyDeniedError, MCPTransportSecurityError
from app.mcp.manager import MCPConnectionManager, mcp_connection_manager
from app.mcp.policy import MCPPolicyEngine
from app.mcp.registry import MCPToolRegistry, mcp_tool_registry
from app.mcp.servers import resolve_builtin_adapter_factory
from app.mcp.servers.browser_adapter import build_browser_mcp_server
from app.mcp.servers.database_adapter import (
    build_database_mcp_server,
    validate_readonly_sql,
)
from app.mcp.servers.docker_adapter import build_docker_mcp_server
from app.mcp.servers.filesystem_adapter import build_filesystem_mcp_server
from app.mcp.servers.github_adapter import (
    GitHubInstallationTokenManager,
    build_github_mcp_server,
)
from app.mcp.workspace import (
    MCPWorkspaceError,
    resolve_authorized_repository_workspace,
    validate_repository_uuid,
)


@pytest.mark.asyncio
async def test_filesystem_adapter_bounds_paths_symlinks_and_secrets(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "README.md").write_text("Hello NEX\ntoken=ghp_abc1234567890123", encoding="utf-8")
    (workspace / ".env").write_text("SECRET_KEY=topsecret", encoding="utf-8")
    (workspace / "private.key").write_text("-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_DATA", encoding="utf-8")
    (workspace / "escape_link.txt").symlink_to(outside)

    mgr = MCPConnectionManager(cfg=Settings())
    await mgr.connect(
        MCPServerConfig(
            server_id="fs-1",
            slug="fs",
            name="FS Adapter",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="filesystem",
            working_dir=str(workspace),
        ),
        in_memory_server_factory=lambda: build_filesystem_mcp_server(workspace_root=workspace),
    )
    try:
        listing = await mgr.call_tool(server_id="fs-1", tool_name="list_directory", arguments={"relative_path": "."})
        names = [e["name"] for e in (listing.structured_content or {}).get("entries", [])]
        assert "README.md" in names
        assert ".env" not in names
        assert "private.key" not in names
        assert "escape_link.txt" not in names

        readme = await mgr.call_tool(server_id="fs-1", tool_name="read_file", arguments={"relative_path": "README.md"})
        content = (readme.structured_content or {}).get("content", "")
        assert "Hello NEX" in content
        assert "ghp_abc1234567890123" not in content
        assert "[REDACTED]" in content

        # Traversal, sensitive file, and symlink escape must all error cleanly
        for bad_path in ("../../etc/passwd", ".env", "private.key", "escape_link.txt"):
            res = await mgr.call_tool(server_id="fs-1", tool_name="read_file", arguments={"relative_path": bad_path})
            assert res.is_error is True

        search = await mgr.call_tool(server_id="fs-1", tool_name="search_files", arguments={"query": "topsecret"})
        assert (search.structured_content or {}).get("matches") == []
    finally:
        await mgr.shutdown()


@pytest.mark.asyncio
async def test_database_adapter_enforces_strict_readonly_sql_and_masking(tmp_path: Path) -> None:
    db_path = tmp_path / "readonly_test.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password_hash TEXT)")
    conn.execute("INSERT INTO users (email, password_hash) VALUES ('alice@nex.dev', 'hash-secret-1'), ('bob@nex.dev', 'hash-secret-2')")
    conn.commit()
    conn.close()

    for bad_sql in [
        "DELETE FROM users",
        "INSERT INTO users VALUES (3, 'x', 'y')",
        "DROP TABLE users",
        "SELECT 1; DROP TABLE users",
        "UPDATE users SET email='hacked'",
        "PRAGMA writable_schema = ON",
    ]:
        with pytest.raises(ValueError):
            validate_readonly_sql(bad_sql)

    assert validate_readonly_sql("WITH cte AS (SELECT id FROM users) SELECT * FROM cte;") == (
        "WITH cte AS (SELECT id FROM users) SELECT * FROM cte"
    )

    mgr = MCPConnectionManager(cfg=Settings())
    dsn = f"sqlite:///{db_path}"
    await mgr.connect(
        MCPServerConfig(
            server_id="db-1",
            slug="db",
            name="DB Adapter",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="database",
        ),
        in_memory_server_factory=lambda: build_database_mcp_server(readonly_dsn=dsn),
    )
    try:
        tables = await mgr.call_tool(server_id="db-1", tool_name="list_tables", arguments={})
        assert any(t["name"] == "users" for t in (tables.structured_content or {}).get("tables", []))

        query_res = await mgr.call_tool(
            server_id="db-1",
            tool_name="run_readonly_query",
            arguments={"sql": "SELECT id, email, password_hash FROM users ORDER BY id", "max_rows": 1},
        )
        sc = query_res.structured_content or {}
        assert sc["row_count"] == 1
        assert sc["truncated"] is True
        assert sc["rows"][0]["email"] == "alice@nex.dev"
        assert sc["rows"][0]["password_hash"] == "[REDACTED]"

        mut_res = await mgr.call_tool(
            server_id="db-1",
            tool_name="run_readonly_query",
            arguments={"sql": "DELETE FROM users"},
        )
        assert mut_res.is_error is True
    finally:
        await mgr.shutdown()


@pytest.mark.asyncio
async def test_github_docker_and_browser_adapters_security_and_protocol() -> None:
    def _gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/intelligence/"):
            return httpx.Response(200, json={"total_files": 42, "languages": ["Python"]})
        if request.url.path == "/repos/nex/core/pulls":
            return httpx.Response(
                200,
                json=[{"number": 7, "title": "Add MCP support", "state": "open", "user": {"login": "alice"}}],
            )
        return httpx.Response(404)

    def _docker_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            return httpx.Response(200, json=[{"Id": "abcdef1234567890", "Names": ["/nex-backend"], "State": "running"}])
        if request.url.path == "/containers/abcdef123456/logs":
            return httpx.Response(200, text="Started ok\nAuthorization: Bearer sk-verysecret123456789")
        return httpx.Response(404)

    def _browser_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "docs.example.com" and request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://169.254.169.254/"})
        if request.url.host == "docs.example.com":
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                text="<html><head><title>NEX Docs</title><script>evil()</script></head><body><h1>Docs</h1></body></html>",
            )
        return httpx.Response(404)

    cfg = Settings(
        backend_url="http://backend.test",
        internal_service_secret="sec-1",
        mcp_require_https=True,
        mcp_allow_localhost=False,
    )
    mgr = MCPConnectionManager(cfg=cfg)
    transport_gh = httpx.MockTransport(_gh_handler)
    transport_dk = httpx.MockTransport(_docker_handler)
    transport_br = httpx.MockTransport(_browser_handler)

    await mgr.connect(
        MCPServerConfig(server_id="gh-1", slug="github", name="GH", transport=MCPTransportType.INTERNAL_ADAPTER, adapter_name="github"),
        in_memory_server_factory=lambda: build_github_mcp_server(
            cfg=cfg, github_token="ghp_test123", backend_transport=transport_gh, github_transport=transport_gh
        ),
    )
    await mgr.connect(
        MCPServerConfig(server_id="dk-1", slug="docker", name="DK", transport=MCPTransportType.INTERNAL_ADAPTER, adapter_name="docker"),
        in_memory_server_factory=lambda: build_docker_mcp_server(
            cfg=cfg, proxy_url="http://docker-proxy.local", proxy_transport=transport_dk
        ),
    )
    await mgr.connect(
        MCPServerConfig(server_id="br-1", slug="browser", name="BR", transport=MCPTransportType.INTERNAL_ADAPTER, adapter_name="browser"),
        in_memory_server_factory=lambda: build_browser_mcp_server(
            cfg=cfg, allowed_domains=["docs.example.com"], http_transport=transport_br
        ),
    )
    try:
        # GitHub adapter tests
        intel = await mgr.call_tool(
            server_id="gh-1",
            tool_name="get_repository_intelligence",
            arguments={"repository_id": "11111111-1111-1111-1111-111111111111"},
        )
        assert (intel.structured_content or {}).get("intelligence", {}).get("total_files") == 42

        prs = await mgr.call_tool(
            server_id="gh-1",
            tool_name="list_pull_requests",
            arguments={"owner": "nex", "repo": "core"},
        )
        assert (prs.structured_content or {}).get("pull_requests", [{}])[0]["number"] == 7

        # Docker adapter tests
        logs = await mgr.call_tool(
            server_id="dk-1",
            tool_name="get_container_logs",
            arguments={"container_id": "abcdef123456"},
        )
        log_text = (logs.structured_content or {}).get("logs", "")
        assert "sk-verysecret123456789" not in log_text
        assert "[REDACTED]" in log_text

        bad_cid = await mgr.call_tool(
            server_id="dk-1",
            tool_name="inspect_container",
            arguments={"container_id": "../secrets"},
        )
        assert bad_cid.is_error is True

        # Browser adapter tests
        page = await mgr.call_tool(
            server_id="br-1",
            tool_name="fetch_page_summary",
            arguments={"url": "https://docs.example.com/guide"},
        )
        page_sc = page.structured_content or {}
        assert page_sc["title"] == "NEX Docs"
        assert "evil()" not in page_sc["text"]

        for blocked_url in [
            "https://evil.com/phish",
            "https://169.254.169.254/latest/meta-data",
            "https://docs.example.com/redirect",
        ]:
            blocked = await mgr.call_tool(
                server_id="br-1",
                tool_name="fetch_page_summary",
                arguments={"url": blocked_url},
            )
            assert blocked.is_error is True
    finally:
        await mgr.shutdown()


@pytest.mark.asyncio
async def test_internal_mcp_router_endpoints_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_uuid = "22222222-2222-2222-2222-222222222222"
    workspace = tmp_path / repo_uuid
    workspace.mkdir()
    (workspace / "app.py").write_text("print('nex')\n", encoding="utf-8")
    monkeypatch.setattr(settings, "nex_workspace_root", str(tmp_path))

    headers = {"X-Internal-Service-Key": settings.internal_service_secret}
    srv_id = "22222222-2222-2222-2222-222222222222"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Unauthenticated request rejected
        unauth = await client.get("/api/v1/internal/mcp/status/")
        assert unauth.status_code in (401, 403)

        # Arbitrary outside working_dir fails closed on /test/
        bad_test_resp = await client.post(
            "/api/v1/internal/mcp/servers/test/",
            json={
                "server_id": "srv-bad-fs",
                "slug": "bad-fs",
                "name": "Bad FS",
                "transport": "internal_adapter",
                "adapter_name": "filesystem",
                "working_dir": "/tmp",
            },
            headers=headers,
        )
        assert bad_test_resp.status_code in (400, 403, 422, 502) or bad_test_resp.json().get("ok") is False

        # Smoke-test built-in filesystem adapter using authorized repository_id workspace
        test_resp = await client.post(
            "/api/v1/internal/mcp/servers/test/",
            json={
                "server_id": "srv-smoke-fs",
                "slug": "smoke-fs",
                "name": "Smoke FS",
                "transport": "internal_adapter",
                "adapter_name": "filesystem",
                "repository_id": repo_uuid,
            },
            headers=headers,
        )
        assert test_resp.status_code == 200
        body = test_resp.json()
        assert body["ok"] is True
        assert set(body["tools"]) == {"list_directory", "read_file", "search_files"}

        # Connect -> status -> health -> refresh -> disconnect
        try:
            conn_resp = await client.post(
                "/api/v1/internal/mcp/servers/connect/",
                json={
                    "server_id": srv_id,
                    "slug": "router-fs",
                    "name": "Router FS",
                    "transport": "internal_adapter",
                    "adapter_name": "filesystem",
                    "repository_id": repo_uuid,
                },
                headers=headers,
            )
            assert conn_resp.status_code == 200
            assert len(conn_resp.json()["tools"]) == 3

            stat_resp = await client.get("/api/v1/internal/mcp/status/", headers=headers)
            assert stat_resp.status_code == 200
            assert stat_resp.json()["registered_tools_count"] >= 3

            health_resp = await client.get(f"/api/v1/internal/mcp/servers/{srv_id}/health/", headers=headers)
            assert health_resp.status_code == 200
            assert health_resp.json()["healthy"] is True

            ref_resp = await client.post(f"/api/v1/internal/mcp/servers/{srv_id}/refresh/", headers=headers)
            assert ref_resp.status_code == 200
            assert ref_resp.json()["registry_summary"]["total_tools"] == 3

            disc_resp = await client.post(f"/api/v1/internal/mcp/servers/{srv_id}/disconnect/", headers=headers)
            assert disc_resp.status_code == 200
            assert disc_resp.json()["status"] == "disconnected"
        finally:
            mcp_tool_registry.remove_server(srv_id)
            await mcp_connection_manager.unregister_server(srv_id)


@pytest.mark.asyncio
async def test_browser_allowlist_isolated_from_mcp_allowed_hosts_and_filesystem_blocks_system_roots(
    tmp_path: Path,
) -> None:
    """Browser allowlist works independently of mcp_allowed_hosts; filesystem blocks system/secret roots."""
    from app.core.logging import scrub_sensitive_data
    from app.mcp.exceptions import MCPTransportSecurityError
    from app.mcp.servers.browser_adapter import validate_browser_url

    cfg = Settings(
        _env_file=None,
        mcp_allowed_hosts=["mcp.example.com"],
        mcp_browser_allowed_domains=["docs.python.org", "*.example.org"],
        mcp_require_https=True,
        mcp_allow_localhost=False,
    )
    assert (
        validate_browser_url(
            "https://docs.python.org/3/",
            allowed_domains=cfg.mcp_browser_allowed_domains,
            cfg=cfg,
            resolve_dns=False,
        )
        == "https://docs.python.org/3/"
    )
    with pytest.raises(MCPTransportSecurityError):
        validate_browser_url(
            "https://mcp.example.com/secret",
            allowed_domains=cfg.mcp_browser_allowed_domains,
            cfg=cfg,
            resolve_dns=False,
        )

    # Browser fails closed when allowed_domains is empty
    empty_browser = build_browser_mcp_server(cfg=Settings(_env_file=None), allowed_domains=[])
    mgr = MCPConnectionManager(cfg=cfg)
    await mgr.connect(
        MCPServerConfig(
            server_id="br-empty",
            slug="br-empty",
            name="Browser Empty",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="browser",
        ),
        in_memory_server_factory=lambda: empty_browser,
    )
    try:
        res = await mgr.call_tool(
            server_id="br-empty",
            tool_name="fetch_page_summary",
            arguments={"url": "https://docs.python.org/3/"},
        )
        assert res.is_error is True
    finally:
        await mgr.shutdown()

    for forbidden_root in ("/", "/etc", "/run/secrets"):
        if Path(forbidden_root).exists():
            with pytest.raises(PermissionError):
                build_filesystem_mcp_server(workspace_root=forbidden_root)

    # Log scrubber redacts Fernet ciphertexts, tokens, and Postgres DSNs
    scrubbed = scrub_sensitive_data(
        "key=gAAAAABn1234567890abcdef1234567890 dsn=postgresql://nex:superpass@postgres:5432/nex Bearer ghp_abcdef1234567890"
    )
    assert "superpass" not in scrubbed
    assert "ghp_abcdef1234567890" not in scrubbed
    assert "gAAAAABn1234567890abcdef1234567890" not in scrubbed


@pytest.mark.asyncio
async def test_github_adapter_repository_isolation_and_token_refresh() -> None:
    """Verify GitHub adapter repository/run/user isolation and Installation Token expiry/401 refresh."""
    repo_a_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    repo_b_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    run_id = "run-abc-123"
    user_id = "user-alice-1"

    observed_intel_params: list[dict[str, str]] = []
    observed_auth_headers: list[str] = []
    refresh_calls: list[bool] = []

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/v1/internal/repositories/{repo_a_id}/intelligence/":
            observed_intel_params.append(dict(request.url.params))
            return httpx.Response(200, json={"repository_id": repo_a_id, "total_files": 12})
        if request.url.path.startswith("/repos/alice/alpha/pulls"):
            auth = request.headers.get("Authorization", "")
            observed_auth_headers.append(auth)
            if auth == "Bearer ghs_expired_tok":
                return httpx.Response(401, json={"message": "Bad credentials"})
            if request.url.path == "/repos/alice/alpha/pulls/42":
                return httpx.Response(
                    200,
                    json={
                        "number": 42,
                        "title": "Fix isolation",
                        "state": "open",
                        "body": "ok",
                        "user": {"login": "alice"},
                        "head": {"ref": "feat/iso"},
                        "base": {"ref": "main"},
                        "merged": False,
                    },
                )
            return httpx.Response(
                200,
                json=[{"number": 42, "title": "Fix isolation", "state": "open", "user": {"login": "alice"}}],
            )
        return httpx.Response(403, json={"error": "Forbidden"})

    async def _refresher(force: bool) -> tuple[str | None, datetime | None]:
        refresh_calls.append(force)
        return "ghs_fresh_tok_999", datetime.now(UTC) + timedelta(minutes=50)

    cfg = Settings(
        backend_url="http://backend.test",
        internal_service_secret="sec-1",
        mcp_require_https=True,
        mcp_allow_localhost=False,
    )
    transport = httpx.MockTransport(_gh_handler)
    mgr = MCPConnectionManager(cfg=cfg)

    # 1. Scoped bound server
    await mgr.connect(
        MCPServerConfig(
            server_id="gh-scoped",
            slug="github",
            name="GH Scoped",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="github",
            repository_id=repo_a_id,
            repository_full_name="alice/alpha",
        ),
        in_memory_server_factory=lambda: build_github_mcp_server(
            cfg=cfg,
            github_token="ghs_initial_valid_111",
            token_expires_at=datetime.now(UTC) + timedelta(minutes=30),
            token_refresher=_refresher,
            bound_repository_id=repo_a_id,
            bound_repository_full_name="alice/alpha",
            bound_run_id=run_id,
            bound_user_id=user_id,
            require_bound_scope=True,
            backend_transport=transport,
            github_transport=transport,
        ),
    )

    # 2. Unscoped fail-closed server (require_bound_scope=True, missing scope)
    await mgr.connect(
        MCPServerConfig(
            server_id="gh-unscoped",
            slug="github-unscoped",
            name="GH Unscoped",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="github",
        ),
        in_memory_server_factory=lambda: build_github_mcp_server(
            cfg=cfg,
            github_token="ghs_initial_valid_111",
            require_bound_scope=True,
            backend_transport=transport,
            github_transport=transport,
        ),
    )

    # 3. Near-expiry / 401 retry server
    await mgr.connect(
        MCPServerConfig(
            server_id="gh-retry",
            slug="github-retry",
            name="GH Retry",
            transport=MCPTransportType.INTERNAL_ADAPTER,
            adapter_name="github",
        ),
        in_memory_server_factory=lambda: build_github_mcp_server(
            cfg=cfg,
            github_token="ghs_expired_tok",
            token_expires_at=datetime.now(UTC) + timedelta(minutes=10),
            token_refresher=_refresher,
            bound_repository_id=repo_a_id,
            bound_repository_full_name="alice/alpha",
            bound_run_id=run_id,
            bound_user_id=user_id,
            require_bound_scope=True,
            backend_transport=transport,
            github_transport=transport,
        ),
    )

    try:
        # Authorized get_repository_intelligence sends source=mcp, run_id, user_id
        ok_intel = await mgr.call_tool(
            server_id="gh-scoped",
            tool_name="get_repository_intelligence",
            arguments={"repository_id": repo_a_id},
        )
        assert ok_intel.is_error is False
        assert observed_intel_params[-1] == {"source": "mcp", "run_id": run_id, "user_id": user_id}

        # Cross-repo UUID blocked before HTTP call
        calls_before = len(observed_intel_params)
        cross_intel = await mgr.call_tool(
            server_id="gh-scoped",
            tool_name="get_repository_intelligence",
            arguments={"repository_id": repo_b_id},
        )
        assert cross_intel.is_error is True
        assert len(observed_intel_params) == calls_before

        # Authorized PR list + detail reuse valid token without unnecessary refresh
        ok_prs = await mgr.call_tool(
            server_id="gh-scoped",
            tool_name="list_pull_requests",
            arguments={"owner": "alice", "repo": "alpha"},
        )
        assert ok_prs.is_error is False
        ok_pr_detail = await mgr.call_tool(
            server_id="gh-scoped",
            tool_name="get_pull_request_detail",
            arguments={"owner": "alice", "repo": "alpha", "pull_number": 42},
        )
        assert ok_pr_detail.is_error is False
        assert refresh_calls == []
        assert observed_auth_headers == ["Bearer ghs_initial_valid_111", "Bearer ghs_initial_valid_111"]

        # Arbitrary owner/repo blocked before HTTP call
        bad_pr = await mgr.call_tool(
            server_id="gh-scoped",
            tool_name="list_pull_requests",
            arguments={"owner": "bob", "repo": "secret-repo"},
        )
        assert bad_pr.is_error is True
        bad_detail = await mgr.call_tool(
            server_id="gh-scoped",
            tool_name="get_pull_request_detail",
            arguments={"owner": "alice", "repo": "other", "pull_number": 1},
        )
        assert bad_detail.is_error is True
        assert len(observed_auth_headers) == 2

        # Missing run/repo scope fails closed
        unscoped_intel = await mgr.call_tool(
            server_id="gh-unscoped",
            tool_name="get_repository_intelligence",
            arguments={"repository_id": repo_a_id},
        )
        assert unscoped_intel.is_error is True
        unscoped_pr = await mgr.call_tool(
            server_id="gh-unscoped",
            tool_name="list_pull_requests",
            arguments={"owner": "alice", "repo": "alpha"},
        )
        assert unscoped_pr.is_error is True

        # 401 from GitHub triggers force_refresh=True and succeeds with new token (never leaking token)
        retried_pr = await mgr.call_tool(
            server_id="gh-retry",
            tool_name="list_pull_requests",
            arguments={"owner": "alice", "repo": "alpha"},
        )
        assert retried_pr.is_error is False
        assert refresh_calls == [True]
        assert "Bearer ghs_fresh_tok_999" in observed_auth_headers
        assert "ghs_fresh_tok_999" not in str(retried_pr.structured_content)
        assert "ghs_expired_tok" not in str(retried_pr.structured_content)

        # Direct GitHubInstallationTokenManager single-flight proactive expiry refresh + live update
        concurrent_refreshes = 0

        async def _slow_refresher(force: bool) -> tuple[str | None, datetime | None]:
            nonlocal concurrent_refreshes
            concurrent_refreshes += 1
            await asyncio.sleep(0.02)
            return "ghs_singleflight_888", datetime.now(UTC) + timedelta(minutes=55)

        tm = GitHubInstallationTokenManager(
            initial_token="ghs_near_exp_000",
            expires_at=datetime.now(UTC) + timedelta(seconds=5),
            refresher=_slow_refresher,
        )
        toks = await asyncio.gather(tm.get_token(), tm.get_token(), tm.get_token())
        assert toks == ["ghs_singleflight_888", "ghs_singleflight_888", "ghs_singleflight_888"]
        assert concurrent_refreshes == 1

        tm.update("ghs_pushed_live_555", datetime.now(UTC) + timedelta(minutes=50))
        assert await tm.get_token() == "ghs_pushed_live_555"
    finally:
        await mgr.shutdown()


@pytest.mark.asyncio
async def test_workspace_resolver_and_policy_scoped_filesystem_isolation(
    tmp_path: Path,
) -> None:
    """Verify repository-scoped workspace resolver, cross-user/repo blocks, traversal/symlink/secret checks, and RO enforcement."""
    repo_a_uuid = "11111111-1111-4111-8111-111111111111"
    repo_b_uuid = "22222222-2222-4222-8222-222222222222"
    missing_uuid = "33333333-3333-4333-8333-333333333333"
    symlinked_uuid = "44444444-4444-4444-8444-444444444444"

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    repo_a = ws_root / repo_a_uuid
    repo_a.mkdir()
    (repo_a / "src").mkdir()
    (repo_a / "src" / "main.py").write_text("def greet():\n    return 'hello repo A'\n", encoding="utf-8")
    (repo_a / ".env").write_text("SECRET_ENV=topsecret\n", encoding="utf-8")
    (repo_a / "tls.pem").write_text("-----BEGIN PRIVATE KEY-----\nabc\n", encoding="utf-8")
    (repo_a / "tls.key").write_text("key-secret\n", encoding="utf-8")
    (repo_a / ".git").mkdir()
    (repo_a / ".git" / "config").write_text("[core]\n\tfilemode = true\n", encoding="utf-8")
    (repo_a / "secrets").mkdir()
    (repo_a / "secrets" / "api.txt").write_text("internal_secret\n", encoding="utf-8")

    repo_b = ws_root / repo_b_uuid
    repo_b.mkdir()
    (repo_b / "secret_b.txt").write_text("REPO_B_CONFIDENTIAL\n", encoding="utf-8")

    outside = tmp_path / "host_outside.txt"
    outside.write_text("HOST_SECRET_FILE", encoding="utf-8")
    (repo_a / "escape_link.txt").symlink_to(outside)

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (ws_root / symlinked_uuid).symlink_to(outside_dir)

    cfg = Settings(
        _env_file=None,
        nex_workspace_root=str(ws_root),
        backend_url="http://backend.test",
        internal_service_secret="sec-1",
        mcp_max_tool_calls_per_run=30,
        mcp_max_consecutive_failures=20,
    )

    # 1. Valid UUID & workspace resolution
    assert validate_repository_uuid(repo_a_uuid) == repo_a_uuid
    assert resolve_authorized_repository_workspace(repo_a_uuid, cfg=cfg) == repo_a.resolve()

    # 2. Invalid UUIDs fail closed
    for bad_id in ("", "not-a-uuid", "../etc", f"{repo_a_uuid}/sub", "11111111_1111_1111_1111_111111111111"):
        with pytest.raises(MCPWorkspaceError):
            resolve_authorized_repository_workspace(bad_id, cfg=cfg)

    # 3. Missing checkout & symlinked repository root directory fail closed
    with pytest.raises(MCPWorkspaceError, match="is not available"):
        resolve_authorized_repository_workspace(missing_uuid, cfg=cfg)
    with pytest.raises(MCPWorkspaceError, match="symlink"):
        resolve_authorized_repository_workspace(symlinked_uuid, cfg=cfg)

    # 4. Arbitrary working_dir rejected by resolve_builtin_adapter_factory
    bad_fs_cfg = MCPServerConfig(
        server_id="fs-bad",
        slug="filesystem",
        name="Filesystem",
        transport=MCPTransportType.INTERNAL_ADAPTER,
        adapter_name="filesystem",
        working_dir=str(outside_dir),
    )
    with pytest.raises(MCPTransportSecurityError):
        resolve_builtin_adapter_factory(bad_fs_cfg, cfg=cfg)

    # 5. End-to-end MCPPolicyEngine + managed built-in filesystem scoping
    manager = MCPConnectionManager(cfg=cfg)
    registry = MCPToolRegistry(cfg=cfg)
    recorded_audits: list[dict[str, Any]] = []

    fs_srv_id = "55555555-5555-5555-5555-555555555555"
    base_fs_cfg = MCPServerConfig(
        server_id=fs_srv_id,
        slug="filesystem",
        name="Filesystem",
        transport=MCPTransportType.INTERNAL_ADAPTER,
        adapter_name="filesystem",
        is_builtin=True,
    )
    await manager.connect(
        base_fs_cfg,
        in_memory_server_factory=resolve_builtin_adapter_factory(base_fs_cfg, cfg=cfg),
        is_managed_builtin=True,
    )
    registry.register_discovery(await manager.discover(fs_srv_id))

    # Only read-only tools exposed
    tool_names = {t.name for t in registry.list_tools(server_id=fs_srv_id)}
    assert tool_names == {"list_directory", "read_file", "search_files"}

    async def _authorizer(payload: dict[str, Any]) -> dict[str, Any]:
        uid = payload["user_id"]
        rid = payload["repository_id"]
        if uid == "user-alice" and rid == repo_a_uuid:
            return {
                "allowed": True,
                "risk_level": "read",
                "authorized_context": {
                    "user_id": "user-alice",
                    "repository_id": repo_a_uuid,
                    "repository_full_name": "alice/alpha",
                    "run_id": payload.get("agent_run_id") or "run-a",
                },
            }
        if uid == "user-alice" and rid == missing_uuid:
            return {
                "allowed": True,
                "risk_level": "read",
                "authorized_context": {
                    "user_id": "user-alice",
                    "repository_id": missing_uuid,
                    "run_id": payload.get("agent_run_id") or "run-missing",
                },
            }
        return {"allowed": False, "reason": "Repository ownership mismatch"}

    async def _recorder(payload: dict[str, Any]) -> None:
        recorded_audits.append(payload)

    class _NoopPublisher:
        async def emit(self, **kwargs: Any) -> bool:
            return True

    engine = MCPPolicyEngine(
        cfg=cfg,
        registry=registry,
        manager=manager,
        event_publisher=_NoopPublisher(),  # type: ignore[arg-type]
        authorizer=_authorizer,
        execution_recorder=_recorder,
    )

    try:
        alice_ctx = MCPPolicyContext(
            user_id="user-alice",
            repository_id=repo_a_uuid,
            run_id="run-a",
        )

        # Unscoped baseline registry server fails closed when execute_tool called directly
        list_res = await engine.execute_tool(
            MCPToolCallRequest(
                namespaced_name="mcp.filesystem.list_directory",
                arguments={"relative_path": "."},
                policy_context=alice_ctx,
            )
        )
        assert list_res.is_error is False
        names = {e["name"] for e in (list_res.structured_content or {})["entries"]}
        assert "src" in names
        assert ".env" not in names
        assert "tls.pem" not in names

        read_res = await engine.execute_tool(
            MCPToolCallRequest(
                namespaced_name="mcp.filesystem.read_file",
                arguments={"relative_path": "src/main.py"},
                policy_context=alice_ctx,
            )
        )
        assert read_res.is_error is False
        assert "hello repo A" in (read_res.structured_content or {})["content"]

        search_res = await engine.execute_tool(
            MCPToolCallRequest(
                namespaced_name="mcp.filesystem.search_files",
                arguments={"query": "greet"},
                policy_context=alice_ctx,
            )
        )
        assert search_res.is_error is False
        search_matches = (search_res.structured_content or {})["matches"]
        assert len(search_matches) == 1
        assert search_matches[0]["path"] == "src/main.py"

        # Traversal, symlink escape, and sensitive files rejected cleanly
        for idx, bad_path in enumerate((
            f"../{repo_b_uuid}/secret_b.txt",
            "../../host_outside.txt",
            "escape_link.txt",
            ".env",
            "tls.pem",
            "tls.key",
            ".git/config",
            "secrets/api.txt",
        )):
            bad_read = await engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name="mcp.filesystem.read_file",
                    arguments={"relative_path": bad_path},
                    policy_context=MCPPolicyContext(
                        user_id="user-alice",
                        repository_id=repo_a_uuid,
                        run_id=f"run-a-bad-{idx}",
                    ),
                )
            )
            assert bad_read.is_error is True

        # Cross-repo & cross-user rejected by policy
        with pytest.raises(MCPPolicyDeniedError):
            await engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name="mcp.filesystem.read_file",
                    arguments={"relative_path": "secret_b.txt"},
                    policy_context=MCPPolicyContext(
                        user_id="user-alice",
                        repository_id=repo_b_uuid,
                        run_id="run-b",
                    ),
                )
            )

        with pytest.raises(MCPPolicyDeniedError):
            await engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name="mcp.filesystem.read_file",
                    arguments={"relative_path": "src/main.py"},
                    policy_context=MCPPolicyContext(
                        user_id="user-bob",
                        repository_id=repo_a_uuid,
                        run_id="run-bob",
                    ),
                )
            )

        # Missing workspace raises MCPWorkspaceError and emits failed audit record
        with pytest.raises(MCPWorkspaceError):
            await engine.execute_tool(
                MCPToolCallRequest(
                    namespaced_name="mcp.filesystem.list_directory",
                    arguments={"relative_path": "."},
                    policy_context=MCPPolicyContext(
                        user_id="user-alice",
                        repository_id=missing_uuid,
                        run_id="run-missing",
                    ),
                )
            )
        assert recorded_audits[-1]["status"] == "failed"
    finally:
        await manager.shutdown()

