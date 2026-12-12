"""NEX Agent Runtime — Isolated Sandbox Test Workflow (Step 17).

Executes real repository tests inside a disposable, hardened Docker container
via SandboxRuntimeManager (never inside agent-runtime or backend containers).
"""

from __future__ import annotations

import logging
from typing import Any, ClassVar, cast

from app.agents.checkpointer import checkpointer_manager
from app.agents.execution import LangGraphWorkflow
from app.agents.graph_factory import ConditionalEdge, SimpleEdge, graph_factory
from app.agents.nodes import BaseNode, CancellationCheckNode, check_cancelled
from app.agents.state import AgentState
from app.core.config import settings
from app.mcp.workspace import (
    MCPWorkspaceError,
    resolve_authorized_repository_workspace,
    resolve_explicit_workspace_within_root,
)
from app.sandbox.contracts import (
    CommandProfile,
    RuntimeProfile,
    SandboxStatus,
    WorkspaceMode,
)
from app.sandbox.exceptions import SandboxRuntimeError
from app.sandbox.manager import sandbox_runtime_manager
from langgraph.graph import END, START
from langgraph.graph.state import CompiledStateGraph

logger = logging.getLogger("agent_runtime.agents.test_workflow")


def _route_after_cancel(state: AgentState) -> str:
    if state.get("is_cancelled") or state.get("error"):
        return cast(str, END)
    return "detect_test_suite"


class DetectTestSuiteNode(BaseNode):
    """Detect language/test stack strictly inside the authorized read-only workspace."""

    name: ClassVar[str] = "detect_test_suite"
    stage: ClassVar[str] = "discovery"
    title: ClassVar[str] = "Detect Test Suite"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        metadata = dict(state.get("metadata", {}))
        cfg = dict(metadata.get("config") or {})
        repo_id = str(state.get("repository_id") or "").strip()
        target_path = str(state.get("target_path") or "").strip()

        if not repo_id:
            return {
                "error": {
                    "code": "SANDBOX_REPOSITORY_REQUIRED",
                    "message": "Sandboxed test workflow requires an authorized repository_id.",
                }
            }

        try:
            repo_dir = resolve_authorized_repository_workspace(
                repo_id,
                cfg=settings,
            )
            if target_path:
                scan_dir = resolve_explicit_workspace_within_root(
                    f"{repo_id}/{target_path}",
                    cfg=settings,
                )
            else:
                scan_dir = repo_dir
        except MCPWorkspaceError as exc:
            return {
                "error": {
                    "code": "SANDBOX_WORKSPACE_INVALID",
                    "message": exc.message,
                }
            }

        # Honor explicit safe profile overrides in run config if valid
        requested_runtime = str(cfg.get("runtime_profile") or "").strip().lower()
        requested_cmd = str(cfg.get("command_profile") or "").strip().lower()

        if requested_runtime and requested_cmd:
            try:
                runtime_profile = RuntimeProfile(requested_runtime).value
                command_profile = CommandProfile(requested_cmd).value
            except ValueError as exc:
                return {
                    "error": {
                        "code": "SANDBOX_UNSUPPORTED_PROFILE",
                        "message": f"Unsupported test profile configuration: {exc}",
                    }
                }
        else:
            has_pkg_json = (scan_dir / "package.json").is_file()
            has_pytest = any(
                (scan_dir / name).exists()
                for name in ("pyproject.toml", "pytest.ini", "requirements.txt", "setup.py")
            )
            has_py_tests = any(scan_dir.glob("**/test_*.py")) or any(
                scan_dir.glob("**/*_test.py")
            )
            if has_pytest or has_py_tests or not has_pkg_json:
                runtime_profile = RuntimeProfile.PYTHON.value
                command_profile = CommandProfile.PYTEST.value
            else:
                pkg_text = (scan_dir / "package.json").read_text(
                    encoding="utf-8", errors="ignore"
                )
                if "vitest" in pkg_text:
                    runtime_profile = RuntimeProfile.NODE.value
                    command_profile = CommandProfile.VITEST.value
                else:
                    runtime_profile = RuntimeProfile.NODE.value
                    command_profile = CommandProfile.NODE_TEST.value

        metadata["sandbox_plan"] = {
            "runtime_profile": runtime_profile,
            "command_profile": command_profile,
            "workspace_mode": WorkspaceMode.READ_ONLY.value,
            "extra_args": [
                str(a) for a in (cfg.get("extra_args") or []) if isinstance(a, str)
            ][:16],
        }
        return {"metadata": metadata}


class ExecuteInSandboxNode(BaseNode):
    """Execute tests inside an isolated ephemeral container via sandbox_runtime_manager."""

    name: ClassVar[str] = "execute_in_sandbox"
    stage: ClassVar[str] = "execution"
    title: ClassVar[str] = "Execute Tests in Docker Sandbox"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error"):
            return {}

        metadata = dict(state.get("metadata", {}))
        cfg = dict(metadata.get("config") or {})
        plan = dict(metadata.get("sandbox_plan") or {})
        user_id = str(state.get("user_id") or "").strip()
        repo_id = str(state.get("repository_id") or "").strip()
        run_id = str(state.get("run_id") or "").strip()

        if not user_id:
            return {
                "error": {
                    "code": "SANDBOX_USER_REQUIRED",
                    "message": "Authenticated user context missing for sandbox execution.",
                }
            }

        timeout_override = cfg.get("timeout_seconds")
        timeout_seconds = int(timeout_override) if isinstance(timeout_override, (int, float)) else None

        try:
            outcome = await sandbox_runtime_manager.run(
                run_id=run_id,
                user_id=user_id,
                repository_id=repo_id,
                runtime_profile=RuntimeProfile(plan.get("runtime_profile", "python")),
                command_profile=CommandProfile(plan.get("command_profile", "pytest")),
                extra_args=list(plan.get("extra_args") or []),
                target_path=str(state.get("target_path") or ""),
                workspace_mode=WorkspaceMode.READ_ONLY,
                timeout_seconds=timeout_seconds,
                correlation_id=str(state.get("correlation_id") or ""),
            )
        except SandboxRuntimeError as exc:
            return {
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                }
            }

        metadata["sandbox_outcome"] = outcome.model_dump(mode="json")
        return {"metadata": metadata}


class SummarizeTestResultsNode(BaseNode):
    """Build structured final workflow report from sandbox execution outcome."""

    name: ClassVar[str] = "summarize_test_results"
    stage: ClassVar[str] = "reporting"
    title: ClassVar[str] = "Summarize Sandbox Verification"

    async def __call__(self, state: AgentState) -> dict[str, Any]:
        check_cancelled(state)
        if state.get("error"):
            return {}

        metadata = dict(state.get("metadata", {}))
        outcome = dict(metadata.get("sandbox_outcome") or {})
        status = str(outcome.get("status") or SandboxStatus.FAILED.value)

        report = {
            "report_type": "sandbox_test_report",
            "execution_id": outcome.get("execution_id", ""),
            "runtime_profile": outcome.get("runtime_profile", ""),
            "command_profile": outcome.get("command_profile", ""),
            "argv": outcome.get("argv", []),
            "image_ref": outcome.get("image_ref", ""),
            "status": status,
            "exit_code": outcome.get("exit_code"),
            "timed_out": bool(outcome.get("timed_out", False)),
            "oom_killed": bool(outcome.get("oom_killed", False)),
            "cleanup_status": outcome.get("cleanup_status", ""),
            "duration_ms": outcome.get("duration_ms"),
            "test_report": outcome.get("test_report"),
            "staged_files": outcome.get("staged_files", 0),
            "skipped_files": outcome.get("skipped_files", 0),
            "stdout_bytes": outcome.get("stdout_bytes", 0),
            "stderr_bytes": outcome.get("stderr_bytes", 0),
            "truncated_stdout": bool(outcome.get("truncated_stdout", False)),
            "truncated_stderr": bool(outcome.get("truncated_stderr", False)),
            "log_stream_error": outcome.get("log_stream_error", ""),
            "security_profile": outcome.get("security_profile", {}),
            "stdout_excerpt": (
                f"<untrusted_sandbox_output stream=\"stdout\">\n{outcome.get('stdout_excerpt', '')}\n</untrusted_sandbox_output>"
                if outcome.get("stdout_excerpt")
                else ""
            ),
            "stderr_excerpt": (
                f"<untrusted_sandbox_output stream=\"stderr\">\n{outcome.get('stderr_excerpt', '')}\n</untrusted_sandbox_output>"
                if outcome.get("stderr_excerpt")
                else ""
            ),
        }

        if status != SandboxStatus.SUCCEEDED.value:
            return {
                "result": report,
                "error": {
                    "code": str(outcome.get("error_code") or "SANDBOX_VERIFICATION_FAILED"),
                    "message": str(
                        outcome.get("error_message")
                        or f"Sandboxed test execution ended with status '{status}'."
                    ),
                },
            }

        return {"result": report}


class TestWorkflow(LangGraphWorkflow):
    """LangGraph workflow executing `nex test` cleanly inside an isolated Docker sandbox."""

    def __init__(self, checkpointer: Any | None = None) -> None:
        self._checkpointer = checkpointer or checkpointer_manager.get()
        nodes = [
            CancellationCheckNode(),
            DetectTestSuiteNode(),
            ExecuteInSandboxNode(),
            SummarizeTestResultsNode(),
        ]
        edges: list[SimpleEdge | ConditionalEdge] = [
            (START, "cancellation_check"),
            (
                "cancellation_check",
                _route_after_cancel,
                {"detect_test_suite": "detect_test_suite", END: END},
            ),
            ("detect_test_suite", "execute_in_sandbox"),
            ("execute_in_sandbox", "summarize_test_results"),
            ("summarize_test_results", END),
        ]
        self._compiled_graph = graph_factory.build_and_compile(
            nodes=nodes,
            edges=edges,
            checkpointer=self._checkpointer,
        )
        logger.info("TestWorkflow initialized with %d nodes", len(nodes))

    @property
    def graph(self) -> CompiledStateGraph:
        return self._compiled_graph
