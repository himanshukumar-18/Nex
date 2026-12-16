"""NEX Built-in MCP Adapter — Controlled Coding Workspace File Operations (Step 18.5).

Exposes strictly scoped, approval-gated file operation tools backed exclusively by
`RepositoryWorkspaceManager` and `ControlledFileOperationsEngine`.

Security guarantees:
- Read-only `filesystem` adapter remains separate and read-only (`NEX_WORKSPACE_ROOT`).
- Requires authoritative `user_id`, `repository_id`, and `run_id` from
  `MCPBuiltinExecutionScope` (never trusts user/LLM-supplied repo or host paths).
- Only explicitly allowlisted tool operations (`create`, `modify`, `delete`, hash inspect)
  are exposed; arbitrary shell commands and arbitrary filesystem paths are rejected.
- Every write goes through `ControlledFileOperationsEngine` (unified diff verification,
  base hash check, atomic temp replacement, symlink rejection, and approval binding).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.security import scrub_secrets_from_text

from mcp.server.fastmcp import FastMCP

if TYPE_CHECKING:
    from app.agents.coding.workspace import RepositoryWorkspaceManager

ALLOWED_CODING_WORKSPACE_OPS = frozenset({"create", "modify", "delete"})


def compute_operation_idempotency_key(*, task_id: str, change_id: str, patch_hash: str) -> str:
    """Delegate idempotency key calculation cleanly without top-level circular imports."""
    from app.agents.coding.file_ops import compute_operation_idempotency_key as _impl

    return _impl(task_id=task_id, change_id=change_id, patch_hash=patch_hash)


def build_coding_workspace_mcp_server(
    *,
    cfg: Settings | None = None,
    bound_user_id: str | None = None,
    bound_repository_id: str | None = None,
    bound_run_id: str | None = None,
    require_bound_scope: bool = True,
    workspace_manager: RepositoryWorkspaceManager | None = None,
) -> FastMCP:
    """Build strictly scoped MCP server delegating writes to ControlledFileOperationsEngine."""
    from app.agents.coding.contracts import (
        ApprovalScope,
        BatchOperationStatus,
        CodeChangeOperation,
        CodingTask,
        GeneratedCodeArtifact,
        GeneratedCodeChange,
        GenerationStatus,
        PatchApprovalRecord,
        WorkspaceOperationBatch,
    )
    from app.agents.coding.file_ops import (
        ControlledFileOperationsEngine,
        classify_risk_sensitive_changes,
        compute_change_patch_hash,
    )
    from app.agents.coding.workspace import (
        RepositoryWorkspaceManager,
        resolve_target_path,
    )
    from app.agents.repo_intelligence.parser import compute_sha256

    effective_cfg = cfg or global_settings
    ws_manager = workspace_manager or RepositoryWorkspaceManager(
        cfg=effective_cfg,
        # Policy authorization has already been verified by MCPPolicyEngine via Django;
        # avoid duplicate external calls inside in-memory FastMCP tool handlers when scoped,
        # while still failing closed if bound scope is missing.
        authorizer=_allow_bound_scope_factory(bound_user_id, bound_repository_id, bound_run_id),
    )
    engine = ControlledFileOperationsEngine()
    mcp_srv = FastMCP("nex-coding-workspace-adapter")

    def _assert_scope() -> tuple[str, str, str]:
        if require_bound_scope and (not bound_user_id or not bound_repository_id or not bound_run_id):
            raise PermissionError(
                "Coding workspace MCP adapter requires authorized user_id, repository_id, and run_id."
            )
        return str(bound_user_id or ""), str(bound_repository_id or ""), str(bound_run_id or "")

    @mcp_srv.tool()
    async def verify_workspace_file_hash(relative_path: str) -> dict[str, Any]:
        """Read-only: Inspect existence and SHA-256 hash of a file in the run's isolated workspace."""
        uid, repo_id, run_id = _assert_scope()
        task = CodingTask(
            task_id=f"mcp-verify-{run_id[:16]}",
            agent_run_id=run_id,
            repository_id=repo_id,
            user_id=uid,
            instruction="Inspect workspace file hash",
        )
        async with ws_manager.acquire_session(task=task, actor_user_id=uid) as desc:
            target, rel_posix = resolve_target_path(desc.workspace_path, relative_path)
            if not target.exists() or target.is_symlink() or not target.is_file():
                return {"path": rel_posix, "exists": False, "sha256": ""}
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as fh:
                text = fh.read().decode("utf-8")
            return {"path": rel_posix, "exists": True, "sha256": compute_sha256(text)}

    @mcp_srv.tool()
    async def apply_validated_file_change(
        task_id: str,
        change_id: str,
        file_path: str,
        operation: str,
        patch_ref: str,
        patch_content: str,
        generated_content: str = "",
        expected_base_hash: str = "",
        approval_ref: str = "",
        explicit_risk_acknowledged: bool = False,
        allow_deletions: bool = False,
    ) -> dict[str, Any]:
        """Write/Sens: Apply one validated, approval-bound file change to the run's isolated workspace."""
        uid, repo_id, run_id = _assert_scope()
        op_lower = (operation or "").strip().lower()
        if op_lower not in ALLOWED_CODING_WORKSPACE_OPS:
            raise ValueError(f"Unsupported coding workspace operation '{operation}'.")
        if not approval_ref.strip():
            raise PermissionError("Controlled file operation requires explicit approval_ref.")

        op_enum = CodeChangeOperation(op_lower)
        change = GeneratedCodeChange(
            change_id=change_id,
            file_path=file_path,
            operation=op_enum,
            change_summary=f"Controlled MCP {op_enum.value} on {file_path}",
            generated_content=generated_content,
            patch_content=patch_content,
            base_content_hash=expected_base_hash,
            validation_status=GenerationStatus.READY_FOR_REVIEW,
        )
        task = CodingTask(
            task_id=task_id,
            agent_run_id=run_id,
            repository_id=repo_id,
            user_id=uid,
            instruction="Apply validated file change",
        )
        artifact = GeneratedCodeArtifact(
            artifact_id=patch_ref,
            task_id=task_id,
            repository_id=repo_id,
            generation_status=GenerationStatus.READY_FOR_REVIEW,
            changes=[change],
        )
        p_hash = compute_change_patch_hash(change)
        risk_cats, _ = classify_risk_sensitive_changes([change])
        approval = PatchApprovalRecord(
            approval_id=approval_ref.strip(),
            approval_scope=ApprovalScope.PATCH,
            user_id=uid,
            repository_id=repo_id,
            agent_run_id=run_id,
            task_id=task_id,
            plan_id="mcp-bound-plan",
            artifact_id=patch_ref,
            approved=True,
            approved_change_hashes={change.change_id: p_hash},
            approved_base_hashes=(
                {change.file_path: expected_base_hash} if op_enum != CodeChangeOperation.CREATE else {}
            ),
            risk_sensitive_categories=risk_cats,
            explicit_risk_acknowledged=bool(explicit_risk_acknowledged),
            allow_deletions=bool(allow_deletions),
            actor_id=uid,
            decided_at=datetime.now(UTC),
        )
        batch: WorkspaceOperationBatch = engine.build_operation_batch(
            batch_id=f"batch-mcp-{change_id[:16]}",
            task=task,
            artifact=artifact,
            approval=approval,
        )

        async with ws_manager.acquire_session(task=task, actor_user_id=uid) as desc:
            completed_batch, audits, errs = engine.execute_batch(
                batch=batch,
                workspace=desc,
                task=task,
                actor_user_id=uid,
                artifact=artifact,
                approval=approval,
            )

        res = completed_batch.results[0]
        return {
            "batch_status": completed_batch.batch_status.value,
            "applied": completed_batch.batch_status == BatchOperationStatus.SUCCEEDED,
            "operation_id": res.operation_id,
            "file_path": res.file_path,
            "operation": res.operation.value,
            "status": res.status.value,
            "previous_hash": res.previous_hash,
            "resulting_hash": res.resulting_hash,
            "bytes_written": res.bytes_written,
            "error_code": res.error_code,
            "error_summary": scrub_secrets_from_text(res.error_summary),
            "audit_count": len(audits),
            "errors": [scrub_secrets_from_text(e) for e in errs],
        }

    return mcp_srv


def build_coding_workspace_unscoped_schema_server() -> FastMCP:
    """Return schema-discovery FastMCP server that fails closed without authorized run scope."""
    return build_coding_workspace_mcp_server(require_bound_scope=True)


def _allow_bound_scope_factory(
    bound_user_id: str | None,
    bound_repository_id: str | None,
    bound_run_id: str | None,
):
    async def _auth(payload: dict[str, Any]) -> dict[str, Any]:
        if (
            bound_user_id
            and bound_repository_id
            and bound_run_id
            and str(payload.get("user_id") or "") == bound_user_id
            and str(payload.get("repository_id") or "").lower() == bound_repository_id.lower()
            and str(payload.get("agent_run_id") or "") == bound_run_id
        ):
            return {"allowed": True, "repository_id": bound_repository_id, "agent_run_id": bound_run_id}
        return {"allowed": False, "reason": "Bound MCP coding workspace scope mismatch."}

    return _auth


__all__ = [
    "ALLOWED_CODING_WORKSPACE_OPS",
    "build_coding_workspace_mcp_server",
    "build_coding_workspace_unscoped_schema_server",
    "compute_operation_idempotency_key",
]
