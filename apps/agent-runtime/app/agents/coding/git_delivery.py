"""NEX Coding Agent — Controlled Git Delivery Boundary & Approval Validator (Step 18.7).

Enforces strict `ApprovalScope.DELIVERY` validation (never allowing PLAN or
PATCH approvals to authorize Git delivery) and executes allowlisted, idempotent
Git operations exclusively through Django's internal GitHubDeliveryService.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import stat
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from app.agents.coding.contracts import (
    ApprovalScope,
    CodeChangeOperation,
    CodingTask,
    DeliveryAction,
    DeliveryApprovalRecord,
    DeliveryMode,
    DeveloperReviewPackage,
    GitConflictReport,
    GitOperationRecord,
    ReviewDiffFile,
)
from app.agents.coding.workspace import (
    RepositoryWorkspaceManager,
    _is_excluded_source_file,
    resolve_target_path,
)
from app.agents.repo_intelligence.parser import compute_sha256
from app.core.config import Settings
from app.core.config import settings as global_settings
from app.core.exceptions import NexRuntimeError
from app.mcp.security import scrub_secrets_from_text

logger = logging.getLogger("agent_runtime.agents.coding.git_delivery")

_BRANCH_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{1,118}[a-zA-Z0-9]$")
_PROTECTED_BRANCHES: frozenset[str] = frozenset(
    {"main", "master", "develop", "dev", "prod", "production", "staging"}
)

GitDeliveryExecutor = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class DeliveryApprovalValidationError(NexRuntimeError):
    """Raised when a delivery approval record violates scope, identity, digest, or TTL."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message=message, code=code, status_code=403)


class GitDeliveryBoundaryError(NexRuntimeError):
    """Raised when a controlled Git delivery operation fails or detects a conflict."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 409,
        conflict: GitConflictReport | None = None,
    ) -> None:
        self.conflict = conflict
        super().__init__(message=message, code=code, status_code=status_code)


def validate_delivery_branch_name(branch_name: str) -> str:
    """Validate delivery branch name and block protected branches."""
    clean = (branch_name or "").strip()
    if (
        not clean
        or not _BRANCH_NAME_RE.fullmatch(clean)
        or ".." in clean
        or "//" in clean
        or "@{" in clean
        or clean.endswith(".lock")
    ):
        raise DeliveryApprovalValidationError(
            "DELIVERY_INVALID_BRANCH_NAME",
            f"Invalid Git delivery branch name '{clean}'.",
        )
    lower = clean.lower()
    if lower in _PROTECTED_BRANCHES or lower.startswith(("release/", "hotfix/prod")):
        raise DeliveryApprovalValidationError(
            "DELIVERY_PROTECTED_BRANCH",
            f"Delivery operations are forbidden on protected branch '{clean}'.",
        )
    return clean


def required_actions_for_mode(mode: DeliveryMode) -> list[DeliveryAction]:
    """Return exact allowlisted DeliveryActions authorized by a DeliveryMode."""
    if mode == DeliveryMode.REVIEW_ONLY:
        return []
    if mode == DeliveryMode.COMMIT_ONLY:
        return [
            DeliveryAction.CREATE_BRANCH,
            DeliveryAction.STAGE_CHANGES,
            DeliveryAction.CREATE_COMMIT,
        ]
    return [
        DeliveryAction.CREATE_BRANCH,
        DeliveryAction.STAGE_CHANGES,
        DeliveryAction.CREATE_COMMIT,
        DeliveryAction.PUSH_BRANCH,
        DeliveryAction.CREATE_PULL_REQUEST,
    ]


class DeliveryApprovalValidator:
    """Validates DeliveryApprovalRecord against user, repo, run, review digest, and action."""

    def validate(
        self,
        *,
        approval: DeliveryApprovalRecord,
        task: CodingTask,
        actor_user_id: str | None,
        review_package: DeveloperReviewPackage,
        consumed_approval_ids: list[str] | None = None,
        required_action: DeliveryAction | None = None,
    ) -> None:
        if approval.approval_scope != ApprovalScope.DELIVERY:
            raise DeliveryApprovalValidationError(
                "DELIVERY_APPROVAL_WRONG_SCOPE",
                "Only DELIVERY-scoped approvals may authorize Git operations.",
            )
        if not approval.approved or approval.revoked:
            raise DeliveryApprovalValidationError(
                "DELIVERY_APPROVAL_REVOKED",
                "Git delivery approval is revoked or not approved.",
            )
        if consumed_approval_ids and approval.approval_id in consumed_approval_ids:
            raise DeliveryApprovalValidationError(
                "DELIVERY_APPROVAL_ALREADY_CONSUMED",
                "Git delivery approval ID was already consumed.",
            )
        if approval.expires_at is not None:
            exp = (
                approval.expires_at.replace(tzinfo=UTC)
                if approval.expires_at.tzinfo is None
                else approval.expires_at.astimezone(UTC)
            )
            if datetime.now(UTC) >= exp:
                raise DeliveryApprovalValidationError(
                    "DELIVERY_APPROVAL_EXPIRED",
                    "Git delivery approval has expired; re-approve current review revision.",
                )

        clean_actor = (actor_user_id or "").strip()
        if not clean_actor or clean_actor != task.user_id or approval.user_id != task.user_id:
            raise DeliveryApprovalValidationError(
                "DELIVERY_USER_MISMATCH",
                "Git delivery approval user does not match authorized task owner.",
            )
        if approval.repository_id.lower() != task.repository_id.lower():
            raise DeliveryApprovalValidationError(
                "DELIVERY_REPOSITORY_MISMATCH",
                "Git delivery approval repository_id does not match CodingTask.",
            )
        if approval.agent_run_id != task.agent_run_id or approval.task_id != task.task_id:
            raise DeliveryApprovalValidationError(
                "DELIVERY_RUN_MISMATCH",
                "Git delivery approval does not match active AgentRun or CodingTask.",
            )
        if (
            approval.review_id != review_package.review_id
            or approval.review_revision != review_package.revision_number
        ):
            raise DeliveryApprovalValidationError(
                "DELIVERY_STALE_REVIEW_REVISION",
                "Git delivery approval targets a stale or mismatched review revision.",
            )
        if approval.review_digest != review_package.review_digest:
            raise DeliveryApprovalValidationError(
                "DELIVERY_REVIEW_DIGEST_MISMATCH",
                "Workspace diff digest changed after review approval; fresh approval is required.",
            )
        if (
            approval.expected_base_sha
            and review_package.base_commit_sha
            and approval.expected_base_sha.lower() != review_package.base_commit_sha.lower()
        ):
            raise DeliveryApprovalValidationError(
                "DELIVERY_BASE_SHA_MISMATCH",
                "Base commit SHA changed since delivery approval.",
            )
        validate_delivery_branch_name(approval.branch_name)
        if not approval.commit_message.strip() or "\x00" in approval.commit_message:
            raise DeliveryApprovalValidationError(
                "DELIVERY_INVALID_COMMIT_MESSAGE",
                "Commit message must be non-empty and free of NUL bytes.",
            )
        if required_action is not None and required_action not in approval.approved_actions:
            raise DeliveryApprovalValidationError(
                "DELIVERY_ACTION_NOT_APPROVED",
                f"Git action '{required_action.value}' is not authorized by this delivery approval.",
            )


def _compute_operation_idempotency_key(
    *,
    agent_run_id: str,
    review_revision: int,
    review_digest: str,
    action: DeliveryAction,
    branch_name: str,
) -> str:
    raw = f"{agent_run_id}:{review_revision}:{review_digest}:{action.value}:{branch_name}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class GitDeliveryBoundary:
    """Controlled Git delivery client delegating remote Git operations to Django backend."""

    def __init__(
        self,
        *,
        cfg: Settings | None = None,
        workspace_manager: RepositoryWorkspaceManager | None = None,
        executor: GitDeliveryExecutor | None = None,
        backend_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._cfg = cfg or global_settings
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager(cfg=self._cfg)
        self._executor = executor
        self._backend_transport = backend_transport

    def _collect_verified_stage_files(
        self,
        *,
        workspace_path: Any,
        changed_files: list[ReviewDiffFile],
    ) -> list[dict[str, Any]]:
        """Read and verify hashes of ONLY the approved review files inside the coding workspace."""
        staged: list[dict[str, Any]] = []
        for df in changed_files:
            if _is_excluded_source_file(df.file_path.rsplit("/", 1)[-1]):
                raise GitDeliveryBoundaryError(
                    "SENSITIVE_PATH_FORBIDDEN",
                    f"Refusing to stage sensitive file '{df.file_path}'.",
                    status_code=403,
                )
            if df.operation == CodeChangeOperation.DELETE:
                staged.append({"file_path": df.file_path, "operation": "delete"})
                continue

            target, rel_posix = resolve_target_path(workspace_path, df.file_path)
            if not target.exists() or target.is_symlink() or not target.is_file():
                raise GitDeliveryBoundaryError(
                    "STAGED_FILE_MISSING",
                    f"Approved file '{rel_posix}' is missing or unsafe in coding workspace.",
                    conflict=GitConflictReport(
                        conflict_type="file_missing_after_review",
                        message=f"File '{rel_posix}' is missing from workspace.",
                        conflicting_files=[rel_posix],
                    ),
                )
            st = target.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise GitDeliveryBoundaryError("STAGED_FILE_UNSAFE", f"File '{rel_posix}' is not a regular file.")
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as fh:
                raw_bytes = fh.read()

            if df.is_binary:
                actual_hash = hashlib.sha256(raw_bytes).hexdigest()
            else:
                try:
                    actual_hash = compute_sha256(raw_bytes.decode("utf-8"))
                except UnicodeDecodeError:
                    actual_hash = hashlib.sha256(raw_bytes).hexdigest()

            if df.resulting_hash and actual_hash != df.resulting_hash:
                raise GitDeliveryBoundaryError(
                    "STAGED_HASH_MISMATCH",
                    f"Workspace file '{rel_posix}' changed after review approval.",
                    conflict=GitConflictReport(
                        conflict_type="file_changed_after_review",
                        message=f"File '{rel_posix}' hash mismatch against review revision.",
                        conflicting_files=[rel_posix],
                    ),
                )

            staged.append(
                {
                    "file_path": rel_posix,
                    "operation": df.operation.value,
                    "is_binary": df.is_binary,
                    "expected_hash": hashlib.sha256(raw_bytes).hexdigest(),
                    "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                }
            )
        return staged

    async def execute_action(
        self,
        *,
        task: CodingTask,
        actor_user_id: str,
        approval: DeliveryApprovalRecord,
        review_package: DeveloperReviewPackage,
        action: DeliveryAction,
        consumed_approval_ids: list[str] | None = None,
        prior_operations: list[GitOperationRecord] | None = None,
        extra_payload: dict[str, Any] | None = None,
        correlation_id: str = "",
    ) -> GitOperationRecord:
        """Validate approval, enforce idempotency, and invoke Django GitHubDeliveryService."""
        DeliveryApprovalValidator().validate(
            approval=approval,
            task=task,
            actor_user_id=actor_user_id,
            review_package=review_package,
            consumed_approval_ids=consumed_approval_ids,
            required_action=action,
        )

        idem_key = _compute_operation_idempotency_key(
            agent_run_id=task.agent_run_id,
            review_revision=review_package.revision_number,
            review_digest=review_package.review_digest,
            action=action,
            branch_name=approval.branch_name,
        )
        for existing in prior_operations or []:
            if existing.idempotency_key == idem_key and existing.status == "succeeded":
                return existing

        payload: dict[str, Any] = {
            "user_id": actor_user_id,
            "repository_id": task.repository_id,
            "agent_run_id": task.agent_run_id,
            "action": action.value,
            "idempotency_key": idem_key,
            "branch_name": approval.branch_name,
            "expected_base_sha": approval.expected_base_sha or review_package.base_commit_sha,
            "commit_message": approval.commit_message,
            "pr_title": approval.pr_title or approval.commit_message.splitlines()[0][:120],
            "pr_body": approval.pr_body,
            "correlation_id": correlation_id[:64],
            **(extra_payload or {}),
        }

        if action == DeliveryAction.STAGE_CHANGES:
            desc = await self._workspace_manager.verify_existing_run_workspace(
                task=task,
                actor_user_id=actor_user_id,
                expected_base_revision=task.commit_sha or "",
                correlation_id=correlation_id,
            )
            payload["files"] = self._collect_verified_stage_files(
                workspace_path=desc.workspace_path,
                changed_files=review_package.changed_files,
            )

        if self._executor is not None:
            raw_resp = await self._executor(payload)
        else:
            headers = {
                "X-Internal-Service-Key": self._cfg.internal_service_secret,
                "Accept": "application/json",
            }
            if correlation_id:
                headers["X-Correlation-ID"] = correlation_id[:64]
            try:
                async with httpx.AsyncClient(
                    base_url=self._cfg.backend_url,
                    timeout=25.0,
                    transport=self._backend_transport,
                ) as client:
                    resp = await client.post(
                        "/api/v1/internal/repositories/git-delivery/",
                        json=payload,
                        headers=headers,
                    )
            except httpx.RequestError as exc:
                raise GitDeliveryBoundaryError(
                    "GIT_DELIVERY_BACKEND_UNREACHABLE",
                    f"Backend Git delivery service unreachable: {scrub_secrets_from_text(str(exc))[:300]}",
                    status_code=503,
                ) from exc

            raw_resp = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                conflict_raw = raw_resp.get("conflict") if isinstance(raw_resp, dict) else None
                conflict_obj = (
                    GitConflictReport.model_validate(conflict_raw)
                    if isinstance(conflict_raw, dict)
                    else None
                )
                raise GitDeliveryBoundaryError(
                    str(raw_resp.get("error") or "GIT_DELIVERY_FAILED"),
                    scrub_secrets_from_text(str(raw_resp.get("message") or f"HTTP {resp.status_code}"))[:500],
                    status_code=resp.status_code,
                    conflict=conflict_obj,
                )

        return GitOperationRecord(
            operation_id=f"gitop-{uuid.uuid4().hex[:10]}",
            idempotency_key=idem_key,
            action=action,
            status=str(raw_resp.get("status") or "succeeded"),
            branch_name=str(raw_resp.get("branch_name") or approval.branch_name),
            base_sha=str(raw_resp.get("base_sha") or payload.get("expected_base_sha") or ""),
            tree_sha=str(raw_resp.get("tree_sha") or payload.get("base_tree_sha") or ""),
            commit_sha=str(raw_resp.get("commit_sha") or payload.get("commit_sha") or ""),
            pr_number=raw_resp.get("pr_number"),
            pr_url=str(raw_resp.get("pr_url") or ""),
            detail=scrub_secrets_from_text(str(raw_resp.get("detail") or f"{action.value} completed"))[:400],
        )
