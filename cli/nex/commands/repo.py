"""
NEX CLI — Repository Intelligence Commands (Step 14).

Provides developer commands for repository intelligence:
- nex repo index [PATH] [--reindex]
- nex repo status [PATH]
- nex repo search <QUERY> [PATH] [--type all|symbol|chunk] [--mode hybrid|semantic|lexical]
- nex repo symbols [PATH] [--name NAME] [--kind KIND]
- nex repo deps [PATH] [--internal-only]
- nex repo impact <FILE_OR_SYMBOL> [PATH]
"""

from __future__ import annotations

import re
from typing import Annotated, Any, cast

import typer
from rich import box
from rich.table import Table

from nex.client.exceptions import NexClientError
from nex.core.context import CLIContext
from nex.core.credentials import get_stored_token
from nex.core.exceptions import NexError, NexRepositoryError
from nex.core.exit_codes import ExitCode
from nex.core.repository import (
    collect_safe_context,
    resolve_project_root,
)
from nex.output.json import print_json_success
from nex.output.terminal import console

app = typer.Typer(
    name="repo",
    help="Repository Intelligence — understand, index, search, and analyze codebase knowledge.",
    no_args_is_help=True,
)

UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


def _require_auth() -> str:
    """Ensure user is authenticated before performing remote operations."""
    token = get_stored_token()
    if not token:
        raise NexError(
            "Not authenticated. Please run 'nex login' first.",
            exit_code=ExitCode.AUTH_ERROR,
            suggestion="Run 'nex login' to sign in via your web browser.",
        )
    return token


def _resolve_repo(
    cli_ctx: CLIContext,
    target_repo: str | None = None,
    path_override: str | None = None,
) -> dict[str, Any]:
    """
    Resolve the target repository object from explicit argument, local git remote,
    or directory name matching.
    """
    _require_auth()
    root = resolve_project_root(path_override or cli_ctx.repo_root)

    # 1. Direct UUID or slug identifier
    if target_repo:
        ident = target_repo.strip()
        if UUID_PATTERN.match(ident):
            try:
                repo = cli_ctx.client.request("GET", f"/repositories/{ident}/")
                if repo:
                    return cast(dict[str, Any], repo)
            except Exception:
                pass
        try:
            res = cli_ctx.client.request("GET", "/repositories/", params={"search": ident})
            repos = res.get("results", []) if isinstance(res, dict) else res
            for r in repos:
                if (
                    r.get("full_name", "").lower() == ident.lower()
                    or r.get("name", "").lower() == ident.lower()
                    or str(r.get("id")) == ident
                ):
                    return cast(dict[str, Any], r)
        except Exception:
            pass

    # 2. Local git remote match
    try:
        from nex.git.operations import get_remotes  # type: ignore[import-untyped]
        remotes = get_remotes(root)
        if remotes:
            origin = next((r for r in remotes if r.name == "origin"), remotes[0])
            url = origin.fetch_url or origin.push_url or ""
            match = re.search(r"github\.com[:/]([^/]+)/([^/.]+)(?:\.git)?", url)
            if match:
                full_name = f"{match.group(1)}/{match.group(2)}"
                res = cli_ctx.client.request("GET", "/repositories/", params={"search": full_name})
                repos = res.get("results", []) if isinstance(res, dict) else res
                for r in repos:
                    if r.get("full_name", "").lower() == full_name.lower():
                        return cast(dict[str, Any], r)
    except Exception:
        pass

    # 3. Match by directory name
    dir_name = root.name.lower()
    try:
        res = cli_ctx.client.request("GET", "/repositories/", params={"search": dir_name})
        repos = res.get("results", []) if isinstance(res, dict) else res
        for r in repos:
            if r.get("name", "").lower() == dir_name:
                return cast(dict[str, Any], r)
        # If user has only 1 repository, fall back to that
        res_all = cli_ctx.client.request("GET", "/repositories/", params={"page_size": 2})
        all_repos = res_all.get("results", []) if isinstance(res_all, dict) else res_all
        if len(all_repos) == 1:
            return cast(dict[str, Any], all_repos[0])
    except Exception:
        pass

    raise NexRepositoryError(
        f"Could not identify linked NEX repository for workspace '{root}'.",
        suggestion="Specify repository explicitly via --repo <id|name>, or run 'nex repos sync'.",
    )


# ---------------------------------------------------------------------------
# Command 1: nex repo index
# ---------------------------------------------------------------------------


@app.command(name="index")
def index_repository(
    ctx: typer.Context,
    path: Annotated[
        str | None,
        typer.Option("--path", "-p", help="Repository workspace path (default: current directory)."),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Repository UUID or slug override."),
    ] = None,
    reindex: Annotated[
        bool,
        typer.Option("--reindex", help="Force reindexing of all files bypassing content-hash cache."),
    ] = False,
) -> None:
    """Extract code intelligence, parse AST symbols, and generate vector embeddings."""
    cli_ctx: CLIContext = ctx.obj
    _require_auth()

    root = resolve_project_root(path or cli_ctx.repo_root)
    repo_obj = _resolve_repo(cli_ctx, repo, path)
    repo_id = str(repo_obj["id"])
    repo_name = repo_obj.get("full_name", repo_obj.get("name", repo_id))

    if not cli_ctx.json_mode:
        console.print(
            f"\n[bold #00D9FF]■ REPOSITORY INTELLIGENCE[/bold #00D9FF] "
            f"— Indexing [bold #F1F1F5]{repo_name}[/bold #F1F1F5] ({'full reindex' if reindex else 'incremental'})..."
        )

    # Collect bounded local repository context
    context = collect_safe_context(root)

    payload = {
        "reindex": reindex,
        "inventory_complete": bool(context.get("inventory_complete", False)),
        "file_samples": context.get("file_samples", []),
        "manifests": context.get("manifests", {}),
        "file_inventory": context.get("file_inventory", []),
        "commit_sha": context.get("commit_sha", ""),
        "branch": context.get("git_branch", ""),
    }

    try:
        res = cli_ctx.client.request(
            "POST",
            f"/repositories/{repo_id}/index/",
            json=payload,
        )
    except NexClientError as exc:
        raise NexError(f"Indexing dispatch failed: {exc.message}", exit_code=ExitCode.BACKEND_UNAVAILABLE) from exc

    status_val = str(res.get("status", "ready")).lower()
    if status_val == "failed":
        err_msg = res.get("error_message") or res.get("error") or res.get("message") or "Repository indexing failed."
        if cli_ctx.json_mode:
            print_json_success("repo.index", res, cli_ctx.correlation_id)
            raise typer.Exit(code=int(ExitCode.GENERAL_ERROR))
        raise NexError(f"Repository indexing failed: {err_msg}", exit_code=ExitCode.GENERAL_ERROR)

    if cli_ctx.json_mode:
        print_json_success("repo.index", res, cli_ctx.correlation_id)
        return

    status_tag = f"[#10B981]{res.get('status', 'ready').upper()}[/#10B981]"
    console.print(f"\n  [bold #10B981]✓[/bold #10B981] Indexing Status: {status_tag}")
    console.print(f"  • Files Processed: [bold #F1F1F5]{res.get('files_indexed', 0)}[/bold #F1F1F5]")
    console.print(f"  • Files Unchanged (Cached): [#A1A1B5]{res.get('files_unchanged', 0)}[/#A1A1B5]")
    if res.get("files_deleted", 0) > 0:
        console.print(f"  • Files Deleted (Pruned): [#EF4444]{res.get('files_deleted')}[/#EF4444]")
    console.print(f"  • Symbols Extracted: [bold #8B5CF6]{res.get('total_symbols', 0)}[/bold #8B5CF6]")
    console.print(f"  • Chunks Total: [bold #00D9FF]{res.get('total_chunks', 0)}[/bold #00D9FF]")
    if "chunks_embedded" in res or "chunks_reused" in res:
        console.print(
            f"  • Vector Embeddings: [bold #10B981]{res.get('chunks_embedded', 0)} new[/bold #10B981], "
            f"[#A1A1B5]{res.get('chunks_reused', 0)} reused[/#A1A1B5] "
            f"({res.get('embedding_model') or 'text-embedding-3-small'})"
        )
    console.print()


# ---------------------------------------------------------------------------
# Command 2: nex repo status
# ---------------------------------------------------------------------------


@app.command(name="status")
def repository_status(
    ctx: typer.Context,
    path: Annotated[
        str | None,
        typer.Option("--path", "-p", help="Repository path."),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Repository UUID or slug override."),
    ] = None,
) -> None:
    """Display indexing lifecycle status, version, and file statistics."""
    cli_ctx: CLIContext = ctx.obj
    _require_auth()

    repo_obj = _resolve_repo(cli_ctx, repo, path)
    repo_id = str(repo_obj["id"])
    repo_name = repo_obj.get("full_name", repo_obj.get("name", repo_id))

    try:
        status_res = cli_ctx.client.request("GET", f"/repositories/{repo_id}/index/status/")
        overview_res = cli_ctx.client.request("GET", f"/repositories/{repo_id}/intelligence/")
    except NexClientError as exc:
        raise NexError(f"Failed to query repository status: {exc.message}") from exc

    if cli_ctx.json_mode:
        print_json_success(
            "repo.status",
            {"status": status_res, "intelligence": overview_res},
            cli_ctx.correlation_id,
        )
        return

    console.print()
    table = Table(
        title=f"[bold #00D9FF]REPOSITORY INTELLIGENCE STATUS — {repo_name.upper()}[/bold #00D9FF]",
        box=box.SIMPLE_HEAVY,
        show_header=False,
    )
    table.add_column("Property", style="bold #A1A1B5")
    table.add_column("Value", style="#F1F1F5")

    st = status_res.get("status", "not_indexed").upper()
    color = "#10B981" if st == "READY" else ("#F59E0B" if st == "INDEXING" else "#EF4444")

    table.add_row("Indexing State", f"[{color}]{st}[/{color}]")
    table.add_row("Index Generation", f"v{status_res.get('index_version', 0)}")
    table.add_row("Total Files In Scope", str(status_res.get("total_files", 0)))
    table.add_row("Files Indexed", str(status_res.get("indexed_files", 0)))
    table.add_row("Symbols Cataloged", str(status_res.get("total_symbols", 0)))
    table.add_row("Code Chunks", str(status_res.get("total_chunks", 0)))
    if "embedded_chunks" in overview_res:
        table.add_row(
            "Embedded Vectors",
            f"{overview_res.get('embedded_chunks', 0)} ({overview_res.get('embedding_model', 'text-embedding-3-small')})",
        )
    table.add_row("Last Indexed At", status_res.get("completed_at") or "-")

    disc = overview_res.get("discovery_summary", {})
    if disc.get("languages"):
        table.add_row("Languages", ", ".join(disc["languages"]))
    if disc.get("frameworks"):
        table.add_row("Frameworks", ", ".join(disc["frameworks"]))
    if disc.get("entry_points"):
        table.add_row("Key Entry Points", ", ".join(disc["entry_points"][:3]))

    console.print(table)
    console.print()


# ---------------------------------------------------------------------------
# Command 3: nex repo search
# ---------------------------------------------------------------------------


@app.command(name="search")
def search_repository(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="Search query term, identifier, or phrase.")],
    path: Annotated[
        str | None,
        typer.Option("--path", "-p", help="Repository path."),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Repository UUID or slug override."),
    ] = None,
    type_: Annotated[
        str,
        typer.Option("--type", "-t", help="Search filter: 'all', 'symbol', or 'chunk'."),
    ] = "all",
    mode: Annotated[
        str,
        typer.Option("--mode", "-m", help="Retrieval mode: 'hybrid', 'semantic', or 'lexical'."),
    ] = "hybrid",
    symbol_type: Annotated[
        str | None,
        typer.Option("--symbol-type", "-s", help="Filter by symbol kind: 'function', 'class', 'method'."),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", help="Maximum results to return."),
    ] = 15,
    language: Annotated[
        str | None,
        typer.Option("--language", "-l", help="Filter by programming language."),
    ] = None,
    include_dependencies: Annotated[
        bool,
        typer.Option("--dependencies", help="Include module import/dependency context on results."),
    ] = False,
) -> None:
    """Execute hybrid RAG search (pgvector semantic + PostgreSQL FTS + RRF) across repository code."""
    cli_ctx: CLIContext = ctx.obj
    _require_auth()

    normalized_mode = mode.strip().lower()
    if normalized_mode not in {"hybrid", "semantic", "lexical"}:
        raise NexError(
            f"Unsupported search mode '{mode}'. Choose from: hybrid, semantic, lexical.",
            exit_code=ExitCode.INVALID_INPUT,
        )

    repo_obj = _resolve_repo(cli_ctx, repo, path)
    repo_id = str(repo_obj["id"])

    params: dict[str, Any] = {
        "q": query,
        "type": type_,
        "mode": normalized_mode,
        "limit": limit,
    }
    if symbol_type:
        params["symbol_type"] = symbol_type
    if language:
        params["language"] = language
    if include_dependencies:
        params["include_dependencies"] = "true"

    try:
        hits = cli_ctx.client.request("GET", f"/repositories/{repo_id}/intelligence/search/", params=params)
    except NexClientError as exc:
        raise NexError(f"Search request failed: {exc.message}") from exc

    if isinstance(hits, dict):
        results_list = hits.get("results", [])
        degraded = bool(hits.get("degraded", False))
        degraded_reason = hits.get("degraded_reason")
        mode_used = hits.get("retrieval_mode_used") or hits.get("retrieval_mode") or normalized_mode
        retrieval_summary = hits.get("retrieval_summary", {})
    else:
        results_list = hits if isinstance(hits, list) else []
        degraded = False
        degraded_reason = None
        mode_used = normalized_mode
        retrieval_summary = {}

    if not isinstance(results_list, list):
        results_list = []

    if cli_ctx.json_mode:
        print_json_success(
            "repo.search",
            {
                "query": query,
                "retrieval_mode": normalized_mode,
                "retrieval_mode_used": mode_used,
                "degraded": degraded,
                "degraded_reason": degraded_reason,
                "count": len(results_list),
                "results": results_list,
                "retrieval_summary": retrieval_summary,
            },
            cli_ctx.correlation_id,
        )
        return

    console.print()
    if degraded:
        console.print(
            f"[bold #F59E0B]⚠ Retrieval degraded ({mode_used} fallback):[/bold #F59E0B] "
            f"[#F59E0B]{degraded_reason or 'Semantic embedding unavailable'}[/#F59E0B]\n"
        )

    if not results_list:
        console.print(f"[#A1A1B5]No symbols or code chunks found matching '{query}'.[/#A1A1B5]\n")
        return

    table = Table(
        title=f"[bold #00D9FF]HYBRID CODE SEARCH ({mode_used.upper()}) — '{query}'[/bold #00D9FF]",
        box=box.SIMPLE_HEAVY,
        show_header=True,
        header_style="bold #A1A1B5",
    )
    table.add_column("Source", justify="center", no_wrap=True)
    table.add_column("Score", justify="right", style="#10B981", no_wrap=True)
    table.add_column("Location", style="bold #F1F1F5", overflow="fold")
    table.add_column("Symbol / Kind", style="#8B5CF6", overflow="fold")
    table.add_column("Snippet Preview", style="#A1A1B5")

    for h in results_list:
        r_src = str(h.get("retrieval_source") or h.get("result_type") or "hybrid").upper()
        if r_src == "HYBRID":
            src_badge = "[bold #10B981]HYBRID[/bold #10B981]"
        elif r_src == "SEMANTIC":
            src_badge = "[#00D9FF]SEMANTIC[/#00D9FF]"
        elif r_src == "LEXICAL":
            src_badge = "[#8B5CF6]LEXICAL[/#8B5CF6]"
        else:
            src_badge = f"[#A1A1B5]{r_src}[/#A1A1B5]"

        score_val = h.get("score")
        score_str = f"{float(score_val):.4f}" if isinstance(score_val, (int, float)) else "-"
        start_l = h.get("start_line") or 1
        end_l = h.get("end_line") or start_l
        loc = f"{h.get('file_path')}:{start_l}-{end_l}"
        sym_kind = f"{h.get('name')} ({h.get('kind')})" if h.get("name") else h.get("kind", "-")
        snip = str(h.get("snippet", "")).replace("\n", " ")[:60]

        table.add_row(src_badge, score_str, loc, sym_kind, snip)

    console.print(table)
    console.print()


# ---------------------------------------------------------------------------
# Command 4: nex repo symbols
# ---------------------------------------------------------------------------


@app.command(name="symbols")
def list_symbols(
    ctx: typer.Context,
    path: Annotated[
        str | None,
        typer.Option("--path", "-p", help="Filter by relative file path prefix."),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", "-n", help="Filter by symbol name."),
    ] = None,
    kind: Annotated[
        str | None,
        typer.Option("--kind", "-k", help="Filter by symbol kind (class, function, method)."),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Repository UUID or slug override."),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", help="Maximum symbols to display."),
    ] = 50,
) -> None:
    """List extracted classes, functions, and methods with accurate line numbers."""
    cli_ctx: CLIContext = ctx.obj
    _require_auth()

    repo_obj = _resolve_repo(cli_ctx, repo, path)
    repo_id = str(repo_obj["id"])

    params: dict[str, Any] = {"limit": limit}
    if path:
        params["path"] = path
    if name:
        params["name"] = name
    if kind:
        params["kind"] = kind

    try:
        raw_symbols = cli_ctx.client.request("GET", f"/repositories/{repo_id}/intelligence/symbols/", params=params)
        symbols_list: list[dict[str, Any]] = (
            raw_symbols.get("results", raw_symbols)
            if isinstance(raw_symbols, dict)
            else (raw_symbols if isinstance(raw_symbols, list) else [])
        )
    except NexClientError as exc:
        raise NexError(f"Failed to query symbols: {exc.message}") from exc

    if cli_ctx.json_mode:
        print_json_success("repo.symbols", {"count": len(symbols_list), "symbols": symbols_list}, cli_ctx.correlation_id)
        return

    console.print()
    if not symbols_list:
        console.print("[#A1A1B5]No symbols cataloged matching filter criteria.[/#A1A1B5]\n")
        return

    table = Table(
        title="[bold #00D9FF]EXTRACTED CODE SYMBOLS[/bold #00D9FF]",
        box=box.SIMPLE_HEAVY,
        show_header=True,
        header_style="bold #A1A1B5",
    )
    table.add_column("Kind", style="#8B5CF6")
    table.add_column("Qualified Name", style="bold #F1F1F5")
    table.add_column("Location", style="#A1A1B5")

    for s in symbols_list:
        loc = f"{s.get('file_path')}:{s.get('start_line')}-{s.get('end_line')}"
        table.add_row(str(s.get("kind", "-")), str(s.get("qualified_name", s.get("name"))), loc)

    console.print(table)
    console.print()


# ---------------------------------------------------------------------------
# Command 5: nex repo deps
# ---------------------------------------------------------------------------


@app.command(name="deps")
def view_dependencies(
    ctx: typer.Context,
    path: Annotated[
        str | None,
        typer.Option("--path", "-p", help="Filter by file path."),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Repository UUID or slug override."),
    ] = None,
    internal_only: Annotated[
        bool,
        typer.Option("--internal-only", help="Show only internal module dependencies."),
    ] = False,
) -> None:
    """Inspect component dependency relationships and circular import cycles."""
    cli_ctx: CLIContext = ctx.obj
    _require_auth()

    repo_obj = _resolve_repo(cli_ctx, repo, path)
    repo_id = str(repo_obj["id"])

    params: dict[str, Any] = {}
    if path:
        params["path"] = path
    if internal_only:
        params["internal_only"] = "true"

    try:
        res = cli_ctx.client.request("GET", f"/repositories/{repo_id}/intelligence/dependencies/", params=params)
    except NexClientError as exc:
        raise NexError(f"Failed to fetch dependencies: {exc.message}") from exc

    if cli_ctx.json_mode:
        print_json_success("repo.deps", res, cli_ctx.correlation_id)
        return

    console.print()
    circ = res.get("circular_dependencies", [])
    if circ:
        console.print(f"[bold #EF4444]⚠ WARNING: {len(circ)} Circular Import Cycle(s) Detected:[/bold #EF4444]")
        for c in circ:
            cycle_str = " -> ".join(c.get("cycle", []))
            console.print(f"  • [bold #EF4444]{cycle_str}[/bold #EF4444]")
        console.print()

    deps = res.get("dependencies", [])
    if not deps:
        console.print("[#A1A1B5]No dependency relationships recorded.[/#A1A1B5]\n")
        return

    table = Table(
        title="[bold #00D9FF]COMPONENT DEPENDENCY RELATIONSHIPS[/bold #00D9FF]",
        box=box.SIMPLE_HEAVY,
        show_header=True,
        header_style="bold #A1A1B5",
    )
    table.add_column("Source File", style="bold #F1F1F5")
    table.add_column("Type", justify="center")
    table.add_column("Target Module / Package", style="#00D9FF")
    table.add_column("Confidence", justify="center")

    for d in deps[:40]:
        is_int = d.get("is_internal", True)
        rel_tag = "[#10B981]INTERNAL[/#10B981]" if is_int else "[#A1A1B5]PACKAGE[/#A1A1B5]"
        table.add_row(
            d.get("source_path", "-"),
            rel_tag,
            d.get("target_module", "-"),
            d.get("confidence", "confirmed"),
        )

    console.print(table)
    console.print()


# ---------------------------------------------------------------------------
# Command 6: nex repo impact
# ---------------------------------------------------------------------------


@app.command(name="impact")
def analyze_impact(
    ctx: typer.Context,
    component: Annotated[str, typer.Argument(help="Relative file path or symbol name to analyze.")],
    path: Annotated[
        str | None,
        typer.Option("--path", "-p", help="Repository path."),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Repository UUID or slug override."),
    ] = None,
    depth: Annotated[
        int,
        typer.Option("--depth", "-d", help="Maximum transitive traversal depth."),
    ] = 3,
) -> None:
    """Analyze downstream change impact blast radius (affected files, tests, API boundaries)."""
    cli_ctx: CLIContext = ctx.obj
    _require_auth()

    repo_obj = _resolve_repo(cli_ctx, repo, path)
    repo_id = str(repo_obj["id"])

    payload = {"file_path": component, "max_depth": depth}

    try:
        report = cli_ctx.client.request(
            "POST",
            f"/repositories/{repo_id}/intelligence/impact/",
            json=payload,
        )
    except NexClientError as exc:
        raise NexError(f"Impact analysis failed: {exc.message}") from exc

    if cli_ctx.json_mode:
        print_json_success("repo.impact", report, cli_ctx.correlation_id)
        return

    console.print()
    console.print(
        f"[bold #00D9FF]■ CHANGE IMPACT BLAST RADIUS[/bold #00D9FF] — Target: [bold #F1F1F5]{component}[/bold #F1F1F5]"
    )
    console.print(f"  Confidence: [bold #10B981]{report.get('confidence', 'high').upper()}[/bold #10B981]\n")

    direct = report.get("directly_affected_files", [])
    trans = report.get("transitively_affected_files", [])
    tests = report.get("affected_tests", [])
    apis = report.get("affected_api_boundaries", [])

    table = Table(box=box.SIMPLE_HEAVY, show_header=True, header_style="bold #A1A1B5")
    table.add_column("Category", style="bold #00D9FF")
    table.add_column("Count", justify="center", style="bold #F1F1F5")
    table.add_column("Affected Components Preview", style="#A1A1B5")

    table.add_row("Directly Dependent", str(len(direct)), ", ".join(direct[:5]) or "(None)")
    table.add_row("Transitive Blast Radius", str(len(trans)), ", ".join(trans[:5]) or "(None)")
    table.add_row("Potentially Affected Tests", f"[#F59E0B]{len(tests)}[/#F59E0B]", ", ".join(tests[:5]) or "(None)")
    table.add_row("Affected API Boundaries", f"[#8B5CF6]{len(apis)}[/#8B5CF6]", ", ".join(apis[:5]) or "(None)")

    console.print(table)

    evidence = report.get("evidence", [])
    if evidence:
        console.print("[bold #A1A1B5]Direct Evidence Relationships:[/bold #A1A1B5]")
        for ev in evidence[:6]:
            console.print(f"  • [bold #F1F1F5]{ev.get('source')}[/bold #F1F1F5] imports [dim]{ev.get('imported_symbol')}[/dim]")

    console.print()
