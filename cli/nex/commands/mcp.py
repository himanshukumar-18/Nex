"""NEX MCP Command Group (Step 16).

Manages external & internal Model Context Protocol (MCP) servers, tool discovery,
connectivity verification, and human approval decisions via Django public APIs.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

import typer
from rich.table import Table

from nex.client.exceptions import (
    NexClientAuthError,
    NexClientError,
    NexClientNetworkError,
    NexClientResponseError,
    NexClientTimeoutError,
)
from nex.core.context import CLIContext
from nex.core.exceptions import (
    NexAuthError,
    NexBackendUnavailableError,
    NexInvalidInputError,
)
from nex.output.json import print_json_success
from nex.output.terminal import console

app = typer.Typer(help="Manage Model Context Protocol (MCP) servers and tools.")


def _handle_client_error(err: NexClientError, cli_ctx: CLIContext) -> None:
    if isinstance(err, (NexClientNetworkError, NexClientTimeoutError)):
        raise NexBackendUnavailableError(
            f"Cannot connect to NEX backend at {cli_ctx.config.api.base_url}: {err}",
            suggestion="Ensure the NEX backend container is running (docker compose up -d backend).",
        ) from err
    if isinstance(err, NexClientAuthError):
        raise NexAuthError(
            f"Authentication/authorization error: {err}",
            suggestion="Sign in with `nex login` and verify your role permissions.",
        ) from err
    if isinstance(err, NexClientResponseError):
        raise NexBackendUnavailableError(f"NEX API error: {err}") from err
    raise NexBackendUnavailableError(f"MCP client communication error: {err}") from err


def _resolve_server_id(cli_ctx: CLIContext, identifier: str) -> dict[str, Any]:
    """Resolve an MCP server by UUID or slug using Django API."""
    clean = identifier.strip()
    if not clean:
        raise NexInvalidInputError("Server identifier (ID or slug) is required.")
    try:
        uuid.UUID(clean)
        return cli_ctx.client.get_mcp_server(clean)
    except ValueError:
        servers = cli_ctx.client.get_mcp_servers()
        for srv in servers:
            if str(srv.get("slug", "")).lower() == clean.lower():
                return srv
        raise NexInvalidInputError(
            f"MCP server '{clean}' not found by slug or UUID."
        ) from None


@app.command("list")
def list_servers(
    ctx: typer.Context,
    repo: Annotated[str | None, typer.Option("--repo", help="Filter by repository UUID.")] = None,
    transport: Annotated[
        str | None, typer.Option("--transport", help="Filter by transport (streamable_http, stdio, internal_adapter).")
    ] = None,
) -> None:
    """List registered MCP servers and their live status."""
    cli_ctx: CLIContext = ctx.obj
    try:
        servers = cli_ctx.client.get_mcp_servers(repository_id=repo, transport=transport)
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp list", {"servers": servers, "total": len(servers)}, cli_ctx.correlation_id)
        return

    if not servers:
        console.print("[dim]No MCP servers configured. Register one with `nex mcp add`.[/dim]")
        return

    table = Table(title=f"MCP Servers ({len(servers)})", show_lines=False)
    table.add_column("Slug", style="bold cyan")
    table.add_column("Name")
    table.add_column("Transport")
    table.add_column("Status")
    table.add_column("Tools", justify="right")
    table.add_column("Risk")
    table.add_column("Auth")

    for srv in servers:
        cred = srv.get("credential_summary") or {}
        table.add_row(
            str(srv.get("slug", "")),
            str(srv.get("name", "")),
            str(srv.get("transport", "")),
            str(srv.get("status", "disconnected")),
            str(srv.get("tool_count", 0)),
            str(srv.get("default_risk_level", "read")),
            str(cred.get("auth_type", "none")),
        )
    console.print(table)


@app.command("add")
def add_server(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", "-n", help="Human display name.")],
    slug: Annotated[str, typer.Option("--slug", "-s", help="Lowercase server slug used to namespace tools.")],
    transport: Annotated[
        str,
        typer.Option("--transport", "-t", help="Transport: streamable_http | stdio | internal_adapter"),
    ] = "streamable_http",
    url: Annotated[str, typer.Option("--url", help="HTTPS Streamable HTTP endpoint URL.")] = "",
    command: Annotated[str, typer.Option("--command", help="Allowlisted STDIO executable (admin only).")] = "",
    arg: Annotated[list[str] | None, typer.Option("--arg", help="Repeatable static STDIO argument.")] = None,
    adapter: Annotated[str, typer.Option("--adapter", help="Built-in adapter (github, filesystem, database, docker, browser).")] = "",
    working_dir: Annotated[str, typer.Option("--workdir", help="Workspace root / STDIO directory.")] = "",
    risk: Annotated[str, typer.Option("--risk", help="Default risk level: read | write | sensitive")] = "read",
    repo: Annotated[str | None, typer.Option("--repo", help="Optional repository UUID scope.")] = None,
    domain: Annotated[list[str] | None, typer.Option("--domain", help="Repeatable browser allowed domain.")] = None,
    auth_type: Annotated[
        str,
        typer.Option("--auth-type", help="Auth ref: none | bearer_env | header_env | secret_file | github_app"),
    ] = "none",
    env_var: Annotated[str, typer.Option("--env-var", help="Host env var holding bearer/header token.")] = "",
    secret_path: Annotated[str, typer.Option("--secret-path", help="Mounted secret file path under MCP_SECRETS_DIR.")] = "",
    description: Annotated[str, typer.Option("--description", help="Server description.")] = "",
) -> None:
    """Register a new MCP server cleanly without plaintext secret storage."""
    cli_ctx: CLIContext = ctx.obj
    payload: dict[str, Any] = {
        "name": name,
        "slug": slug,
        "description": description,
        "transport": transport,
        "endpoint_url": url,
        "command": command,
        "args": list(arg or []),
        "working_dir": working_dir,
        "adapter_name": adapter,
        "default_risk_level": risk,
        "allowed_domains": list(domain or []),
        "credential": {
            "auth_type": auth_type,
            "env_var_name": env_var,
            "secret_path": secret_path,
        },
    }
    if repo:
        payload["repository_id"] = repo

    try:
        created = cli_ctx.client.create_mcp_server(payload)
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp add", created, cli_ctx.correlation_id)
        return

    console.print(f"[green]✓[/green] Registered MCP server [bold]{created.get('slug')}[/bold] (id={created.get('id')})")


@app.command("remove")
def remove_server(
    ctx: typer.Context,
    server: Annotated[str, typer.Argument(help="Server slug or UUID.")],
) -> None:
    """Remove a registered MCP server and disconnect its session."""
    cli_ctx: CLIContext = ctx.obj
    try:
        srv = _resolve_server_id(cli_ctx, server)
        sid = str(srv["id"])
        if not cli_ctx.yes and not cli_ctx.json_mode:
            if not typer.confirm(f"Remove MCP server '{srv.get('slug')}' ({sid})?"):
                raise typer.Abort()
        cli_ctx.client.delete_mcp_server(sid)
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp remove", {"removed": True, "server_id": srv["id"], "slug": srv.get("slug")}, cli_ctx.correlation_id)
        return
    console.print(f"[green]✓[/green] Removed MCP server '{srv.get('slug')}'.")


@app.command("inspect")
def inspect_server(
    ctx: typer.Context,
    server: Annotated[str, typer.Argument(help="Server slug or UUID.")],
) -> None:
    """Display configuration details and discovered tools for an MCP server."""
    cli_ctx: CLIContext = ctx.obj
    try:
        srv = _resolve_server_id(cli_ctx, server)
        tools = cli_ctx.client.get_mcp_tools(server_id=str(srv["id"]))
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp inspect", {"server": srv, "tools": tools}, cli_ctx.correlation_id)
        return

    cred = srv.get("credential_summary") or {}
    console.print(f"[bold cyan]{srv.get('name')}[/bold cyan] ({srv.get('slug')})")
    console.print(f"ID: {srv.get('id')} | Transport: {srv.get('transport')} | Status: {srv.get('status')}")
    console.print(f"Risk: {srv.get('default_risk_level')} | Auth: {cred.get('auth_type', 'none')} | Fingerprint: {cred.get('secret_fingerprint') or 'n/a'}")
    if srv.get("endpoint_url"):
        console.print(f"Endpoint: {srv.get('endpoint_url')}")
    if srv.get("adapter_name"):
        console.print(f"Adapter: {srv.get('adapter_name')}")
    if srv.get("last_error"):
        console.print(f"[red]Last Error:[/red] {srv.get('last_error')}")

    if tools:
        table = Table(title=f"Discovered Tools ({len(tools)})")
        table.add_column("Namespaced Name", style="cyan")
        table.add_column("Risk")
        table.add_column("Approval")
        table.add_column("Enabled")
        for t in tools:
            table.add_row(
                str(t.get("namespaced_name")),
                str(t.get("risk_level")),
                "Yes" if t.get("requires_approval") else "No",
                "Yes" if t.get("is_enabled") else "No",
            )
        console.print(table)


@app.command("connect")
def connect_server(
    ctx: typer.Context,
    server: Annotated[str, typer.Argument(help="Server slug or UUID.")],
) -> None:
    """Connect to an MCP server and synchronize its discovered tools."""
    cli_ctx: CLIContext = ctx.obj
    try:
        srv = _resolve_server_id(cli_ctx, server)
        res = cli_ctx.client.connect_mcp_server(str(srv["id"]))
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp connect", res, cli_ctx.correlation_id)
        return
    sync = res.get("sync") or {}
    console.print(
        f"[green]✓[/green] Connected [bold]{srv.get('slug')}[/bold] "
        f"({sync.get('total_tools', 0)} tools synchronized)"
    )


@app.command("disconnect")
def disconnect_server(
    ctx: typer.Context,
    server: Annotated[str, typer.Argument(help="Server slug or UUID.")],
) -> None:
    """Disconnect an active MCP server session."""
    cli_ctx: CLIContext = ctx.obj
    try:
        srv = _resolve_server_id(cli_ctx, server)
        res = cli_ctx.client.disconnect_mcp_server(str(srv["id"]))
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp disconnect", res, cli_ctx.correlation_id)
        return
    console.print(f"[green]✓[/green] Disconnected [bold]{srv.get('slug')}[/bold].")


@app.command("refresh")
def refresh_server(
    ctx: typer.Context,
    server: Annotated[str, typer.Argument(help="Server slug or UUID.")],
) -> None:
    """Refresh discovered tools and detect schema fingerprint mutations."""
    cli_ctx: CLIContext = ctx.obj
    try:
        srv = _resolve_server_id(cli_ctx, server)
        res = cli_ctx.client.refresh_mcp_server(str(srv["id"]))
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp refresh", res, cli_ctx.correlation_id)
        return
    sync = res.get("sync") or {}
    changed = sync.get("fingerprint_changed") or []
    console.print(f"[green]✓[/green] Refreshed [bold]{srv.get('slug')}[/bold] ({sync.get('total_tools', 0)} tools).")
    if changed:
        console.print(f"[yellow]![/yellow] Schema changes detected (re-approval required): {', '.join(changed)}")


@app.command("test")
def test_server(
    ctx: typer.Context,
    server: Annotated[str, typer.Argument(help="Server slug or UUID.")],
) -> None:
    """Smoke-test connectivity and MCP handshake cleanly without mutating state."""
    cli_ctx: CLIContext = ctx.obj
    try:
        srv = _resolve_server_id(cli_ctx, server)
        res = cli_ctx.client.test_mcp_server(str(srv["id"]))
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp test", res, cli_ctx.correlation_id)
        return
    if res.get("ok"):
        console.print(f"[green]✓[/green] Smoke test passed for [bold]{srv.get('slug')}[/bold] ({res.get('tool_count', 0)} tools).")
    else:
        console.print(f"[red]✗[/red] Smoke test failed: {res.get('error', 'unknown error')}")


@app.command("tools")
def list_tools(
    ctx: typer.Context,
    server: Annotated[str | None, typer.Option("--server", help="Filter by server slug or UUID.")] = None,
    risk: Annotated[str | None, typer.Option("--risk", help="Filter by risk level (read, write, sensitive).")] = None,
    search: Annotated[str | None, typer.Option("--search", help="Search names/descriptions.")] = None,
) -> None:
    """List discovered MCP tools across authorized servers."""
    cli_ctx: CLIContext = ctx.obj
    try:
        sid = None
        if server:
            sid = str(_resolve_server_id(cli_ctx, server)["id"])
        tools = cli_ctx.client.get_mcp_tools(server_id=sid, risk_level=risk, search=search)
    except NexClientError as err:
        _handle_client_error(err, cli_ctx)
        return

    if cli_ctx.json_mode:
        print_json_success("mcp tools", {"tools": tools, "total": len(tools)}, cli_ctx.correlation_id)
        return

    if not tools:
        console.print("[dim]No MCP tools found.[/dim]")
        return

    table = Table(title=f"MCP Tools ({len(tools)})")
    table.add_column("Tool", style="bold cyan")
    table.add_column("Server")
    table.add_column("Risk")
    table.add_column("Approval")
    table.add_column("Available")

    for t in tools:
        table.add_row(
            str(t.get("namespaced_name", "")),
            str(t.get("server_slug", "")),
            str(t.get("risk_level", "read")),
            "Required" if t.get("requires_approval") else "Auto",
            "Yes" if (t.get("is_available") and t.get("is_enabled")) else "No",
        )
    console.print(table)
