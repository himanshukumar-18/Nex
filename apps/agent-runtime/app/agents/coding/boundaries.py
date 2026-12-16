"""NEX Coding Agent — Tool & Permission Boundaries (Step 18.1).

Defines typed interfaces connecting future Coding Agent nodes to existing
NEX subsystems without duplicating or weakening existing security boundaries:
- Repository Intelligence & Hybrid RAG (`retrieve_repository_evidence`)
- MCP Tool System (`MCPToolRegistry`, `MCPPolicyEngine`, immutable `MCPPolicyContext`)
- Controlled Code Editing (workspace-confined validation; isolated patch application)
- Docker Code Sandbox (`SandboxRuntimeManager`)
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import httpx
from app.agents.coding.contracts import (
    ChangeValidationStatus,
    CodeChange,
    CodingTask,
    FileOperationResult,
    GeneratedCodeArtifact,
    PatchApprovalRecord,
    RepositoryContextRef,
    WorkspaceOperationAudit,
    WorkspaceOperationBatch,
    WorkspaceVerificationReport,
    validate_safe_relative_path,
)
from app.agents.coding.file_ops import (
    ControlledFileOperationsEngine,
    WorkspaceVerifier,
)
from app.agents.coding.workspace import (
    RepositoryWorkspaceManager,
    WorkspaceDescriptor,
    compute_workspace_inventory_hashes,
)
from app.agents.repo_intelligence.retriever import (
    RetrievalBundle,
    retrieve_repository_evidence,
)
from app.core.config import Settings
from app.core.config import settings as global_settings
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


logger = logging.getLogger("agent_runtime.agents.coding.boundaries")


class ControlledCodeEditBoundary:
    """Authoritative controlled repository write boundary (Steps 18.1 – 18.5).

    Routes all file modifications through `RepositoryWorkspaceManager`,
    `PatchApprovalValidator`, `ControlledFileOperationsEngine`, and `WorkspaceVerifier`.
    """

    def __init__(
        self,
        *,
        workspace_manager: RepositoryWorkspaceManager | None = None,
        operations_engine: ControlledFileOperationsEngine | None = None,
        verifier: WorkspaceVerifier | None = None,
        cfg: Settings | None = None,
        backend_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._cfg = cfg or global_settings
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager(
            cfg=self._cfg,
            backend_transport=backend_transport,
        )
        self._engine = operations_engine or ControlledFileOperationsEngine()
        self._verifier = verifier or WorkspaceVerifier()
        self._backend_transport = backend_transport

    def validate_change(self, change: CodeChange) -> CodeChange:
        validate_safe_relative_path(
            change.file_path,
            allow_empty=False,
            reject_sensitive=True,
        )
        return change.model_copy(
            update={"validation_status": ChangeValidationStatus.VALIDATED}
        )

    async def apply_operation_batch(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        artifact: GeneratedCodeArtifact,
        approval: PatchApprovalRecord,
        batch_id: str,
        expected_base_revision: str = "",
        consumed_approval_ids: list[str] | None = None,
        prior_results_by_idempotency: dict[str, FileOperationResult] | None = None,
        rollback_on_failure: bool = True,
        cancellation_check: Callable[[], bool] | None = None,
        correlation_id: str = "",
    ) -> tuple[
        WorkspaceDescriptor,
        WorkspaceOperationBatch,
        list[WorkspaceOperationAudit],
        WorkspaceVerificationReport | None,
        list[str],
    ]:
        """Authorize, lock, validate, apply approved patch batch, and verify workspace."""
        batch = self._engine.build_operation_batch(
            batch_id=batch_id,
            task=task,
            artifact=artifact,
            approval=approval,
        )
        async with self._workspace_manager.acquire_session(
            task=task,
            actor_user_id=actor_user_id,
            expected_base_revision=expected_base_revision,
            correlation_id=correlation_id,
        ) as descriptor:
            pre_inventory = compute_workspace_inventory_hashes(descriptor.workspace_path)
            completed_batch, audits, errs = self._engine.execute_batch(
                batch=batch,
                workspace=descriptor,
                task=task,
                actor_user_id=actor_user_id,
                artifact=artifact,
                approval=approval,
                consumed_approval_ids=consumed_approval_ids,
                prior_results_by_idempotency=prior_results_by_idempotency,
                rollback_on_failure=rollback_on_failure,
                cancellation_check=cancellation_check,
            )
            verification = self._verifier.verify(
                workspace=descriptor,
                batch=completed_batch,
                pre_inventory_hashes=pre_inventory,
            )
            return descriptor, completed_batch, audits, verification, errs

    async def persist_operation_audits(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        audits: list[WorkspaceOperationAudit],
        correlation_id: str = "",
    ) -> bool:
        """Forward sanitized operation audit records to Django internal audit endpoint."""
        if not audits:
            return True
        headers = {
            "X-Internal-Service-Key": self._cfg.internal_service_secret,
            "Accept": "application/json",
        }
        if correlation_id:
            headers["X-Correlation-ID"] = correlation_id[:64]
        payload = {
            "user_id": actor_user_id,
            "repository_id": task.repository_id,
            "agent_run_id": task.agent_run_id,
            "correlation_id": correlation_id[:64],
            "operations": [
                {
                    "operation_id": a.operation_id,
                    "task_id": a.task_id,
                    "file_path": a.file_path,
                    "operation": a.operation.value,
                    "approval_status": a.approval_status.value,
                    "approval_ref": a.approval_ref,
                    "patch_ref": a.patch_ref,
                    "patch_hash": a.patch_hash,
                    "previous_hash": a.previous_hash,
                    "resulting_hash": a.resulting_hash,
                    "status": a.status.value,
                    "error_code": a.error_code,
                    "error_summary": a.error_summary,
                }
                for a in audits
            ],
        }
        try:
            async with httpx.AsyncClient(
                base_url=self._cfg.backend_url,
                timeout=self._cfg.backend_timeout_seconds,
                transport=self._backend_transport,
            ) as client:
                resp = await client.post(
                    "/api/v1/internal/repositories/workspace/operations/audit/",
                    json=payload,
                    headers=headers,
                )
            return resp.status_code < 400
        except Exception as exc:
            logger.warning("Non-fatal coding audit persistence failure: %s", type(exc).__name__)
            return False

    async def apply_changes(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        artifact: GeneratedCodeArtifact,
        approval: PatchApprovalRecord,
        batch_id: str = "batch-default",
    ) -> list[CodeChange]:
        """Controlled edit boundary delegating directly to apply_operation_batch."""
        _, completed_batch, _, _, _ = await self.apply_operation_batch(
            task=task,
            actor_user_id=actor_user_id,
            artifact=artifact,
            approval=approval,
            batch_id=batch_id,
        )
        return [
            CodeChange(
                file_path=r.file_path,
                operation=r.operation,
                change_summary=f"Status: {r.status.value}",
                validation_status=(
                    ChangeValidationStatus.APPLIED
                    if r.status.value == "applied"
                    else ChangeValidationStatus.REJECTED
                ),
            )
            for r in completed_batch.results
        ]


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
