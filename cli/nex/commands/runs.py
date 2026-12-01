"""NEX Runs Command.

Inspects historical AI agent execution runs, task statuses, events, and telemetry
by communicating with the Django backend API gateway.
"""

from __future__ import annotations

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
from nex.core.exceptions import NexAuthError, NexBackendUnavailableError, NexError
from nex.output.json import print_json_error, print_json_success

app = typer.Typer(help="Inspect historical AI agent task runs and execution logs.")

_TERMINAL_STATUSES = {"completed", "failed", "cancelled"}


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


@app.command("list")
def list_runs(
    ctx: typer.Context,
    limit: Annotated[
        int,
        typer.Option(
            "--limit", "-n", min=1, max=100, help="Maximum number of runs to display."
        ),
    ] = 10,
    status: Annotated[
        str | None,
        typer.Option(
            "--status",
            "-s",
            help="Filter by status: queued, running, waiting_approval, completed, failed, cancelled.",
        ),
    ] = None,
    command: Annotated[
        str | None,
        typer.Option(
            "--command",
            "-c",
            help="Filter by command: inspect, review, fix, test, security.",
        ),
    ] = None,
) -> None:
    """List recent AI task runs from the NEX backend."""
    cli_ctx: CLIContext = ctx.obj

    try:
        runs = cli_ctx.client.get_runs(limit=limit, status=status, command=command)
    except (NexClientNetworkError, NexClientTimeoutError) as err:
        raise NexBackendUnavailableError(
            f"Cannot connect to NEX backend at {cli_ctx.config.api.base_url}: {err}",
            suggestion="Ensure the NEX backend container is running (docker compose up -d nex-backend).",
        ) from err
    except NexClientAuthError as err:
        raise NexAuthError(
            f"Authentication failed querying runs: {err}",
            suggestion="Check your API key in ~/.nex/config.toml or NEX_API_KEY environment variable.",
        ) from err
    except NexClientResponseError as err:
        raise NexBackendUnavailableError(f"Backend returned error: {err}") from err
    except NexClientError as err:
        raise NexBackendUnavailableError(f"Client communication error: {err}") from err

    if cli_ctx.json_mode:
        print_json_success(
            "runs list",
            {"runs": runs, "total": len(runs), "filters": {"status": status, "command": command}},
            cli_ctx.correlation_id,
        )
        return

    filter_desc = ""
    if status:
        filter_desc += f"  Status: {status.upper()}"
    if command:
        filter_desc += f"  Command: {command.upper()}"

    cli_ctx.output.print_banner("Agent Task Runs", filter_desc.strip() or f"Limit: {limit}")

    if not runs:
        cli_ctx.output.print_info(
            "No task runs recorded matching the current filters. "
            "Start a new inspection with 'nex inspect'."
        )
        return

    table_rows = []
    for r in runs:
        run_id = str(r.get("id", "unknown"))[:8]
        task_type = str(r.get("command") or r.get("task_type", "general"))
        run_status = str(r.get("status", "unknown"))
        target = str(r.get("target_path") or "<root>")
        if len(target) > 24:
            target = "..." + target[-21:]
        duration_s = r.get("duration_seconds")
        if duration_s is not None:
            duration = f"{duration_s:.1f}s"
        else:
            duration = "-"
        created_at = str(r.get("created_at", "-"))[:19].replace("T", " ")
        table_rows.append([run_id, task_type, run_status, target, duration, created_at])

    cli_ctx.output.print_table(
        "Recent Task Runs",
        ["Run ID", "Command", "Status", "Target", "Duration", "Created At"],
        table_rows,
    )


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------


@app.command("show")
def show_run(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Argument(help="UUID or prefix of the agent run.")],
    events: Annotated[
        int,
        typer.Option("--events", "-e", min=0, max=100, help="Number of recent events to display (0 to hide)."),
    ] = 20,
) -> None:
    """Show full detail for a specific agent run including events, telemetry, and report."""
    cli_ctx: CLIContext = ctx.obj
    client = cli_ctx.client

    # Fetch run detail
    try:
        run_data = client.get_run(run_id)
    except (NexClientNetworkError, NexClientTimeoutError) as err:
        raise NexBackendUnavailableError(
            f"Cannot connect to NEX backend: {err}",
            suggestion="Ensure the NEX backend container is running.",
        ) from err
    except NexClientAuthError as err:
        raise NexAuthError(f"Authentication failed querying run '{run_id}': {err}") from err
    except NexClientResponseError as err:
        if err.status_code == 404:
            if cli_ctx.json_mode:
                print_json_error("runs show", NexError(f"Run '{run_id}' not found.", exit_code=1))
            else:
                cli_ctx.output.print_error(f"Agent run '{run_id}' was not found on the backend.")
            sys.exit(1)
        raise NexBackendUnavailableError(f"Backend returned error: {err}") from err
    except NexClientError as err:
        raise NexBackendUnavailableError(f"Client communication failure: {err}") from err

    # Fetch telemetry (best-effort)
    telemetry: dict[str, Any] = {}
    try:
        telemetry = client.get_run_telemetry(run_id)
    except Exception:
        pass

    # Fetch recent events (best-effort)
    recent_events: list[dict[str, Any]] = []
    if events > 0:
        try:
            ev_resp = client.get_run_events(run_id, limit=events)
            recent_events = ev_resp.get("events", [])
        except Exception:
            pass

    if cli_ctx.json_mode:
        print_json_success(
            "runs show",
            {"run": run_data, "telemetry": telemetry, "recent_events": recent_events},
            cli_ctx.correlation_id,
        )
        return

    full_id = str(run_data.get("id", run_id))
    run_status = str(run_data.get("status", "unknown"))
    run_command = str(run_data.get("command", "-"))

    cli_ctx.output.print_banner(
        f"Run Detail: {full_id[:8]}",
        f"Command: {run_command.upper()}  |  Status: {run_status.upper()}",
    )

    # Core metadata
    duration_s = run_data.get("duration_seconds")
    duration_str = f"{duration_s:.1f}s" if duration_s is not None else "-"

    cli_ctx.output.print_key_value_pairs(
        "Run Attributes",
        [
            ("Run ID", full_id),
            ("Command", run_command),
            ("Status", run_status),
            ("Title", str(run_data.get("title") or "-")),
            ("Target Path", str(run_data.get("target_path") or "<repository root>")),
            ("Source", str(run_data.get("source") or "-")),
            ("Duration", duration_str),
            ("Created At", str(run_data.get("created_at") or "-")[:19].replace("T", " ")),
            ("Started At", str(run_data.get("started_at") or "Pending")[:19].replace("T", " ")),
            ("Completed At", str(run_data.get("completed_at") or "-")[:19].replace("T", " ")),
            ("Cancellable", "Yes" if run_data.get("is_cancellable") else "No"),
        ],
    )

    # Telemetry
    if telemetry:
        total_tokens = telemetry.get("total_tokens", 0)
        prompt_tokens = telemetry.get("prompt_tokens", 0)
        completion_tokens = telemetry.get("completion_tokens", 0)
        models = ", ".join(telemetry.get("models_used") or []) or "-"
        current_stage = telemetry.get("current_stage") or "-"
        total_ev = telemetry.get("total_events", 0)

        cli_ctx.output.print_key_value_pairs(
            "Execution Telemetry",
            [
                ("Total Tokens", str(total_tokens)),
                ("Prompt Tokens", str(prompt_tokens)),
                ("Completion Tokens", str(completion_tokens)),
                ("Models Used", models),
                ("Current Stage", current_stage),
                ("Total Events", str(total_ev)),
                ("Warnings", str(telemetry.get("warning_count", 0))),
                ("Errors", str(telemetry.get("error_count", 0))),
            ],
        )

    # Recent events table
    if recent_events:
        ev_rows = []
        for ev in recent_events:
            seq = str(ev.get("sequence", "-"))
            ev_type = str(ev.get("event_type", "-"))
            stage = str(ev.get("stage") or "-")
            node = str(ev.get("node") or "-")
            sev = str(ev.get("severity") or "info")
            msg = str(ev.get("message") or "")
            if len(msg) > 60:
                msg = msg[:57] + "..."
            ev_rows.append([seq, stage, node, ev_type, sev, msg])

        cli_ctx.output.print_table(
            f"Recent Events (last {len(recent_events)})",
            ["#", "Stage", "Node", "Type", "Severity", "Message"],
            ev_rows,
        )

    # Inspection report summary
    if run_status == "completed":
        report = run_data.get("result") or {}
        summary = report.get("summary")
        arch = report.get("architecture_type")
        assessment = report.get("assessment") or {}
        maintainability = assessment.get("maintainability_score")
        readiness = assessment.get("readiness_for_automation")

        if summary or arch:
            pairs: list[tuple[str, str]] = []
            if summary:
                pairs.append(("Summary", summary))
            if arch:
                pairs.append(("Architecture", str(arch)))
            if maintainability is not None:
                pairs.append(("Maintainability Score", f"{maintainability}/100"))
            if readiness is not None:
                pairs.append(("Automation Readiness", f"{readiness}/100"))
            cli_ctx.output.print_key_value_pairs("Inspection Report Summary", pairs)

    elif run_status == "failed":
        err_dict = run_data.get("error") or {}
        err_msg = err_dict.get("message", "Execution failed without detailed error information.")
        cli_ctx.output.print_error(f"Run failed: {err_msg}")


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------


@app.command("cancel")
def cancel_run(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Argument(help="UUID of the agent run to cancel.")],
) -> None:
    """Cancel a queued or running agent run."""
    cli_ctx: CLIContext = ctx.obj
    client = cli_ctx.client

    # First check if the run exists and is cancellable
    try:
        run_data = client.get_run(run_id)
    except (NexClientNetworkError, NexClientTimeoutError) as err:
        raise NexBackendUnavailableError(
            f"Cannot connect to NEX backend: {err}",
            suggestion="Ensure the NEX backend container is running.",
        ) from err
    except NexClientAuthError as err:
        raise NexAuthError(f"Authentication failed querying run '{run_id}': {err}") from err
    except NexClientResponseError as err:
        if err.status_code == 404:
            if cli_ctx.json_mode:
                print_json_error("runs cancel", NexError(f"Run '{run_id}' not found.", exit_code=1))
            else:
                cli_ctx.output.print_error(f"Agent run '{run_id}' was not found.")
            sys.exit(1)
        raise NexBackendUnavailableError(f"Backend returned error: {err}") from err
    except NexClientError as err:
        raise NexBackendUnavailableError(f"Client communication failure: {err}") from err

    if not run_data.get("is_cancellable", False):
        current_status = run_data.get("status", "unknown")
        if cli_ctx.json_mode:
            print_json_error(
                "runs cancel",
                NexError(
                    f"Run '{run_id}' cannot be cancelled (current status: {current_status}).",
                    exit_code=1,
                ),
            )
        else:
            cli_ctx.output.print_error(
                f"Run '{run_id[:8]}' cannot be cancelled.",
                suggestion=f"Current status is '{current_status}'. Only queued or running runs can be cancelled.",
            )
        sys.exit(1)

    # Perform cancellation
    try:
        cancel_data = client.cancel_run(run_id)
    except NexClientAuthError as err:
        raise NexAuthError(f"Authentication failed cancelling run '{run_id}': {err}") from err
    except NexClientResponseError as err:
        if cli_ctx.json_mode:
            print_json_error("runs cancel", NexError(str(err), exit_code=1))
        else:
            cli_ctx.output.print_error(f"Backend returned error cancelling run: {err.message}")
        sys.exit(1)
    except NexClientError as err:
        raise NexBackendUnavailableError(f"Cancel request failed: {err}") from err

    if cli_ctx.json_mode:
        print_json_success("runs cancel", cancel_data, cli_ctx.correlation_id)
        return

    new_status = cancel_data.get("status", "cancellation_requested")
    cli_ctx.output.print_success(
        f"Cancellation requested for run '{run_id[:8]}'. New status: {new_status.upper()}."
    )


# ---------------------------------------------------------------------------
# get (kept for backward compatibility — prefer 'show')
# ---------------------------------------------------------------------------


@app.command("get")
def get_run(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Argument(help="UUID or identifier of the task run.")],
) -> None:
    """Retrieve raw execution data for a specific task run. (Use 'show' for a richer view.)"""
    cli_ctx: CLIContext = ctx.obj

    try:
        run_data = cli_ctx.client.get_run(run_id)
    except (NexClientNetworkError, NexClientTimeoutError) as err:
        raise NexBackendUnavailableError(
            f"Cannot connect to NEX backend at {cli_ctx.config.api.base_url}: {err}",
            suggestion="Ensure the NEX backend container is running.",
        ) from err
    except NexClientAuthError as err:
        raise NexAuthError(
            f"Authentication failed querying run '{run_id}': {err}",
        ) from err
    except NexClientResponseError as err:
        if err.status_code == 404:
            if cli_ctx.json_mode:
                print_json_success(
                    "runs get",
                    {
                        "run_id": run_id,
                        "found": False,
                        "message": f"Run '{run_id}' not found.",
                    },
                    cli_ctx.correlation_id,
                )
                return
            cli_ctx.output.print_warning(
                f"Task run '{run_id}' was not found on backend."
            )
            return
        raise NexBackendUnavailableError(f"Backend returned error: {err}") from err
    except NexClientError as err:
        raise NexBackendUnavailableError(
            f"Client communication failure: {err}"
        ) from err

    if cli_ctx.json_mode:
        print_json_success("runs get", run_data, cli_ctx.correlation_id)
        return

    cli_ctx.output.print_banner("Task Run Details", f"ID: {run_id}")
    items = [(k, v) for k, v in run_data.items() if not isinstance(v, (dict, list))]
    cli_ctx.output.print_key_value_pairs("Run Attributes", items)


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------


@app.command("events")
def run_events(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Argument(help="UUID of the agent run.")],
    follow: Annotated[
        bool,
        typer.Option("--follow", "-f", help="Stream live execution events in real-time."),
    ] = False,
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", min=1, max=500, help="Maximum historical events to retrieve."),
    ] = 100,
    after_seq: Annotated[
        int,
        typer.Option("--after-seq", help="Only return events after this sequence number."),
    ] = 0,
) -> None:
    """Inspect or follow real-time execution events for an agent run."""
    cli_ctx: CLIContext = ctx.obj

    if follow:
        if not cli_ctx.json_mode:
            cli_ctx.output.print_banner(f"Live Stream: Run {run_id[:8]}", "Following events...")
        try:
            for ev in cli_ctx.client.stream_run_events(run_id, after_sequence=after_seq):
                if cli_ctx.json_mode:
                    print_json_success("runs events", ev, cli_ctx.correlation_id)
                else:
                    seq = ev.get("sequence", "-")
                    ev_type = ev.get("event_type", "event")
                    stage = ev.get("stage", "")
                    node = ev.get("node", "")
                    msg = ev.get("message") or str(ev.get("data", ""))
                    stage_str = f"[{stage}] " if stage else ""
                    node_str = f"({node}) " if node else ""
                    cli_ctx.output.print_info(f"#{seq} {stage_str}{node_str}{ev_type}: {msg}")
        except KeyboardInterrupt:
            cli_ctx.output.print_warning("Streaming cancelled by user.")
        except Exception as err:
            raise NexBackendUnavailableError(f"Streaming error: {err}") from err
        return

    try:
        events_resp = cli_ctx.client.get_run_events(
            run_id, after_sequence=after_seq or None, limit=limit
        )
    except NexClientAuthError as err:
        raise NexAuthError(f"Authentication failed: {err}") from err
    except NexClientError as err:
        raise NexBackendUnavailableError(f"Error querying events: {err}") from err

    event_list = events_resp.get("events", [])
    if cli_ctx.json_mode:
        print_json_success("runs events", events_resp, cli_ctx.correlation_id)
        return

    cli_ctx.output.print_banner(f"Events for Run {run_id[:8]}", f"Total: {len(event_list)}")
    if not event_list:
        cli_ctx.output.print_info(f"No events recorded yet for run {run_id}.")
        return

    table_rows = []
    for ev in event_list:
        seq = str(ev.get("sequence", "-"))
        ev_type = str(ev.get("event_type", "-"))
        stage = str(ev.get("stage") or "-")
        node = str(ev.get("node") or "-")
        severity = str(ev.get("severity") or "info")
        msg = str(ev.get("message") or "")
        if len(msg) > 50:
            msg = msg[:47] + "..."
        table_rows.append([seq, stage, node, ev_type, severity, msg])

    cli_ctx.output.print_table(
        f"Execution Audit Trail ({len(event_list)} events)",
        ["#", "Stage", "Node", "Type", "Severity", "Message"],
        table_rows,
    )


# ---------------------------------------------------------------------------
# default callback
# ---------------------------------------------------------------------------


@app.callback(invoke_without_command=True)
def default_callback(ctx: typer.Context) -> None:
    """List runs by default when invoked without subcommands."""
    if ctx.invoked_subcommand is None:
        list_runs(ctx)
