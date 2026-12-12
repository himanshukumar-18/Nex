"""NEX Coding Agent — Tool & Permission Boundaries (Step 18.1).

Defines typed interfaces connecting future Coding Agent nodes to existing
NEX subsystems without duplicating or weakening existing security boundaries:
- Repository Intelligence & Hybrid RAG (`retrieve_repository_evidence`)
- MCP Tool System (`MCPToolRegistry`, `MCPPolicyEngine`, immutable `MCPPolicyContext`)
- Controlled Code Editing (workspace-confined validation; isolated patch application)
- Docker Code Sandbox (`SandboxRuntimeManager`)
"""

from __future__ import annotations

from typing import Any

from app.agents.coding.contracts import (
    ChangeValidationStatus,
    CodeChange,
    CodingTask,
    RepositoryContextRef,
    validate_safe_relative_path,
)
from app.agents.repo_intelligence.retriever import (
    RetrievalBundle,
    retrieve_repository_evidence,
)
from app.mcp.contracts import MCPPolicyContext, MCPToolCallRequest, MCPToolCallResult
from app.mcp.policy import MCPPolicyEngine, mcp_policy_engine
from app.sandbox.contracts import (
    CommandProfile,
    RuntimeProfile,
    SandboxOutcome,
    WorkspaceMode,
)
from app.sandbox.manager import SandboxRuntimeManager, sandbox_runtime_manager


class RepositoryIntelligenceBoundary:
    """Read-only repository context retrieval bound to authorized repository + run."""

    async def retrieve_context(
        self,
        *,
        task: CodingTask,
        query: str,
        limit: int = 8,
    ) -> tuple[list[RepositoryContextRef], bool, str | None]:
        bundle: RetrievalBundle = await retrieve_repository_evidence(
            repository_id=task.repository_id,
            query=query,
            run_id=task.agent_run_id,
            limit=limit,
        )
        refs = [
            RepositoryContextRef(
                repository_id=task.repository_id,
                file_path=item.file_path,
                symbol_name=item.qualified_name or item.name,
                start_line=max(1, item.start_line),
                end_line=max(1, item.end_line),
                retrieval_source=item.retrieval_source,
                score=float(item.score or 0.0),
            )
            for item in bundle.items
            if item.file_path
        ]
        degraded = bool(bundle.degraded or bundle.error)
        reason = bundle.degraded_reason or bundle.error
        return refs, degraded, reason


class MCPToolBoundary:
    """Delegates tool invocation strictly through MCPPolicyEngine with immutable run scope."""

    def __init__(self, policy_engine: MCPPolicyEngine | None = None) -> None:
        self._policy = policy_engine or mcp_policy_engine

    def build_policy_context(
        self,
        *,
        task: CodingTask,
        correlation_id: str = "",
    ) -> MCPPolicyContext:
        return MCPPolicyContext(
            user_id=task.user_id,
            repository_id=task.repository_id,
            run_id=task.agent_run_id,
            correlation_id=correlation_id,
        )

    async def invoke_tool(
        self,
        *,
        task: CodingTask,
        namespaced_tool_name: str,
        arguments: dict[str, Any],
        correlation_id: str = "",
    ) -> MCPToolCallResult:
        ctx = self.build_policy_context(task=task, correlation_id=correlation_id)
        req = MCPToolCallRequest(
            namespaced_name=namespaced_tool_name,
            arguments=arguments,
            policy_context=ctx,
        )
        return await self._policy.execute_tool(req)


class ControlledCodeEditBoundary:
    """Enforces workspace confinement and sensitive-file protection on CodeChange objects."""

    def validate_change(self, change: CodeChange) -> CodeChange:
        validate_safe_relative_path(
            change.file_path,
            allow_empty=False,
            reject_sensitive=True,
        )
        return change.model_copy(
            update={"validation_status": ChangeValidationStatus.VALIDATED}
        )

    async def apply_changes(
        self,
        *,
        task: CodingTask,
        changes: list[CodeChange],
    ) -> list[CodeChange]:
        """Future Step 18.2+ execution inside isolated writable sandbox workspace."""
        raise NotImplementedError(
            "Controlled code mutation is deferred to Step 18.2+ inside an isolated sandbox."
        )


class DockerSandboxBoundary:
    """Delegates all repository test/build execution strictly to SandboxRuntimeManager."""

    def __init__(self, manager: SandboxRuntimeManager | None = None) -> None:
        self._manager = manager or sandbox_runtime_manager

    async def run_verification(
        self,
        *,
        task: CodingTask,
        runtime_profile: RuntimeProfile = RuntimeProfile.PYTHON,
        command_profile: CommandProfile = CommandProfile.PYTEST,
        extra_args: list[str] | None = None,
        correlation_id: str = "",
    ) -> SandboxOutcome:
        return await self._manager.run(
            run_id=task.agent_run_id,
            user_id=task.user_id,
            repository_id=task.repository_id,
            runtime_profile=runtime_profile,
            command_profile=command_profile,
            extra_args=extra_args,
            target_path=task.target_path,
            workspace_mode=WorkspaceMode.READ_ONLY,
            correlation_id=correlation_id,
        )
