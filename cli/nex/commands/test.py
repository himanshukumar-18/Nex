"""NEX Test Command.

Verifies code correctness across the hybrid execution architecture (Local vs Isolated Sandbox).
When dispatched remotely, creates a `test` AgentRun via the authenticated Django gateway,
which executes inside a disposable, hardened Docker sandbox managed by sandbox-controller.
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
from nex.core.approvals import ApprovalPolicy, RiskLevel
from nex.core.context import CLIContext
from nex.core.exceptions import NexAuthError, NexBackendUnavailableError, NexError
from nex.core.execution_policy import ExecutionTarget
from nex.core.repository import find_git_root, resolve_within_repository
from nex.output.json import print_json_error, print_json_success

app = typer.Typer(help="Run automated tests using hybrid execution policy.")

_ALLOWED_PROFILES = {"pytest", "python_unittest", "ruff_check", "node_test", "vitest"}
_ALLOWED_RUNTIMES = {"python", "node"}


@app.callback(invoke_without_command=True)
def test(
    ctx: typer.Context,
    local: Annotated[
        bool,
        typer.Option(
            "--local",
            "-l",
            help="Force local test execution (bypasses sandbox isolation).",
        ),
    ] = False,
    test_target: Annotated[
        str | None,
        typer.Option(
            "--target", "-t", help="Specific test path or pattern to execute."
        ),
    ] = None,
    repository_id: Annotated[
        str | None,
        typer.Option(
            "--repo",
            "-r",
            help="Authorized NEX Repository UUID to verify in the remote Docker sandbox.",
        ),
    ] = None,
    dispatch: Annotated[
        bool,
        typer.Option(
            "--dispatch",
            "-d",
            help="Dispatch a real isolated Docker sandbox run to the NEX backend.",
        ),
    ] = False,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Explicit command profile: pytest, python_unittest, ruff_check, node_test, vitest.",
        ),
    ] = None,
    runtime_profile: Annotated[
        str | None,
        typer.Option(
            "--runtime",
            help="Explicit runtime image profile: python or node.",
        ),
    ] = None,
    timeout_seconds: Annotated[
        int,
        typer.Option(
            "--timeout",
            min=5,
            max=300,
            help="Hard sandbox container timeout in seconds (5-300).",
        ),
    ] = 60,
    wait: Annotated[
        bool,
        typer.Option(
            "--wait/--no-wait",
            help="Wait for remote sandbox run completion and display bounded test output.",
        ),
    ] = True,
) -> None:
    """Execute test suites respecting hybrid sandbox isolation policies."""
    cli_ctx: CLIContext = ctx.obj
    target_env = ExecutionTarget.LOCAL if local else ExecutionTarget.REMOTE_SANDBOX

    if local:
        # Local execution of test suites requires HIGH risk approval
        ApprovalPolicy.request_approval(
            "Executing tests locally bypasses isolated sandbox containerization. Proceed?",
            operation_name="local_test_execution",
            risk_level=RiskLevel.HIGH,
            yes_flag=cli_ctx.yes,
        )

        test_data: dict[str, Any] = {
            "execution_target": target_env.value,
            "target": test_target or "all",
            "policy": "local_direct",
            "status": "policy_approved",
            "message": (
                "Local test execution policy approved. Direct local execution "
                "is intentionally excluded when using isolated remote verification."
            ),
        }

        if cli_ctx.json_mode:
            print_json_success("test", test_data, cli_ctx.correlation_id)
            return

        cli_ctx.output.print_banner(
            "Verification & Test Execution", f"Target: {test_target or 'default suite'}"
        )
        cli_ctx.output.print_key_value_pairs(
            "Execution Policy",
            [
                ("Target Environment", "[bold #F59E0B]LOCAL (UNSANDBOXED)[/bold #F59E0B]"),
                ("Selected Target", test_target or "all"),
                ("Sandbox Isolation", "Disabled"),
                ("Safety Status", "Policy Compliant"),
            ],
        )
        cli_ctx.output.print_warning(
            "Local test execution was confirmed. Untrusted test suites should run "
            "inside isolated sandboxes to prevent host environment tampering."
        )
        return

    # Remote isolated Docker sandbox execution when --dispatch (or --repo) is requested cleanly.
    if (dispatch or repository_id) and not cli_ctx.dry_run:
        if not repository_id:
            raise NexError(
                "Remote sandbox test dispatch requires '--repo <REPOSITORY_UUID>'.",
                suggestion="List your synced repositories with `nex repos list` first.",
            )

        if profile and profile not in _ALLOWED_PROFILES:
            raise NexError(
                f"Unsupported test profile '{profile}'. Allowed: {', '.join(sorted(_ALLOWED_PROFILES))}."
            )
        if runtime_profile and runtime_profile not in _ALLOWED_RUNTIMES:
            raise NexError(
                f"Unsupported runtime profile '{runtime_profile}'. Allowed: python, node."
            )

        clean_target_rel = ""
        if test_target:
            git_root = find_git_root(cli_ctx.repo_root) or cli_ctx.repo_root
            target_dir = resolve_within_repository(test_target, git_root)
            if target_dir != git_root:
                try:
                    clean_target_rel = str(target_dir.relative_to(git_root))
                except ValueError:
                    clean_target_rel = ""

        run_cfg: dict[str, Any] = {"timeout_seconds": timeout_seconds}
        if profile:
            run_cfg["command_profile"] = profile
        if runtime_profile:
            run_cfg["runtime_profile"] = runtime_profile

        try:
            client = cli_ctx.client
            run_data = client.create_run(
                command="test",
                title=f"Sandbox test {clean_target_rel or 'repository'}",
                task_description=f"Run isolated sandbox verification (target: {clean_target_rel or '<root>'})",
                target_path=clean_target_rel,
                repository=repository_id,
                config=run_cfg,
                auto_dispatch=False,
            )
            run_id = str(run_data["id"])
            client.dispatch_run(run_id)

            final_run = (
                client.poll_run_until_complete(run_id, timeout=float(timeout_seconds + 30))
                if wait
                else client.get_run(run_id)
            )
        except (NexClientNetworkError, NexClientTimeoutError) as err:
            raise NexBackendUnavailableError(
                f"Cannot reach NEX backend during sandbox test dispatch: {err}"
            ) from err
        except NexClientAuthError as err:
            raise NexAuthError(f"Authentication failed dispatching sandbox test: {err}") from err
        except (NexClientResponseError, NexClientError) as err:
            if cli_ctx.json_mode:
                print_json_error("test", err, cli_ctx.correlation_id)
                sys.exit(1)
            raise NexError(f"Sandbox test dispatch failed: {err}") from err

        if cli_ctx.json_mode:
            print_json_success("test", final_run, cli_ctx.correlation_id)
            if final_run.get("status") != "completed":
                sys.exit(1)
            return

        cli_ctx.output.print_banner(
            "Verification & Test Execution",
            f"Run {run_id} | Target: {clean_target_rel or '<root>'}",
        )
        result_payload = final_run.get("result") or {}
        cli_ctx.output.print_key_value_pairs(
            "Sandbox Result",
            [
                ("Run ID", run_id),
                ("Status", str(final_run.get("status", "unknown")).upper()),
                ("Runtime Profile", str(result_payload.get("runtime_profile") or runtime_profile or "auto")),
                ("Command Profile", str(result_payload.get("command_profile") or profile or "auto")),
                ("Exit Code", str(result_payload.get("exit_code", "—"))),
                ("Cleanup Status", str(result_payload.get("cleanup_status", "—"))),
            ],
        )
        if result_payload.get("truncated_stdout") or result_payload.get("truncated_stderr"):
            cli_ctx.output.print_warning(
                "Sandbox output exceeded the configured byte ceiling and was truncated."
            )
        if result_payload.get("stdout_excerpt"):
            cli_ctx.output.print_info(str(result_payload["stdout_excerpt"]))
        if final_run.get("status") != "completed":
            sys.exit(1)
        return

    # Policy summary / default non-dispatch mode (preserves CLI contract safely)
    test_data = {
        "execution_target": target_env.value,
        "target": test_target or "all",
        "policy": "isolated_sandbox",
        "status": "ready_for_agent_runtime",
        "message": (
            "Hybrid execution policy: Test verification routes to isolated Docker code sandbox. "
            "Pass --repo <UUID> --dispatch to trigger remote sandbox verification."
        ),
    }

    if cli_ctx.json_mode:
        print_json_success("test", test_data, cli_ctx.correlation_id)
        return

    cli_ctx.output.print_banner(
        "Verification & Test Execution", f"Target: {test_target or 'default suite'}"
    )
    cli_ctx.output.print_key_value_pairs(
        "Execution Policy",
        [
            ("Target Environment", "[bold #22C55E]ISOLATED SANDBOX (DEFAULT)[/bold #22C55E]"),
            ("Selected Target", test_target or "all"),
            ("Sandbox Isolation", "Enforced"),
            ("Safety Status", "Policy Compliant"),
        ],
    )
    cli_ctx.output.print_info(
        "Use `nex test --repo <REPO_UUID> --dispatch` to execute inside the isolated Docker Code Sandbox."
    )
