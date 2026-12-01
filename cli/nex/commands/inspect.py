"""NEX Inspect Command.

Performs repository intelligence and codebase inspection.
Analyzes local codebase structure, detects technologies and dependencies,
identifies architectural patterns, verifies evidence, and produces a
structured engineering report.
"""

from __future__ import annotations

import logging
import sys
from typing import Annotated, Any

import typer

from nex.client.exceptions import (
    NexClientAuthError,
    NexClientError,
    NexClientNetworkError,
    NexClientResponseError,
    NexClientTimeoutError,
)
from nex.core.context import CLIContext
from nex.core.exceptions import NexError
from nex.core.repository import (
    collect_safe_context,
    find_git_root,
    resolve_within_repository,
)
from nex.output.json import print_json_error, print_json_success

logger = logging.getLogger("nex.commands.inspect")

app = typer.Typer(help="Inspect repository structure, architecture, and engineering health.")


@app.callback(invoke_without_command=True)
def inspect(
    ctx: typer.Context,
    target_path: Annotated[
        str | None,
        typer.Option(
            "--path",
            "-p",
            help="Target repository directory path for scoped inspection.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Perform local context collection and display plan without backend execution.",
        ),
    ] = False,
    summary_only: Annotated[
        bool,
        typer.Option(
            "--summary",
            "-s",
            help="Display only high-level summary metadata.",
        ),
    ] = False,
) -> None:
    """Inspect the current repository workspace, architecture, and detected frameworks."""
    cli_ctx: CLIContext = ctx.obj

    # 1. Resolve workspace root and scoped target path
    git_root = find_git_root(cli_ctx.repo_root) or cli_ctx.repo_root

    if target_path:
        target_dir = resolve_within_repository(target_path, git_root)
    else:
        target_dir = cli_ctx.repo_root

    if target_dir != git_root:
        try:
            clean_target_rel = str(target_dir.relative_to(git_root))
        except ValueError:
            clean_target_rel = ""
    else:
        clean_target_rel = ""

    # 2. Collect bounded repository context safely
    context_data = collect_safe_context(git_root, target_path=clean_target_rel)

    # 3. Dry-run execution
    if dry_run or cli_ctx.dry_run:
        if cli_ctx.json_mode:
            print_json_success(
                "inspect_dry_run",
                {"context": context_data, "dry_run": True},
                cli_ctx.correlation_id,
            )
            return

        cli_ctx.output.print_banner(
            "Repository Inspection Plan (Dry Run)",
            f"Scope: {clean_target_rel or '(Entire Workspace)'}",
        )

        size_mb = f"{context_data['total_bytes'] / (1024 * 1024):.2f} MB"
        langs = ", ".join(context_data["stats"].get("languages", [])) or "None"
        manifest_list = ", ".join(context_data["manifests"].keys()) or "None"

        cli_ctx.output.print_key_value_pairs(
            "Planned Inspection Scope",
            [
                ("Target Path", clean_target_rel or "<workspace_root>"),
                ("Total Tracked Files", f"{context_data['total_files']} files"),
                ("Samples In Budget", f"{len(context_data['file_samples'])} files ({size_mb})"),
                ("Detected Languages", langs),
                ("Priority Manifests", manifest_list),
                ("Git Branch", context_data.get("git_branch") or "HEAD"),
                ("Working Tree Dirty", "Yes" if context_data.get("is_dirty") else "No"),
            ],
        )
        cli_ctx.output.print_info("Dry run complete. No backend runs dispatched.")
        return

    # 4. Normal execution: dispatch to Django backend and FastAPI agent runtime
    if not cli_ctx.json_mode:
        cli_ctx.output.print_banner(
            "Repository Inspection",
            f"Scope: {clean_target_rel or '(Entire Workspace)'}",
        )
        cli_ctx.output.print_info(
            f"Collected local context: {context_data['total_files']} files, "
            f"{len(context_data['file_samples'])} samples in budget."
        )

    try:
        client = cli_ctx.client

        # Create AgentRun
        run_data = client.create_run(
            command="inspect",
            title=f"Inspect {clean_target_rel or 'repository'}",
            task_description=f"Inspect repository structure and architecture (target: {clean_target_rel or '<root>'})",
            target_path=clean_target_rel,
            commit_sha=context_data.get("commit_sha", ""),
            config={"summary_only": summary_only},
            auto_dispatch=False,
        )
        run_id = str(run_data["id"])

        if not cli_ctx.json_mode:
            cli_ctx.output.print_info(f"Created agent run '{run_id}'. Uploading repository context...")

        # Upload Context
        client.upload_run_context(run_id, context_data)

        # Dispatch Run
        client.dispatch_run(run_id)

        if not cli_ctx.json_mode:
            cli_ctx.output.print_info("Execution dispatched. Streaming LangGraph workflow progress...")
            try:
                last_stage = ""
                for ev in client.stream_run_events(run_id, timeout=300.0):
                    ev_type = ev.get("event_type", "")
                    stage = ev.get("stage", "")
                    node = ev.get("node", "")

                    if stage and stage != last_stage:
                        last_stage = stage
                        stage_title = stage.replace("_", " ").title()
                        cli_ctx.output.print_info(f"▶ Stage: {stage_title}")

                    if ev_type == "workflow.node.started" and node:
                        node_title = node.replace("_", " ").title()
                        cli_ctx.output.print_info(f"  • Running {node_title}...")
                    elif ev_type == "workflow.node.completed" and node:
                        dur = ev.get("data", {}).get("duration_ms", 0.0)
                        cli_ctx.output.print_success(f"  ✓ {node.replace('_', ' ').title()} complete ({dur:.0f}ms)")
                    elif ev_type == "llm.usage":
                        tokens = ev.get("data", {}).get("total_tokens", 0)
                        model = ev.get("data", {}).get("model", "")
                        cli_ctx.output.print_info(f"    ↳ Tokens: {tokens} [{model}]")
                    elif ev_type in ("run.completed", "run.failed", "run.cancelled", "close"):
                        break
            except KeyboardInterrupt:
                cli_ctx.output.print_warning("Execution interrupted. Requesting run cancellation...")
                try:
                    client.cancel_run(run_id)
                    cli_ctx.output.print_info(f"Cancellation requested for run '{run_id}'.")
                except Exception:
                    pass
                sys.exit(1)
            except Exception as stream_err:
                logger.debug("Live stream disconnected (%s); falling back to polling", stream_err)

        # Poll until complete
        final_run = client.poll_run_until_complete(run_id, poll_interval=1.0, timeout=300.0)

    except NexClientAuthError as err:
        if cli_ctx.json_mode:
            print_json_error("inspect", err)
        else:
            cli_ctx.output.print_error(
                f"Authentication failed: {err.message}",
                suggestion="Run 'nex login' to authenticate with the NEX backend.",
            )
        sys.exit(err.exit_code)

    except (NexClientNetworkError, NexClientTimeoutError) as err:
        if cli_ctx.json_mode:
            print_json_error("inspect", err)
        else:
            cli_ctx.output.print_error(
                f"Backend communication failure: {err.message}",
                suggestion="Verify that NEX backend and agent-runtime services are healthy.",
            )
        sys.exit(err.exit_code)

    except (NexClientResponseError, NexClientError) as err:
        if cli_ctx.json_mode:
            print_json_error("inspect", err)
        else:
            cli_ctx.output.print_error(f"Backend returned error: {err.message}")
        sys.exit(err.exit_code)

    # 5. Format and display results
    run_status = final_run.get("status")

    if run_status == "completed":
        report = final_run.get("result") or {}

        if cli_ctx.json_mode:
            print_json_success("inspect", report, cli_ctx.correlation_id)
            return

        _render_inspection_report(cli_ctx, report, summary_only)

    elif run_status == "cancelled":
        if cli_ctx.json_mode:
            print_json_error("inspect", NexError("Inspection was cancelled.", exit_code=1))
        else:
            cli_ctx.output.print_warning(f"Agent run '{run_id}' was cancelled.")
        sys.exit(1)

    else:
        err_dict = final_run.get("error") or {}
        err_msg = err_dict.get("message", "Inspection execution failed.")
        if cli_ctx.json_mode:
            print_json_error("inspect", NexError(err_msg, exit_code=1))
        else:
            cli_ctx.output.print_error(
                f"Inspection failed: {err_msg}",
                suggestion="Check the run logs for diagnostic details.",
            )
        sys.exit(1)


def _render_inspection_report(
    cli_ctx: CLIContext,
    report: dict[str, Any],
    summary_only: bool,
) -> None:
    """Render structured cyber brutalist report presentation."""
    summary_text = report.get("summary", "Inspection completed.")
    cli_ctx.output.print_info(summary_text)

    assessment = report.get("assessment", {})
    maintainability = assessment.get("maintainability_score", 0)
    readiness = assessment.get("readiness_for_automation", 0)

    cli_ctx.output.print_key_value_pairs(
        "Engineering Health Assessment",
        [
            ("Architecture Style", report.get("architecture_type", "monolith")),
            ("Maintainability Score", f"{maintainability}/100"),
            ("Automation Readiness", f"{readiness}/100"),
        ],
    )

    # Technologies Table
    technologies = report.get("technologies", [])
    if technologies:
        t_columns = ["Technology", "Category", "Version", "Source"]
        t_rows: list[list[str]] = []
        for t in technologies:
            t_rows.append(
                [
                    str(t.get("name", "")),
                    str(t.get("category", "")),
                    str(t.get("version") or "-"),
                    str(t.get("source", "")),
                ]
            )
        cli_ctx.output.print_table("Detected Technologies", t_columns, t_rows)

    if summary_only:
        cli_ctx.output.print_success("Summary inspection complete.")
        return

    # Key Components Table
    components = report.get("key_components", [])
    if components:
        c_columns = ["Component", "Files", "Description"]
        c_rows: list[list[str]] = []
        for c in components[:8]:
            c_rows.append(
                [
                    str(c.get("name", "")),
                    str(c.get("file_count", "")),
                    str(c.get("description", "")),
                ]
            )
        cli_ctx.output.print_table("Key Architectural Components", c_columns, c_rows)

    # Findings Table
    findings = report.get("findings", [])
    if findings:
        f_columns = ["ID", "Severity", "Finding Title", "Evidence Paths"]
        f_rows: list[list[str]] = []
        for f in findings:
            evidence_paths = ", ".join(
                e.get("path", "") for e in f.get("evidence", []) if isinstance(e, dict)
            ) or "-"
            f_rows.append(
                [
                    str(f.get("id", "")),
                    str(f.get("severity", "")).upper(),
                    str(f.get("title", "")),
                    evidence_paths,
                ]
            )
        cli_ctx.output.print_table("Evidence-Based Findings", f_columns, f_rows)

    # Strengths and Risks
    strengths = assessment.get("strengths", [])
    if strengths:
        cli_ctx.output.print_key_value_pairs(
            "Engineering Strengths",
            [(f"✓ {s}", "") for s in strengths],
        )

    risks = assessment.get("risks", [])
    if risks:
        cli_ctx.output.print_key_value_pairs(
            "Identified Risks",
            [(f"▲ {r}", "") for r in risks],
        )

    actions = assessment.get("next_recommended_actions", [])
    if actions:
        cli_ctx.output.print_key_value_pairs(
            "Recommended Next Steps",
            [(f"→ {a}", "") for a in actions],
        )

    cli_ctx.output.print_success("Repository inspection complete. Engineering report generated.")
