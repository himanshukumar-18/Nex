"""Tests for `nex mcp` CLI commands (Step 16)."""

from __future__ import annotations

import json
from typing import Any

from nex.main import app
from typer.testing import CliRunner

runner = CliRunner()


class _FakeMCPClient:
    def __init__(self) -> None:
        self.servers: list[dict[str, Any]] = [
            {
                "id": "11111111-1111-1111-1111-111111111111",
                "name": "GitHub Tools",
                "slug": "github",
                "transport": "internal_adapter",
                "adapter_name": "github",
                "status": "connected",
                "default_risk_level": "read",
                "tool_count": 2,
                "credential_summary": {"auth_type": "github_app", "secret_fingerprint": "github_app"},
            }
        ]
        self.tools: list[dict[str, Any]] = [
            {
                "id": "22222222-2222-2222-2222-222222222222",
                "server_id": "11111111-1111-1111-1111-111111111111",
                "server_slug": "github",
                "name": "list_pull_requests",
                "namespaced_name": "mcp.github.list_pull_requests",
                "risk_level": "read",
                "requires_approval": False,
                "is_enabled": True,
                "is_available": True,
            }
        ]
        self.deleted: list[str] = []

    def get_mcp_servers(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.servers)

    def get_mcp_server(self, server_id: str) -> dict[str, Any]:
        for s in self.servers:
            if s["id"] == server_id:
                return s
        return self.servers[0]

    def create_mcp_server(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "33333333-3333-3333-3333-333333333333",
            "slug": payload["slug"],
            "name": payload["name"],
            "transport": payload["transport"],
            "status": "disconnected",
        }

    def delete_mcp_server(self, server_id: str) -> dict[str, Any]:
        self.deleted.append(server_id)
        return {}

    def connect_mcp_server(self, server_id: str) -> dict[str, Any]:
        return {"server": self.servers[0], "sync": {"total_tools": 2, "fingerprint_changed": []}}

    def disconnect_mcp_server(self, server_id: str) -> dict[str, Any]:
        return {"id": server_id, "status": "disconnected"}

    def refresh_mcp_server(self, server_id: str) -> dict[str, Any]:
        return {"server": self.servers[0], "sync": {"total_tools": 2, "fingerprint_changed": ["mcp.github.create_pr"]}}

    def test_mcp_server(self, server_id: str) -> dict[str, Any]:
        return {"ok": True, "tool_count": 2, "tools": ["list_pull_requests"]}

    def get_mcp_tools(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.tools)


def _patch_ctx(monkeypatch: Any, fake_client: _FakeMCPClient) -> None:
    monkeypatch.setattr("nex.core.context.NexDjangoClient", lambda *_a, **_kw: fake_client)
    monkeypatch.setattr("nex.client.django.NexDjangoClient", lambda *_a, **_kw: fake_client)


def test_cli_mcp_commands_json_and_rich(monkeypatch: Any) -> None:
    fake = _FakeMCPClient()
    _patch_ctx(monkeypatch, fake)

    r_list = runner.invoke(app, ["--json", "mcp", "list"])
    assert r_list.exit_code == 0, r_list.output
    data = json.loads(r_list.output)
    assert data["data"]["total"] == 1
    assert data["data"]["servers"][0]["slug"] == "github"

    r_add = runner.invoke(
        app,
        [
            "--json",
            "mcp",
            "add",
            "--name",
            "Docs",
            "--slug",
            "docs",
            "--transport",
            "streamable_http",
            "--url",
            "https://docs.example.com/mcp",
        ],
    )
    assert r_add.exit_code == 0, r_add.output
    assert json.loads(r_add.output)["data"]["slug"] == "docs"

    for subcmd in ("inspect", "connect", "refresh", "disconnect", "test"):
        r = runner.invoke(app, ["mcp", subcmd, "github"])
        assert r.exit_code == 0, f"{subcmd} failed: {r.output}"

    r_tools = runner.invoke(app, ["--json", "mcp", "tools", "--server", "github"])
    assert r_tools.exit_code == 0
    assert json.loads(r_tools.output)["data"]["total"] == 1

    r_rm = runner.invoke(app, ["--yes", "mcp", "remove", "github"])
    assert r_rm.exit_code == 0
    assert fake.deleted == ["11111111-1111-1111-1111-111111111111"]
