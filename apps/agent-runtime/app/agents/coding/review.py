"""NEX Coding Agent — Developer Review Engine & Diff Builder (Step 18.7).

Assembles an immutable, revision-numbered DeveloperReviewPackage directly from
the verified modified coding workspace, canonical base checkout, operation
audits, Step 18.6 verification results, and repair attempt history.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Any

from app.agents.coding.contracts import (
    CodeChangeOperation,
    CodingAgentState,
    CodingTask,
    DeveloperReviewPackage,
    FileOperationStatus,
    ReviewComment,
    ReviewDiffFile,
    ReviewStatus,
    RiskSensitiveCategory,
    validate_safe_relative_path,
)
from app.agents.coding.file_ops import classify_risk_sensitive_changes
from app.agents.coding.workspace import (
    RepositoryWorkspaceManager,
    _is_excluded_source_file,
    resolve_target_path,
)
from app.agents.repo_intelligence.parser import compute_sha256
from app.mcp.security import scrub_secrets_from_text

MAX_DIFF_LINES_PER_FILE = 400
MAX_DIFF_CHARS_PER_FILE = 24_000
MAX_TOTAL_DIFF_LINES = 2000
MAX_REVIEW_FILE_READ_BYTES = 512 * 1024

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _safe_read_file_bytes(path: Path, max_bytes: int = MAX_REVIEW_FILE_READ_BYTES) -> tuple[bytes | None, bool]:
    """Read regular non-symlink file bytes safely; returns (bytes_or_None, is_binary)."""
    if not path.exists() or path.is_symlink():
        return None, False
    try:
        st = path.lstat()
    except OSError:
        return None, False
    if not stat.S_ISREG(st.st_mode):
        return None, False
    if st.st_size > max_bytes:
        return None, True
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        return None, False
    if len(raw) > max_bytes or b"\x00" in raw:
        return raw[:max_bytes], True
    try:
        raw.decode("utf-8")
        return raw, False
    except UnicodeDecodeError:
        return raw, True


def _build_bounded_unified_diff(
    *,
    rel_path: str,
    before_text: str,
    after_text: str,
    operation: CodeChangeOperation,
    max_lines: int = MAX_DIFF_LINES_PER_FILE,
    max_chars: int = MAX_DIFF_CHARS_PER_FILE,
) -> tuple[str, int, int, int, bool]:
    """Build secret-scrubbed bounded unified diff and return (diff, adds, dels, total_lines, truncated)."""
    before_lines = before_text.splitlines(keepends=True) if before_text else []
    after_lines = after_text.splitlines(keepends=True) if after_text else []
    from_label = "/dev/null" if operation == CodeChangeOperation.CREATE else f"a/{rel_path}"
    to_label = "/dev/null" if operation == CodeChangeOperation.DELETE else f"b/{rel_path}"

    raw_lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=from_label,
            tofile=to_label,
            lineterm="\n",
        )
    )
    additions = sum(1 for ln in raw_lines if ln.startswith("+") and not ln.startswith("+++"))
    deletions = sum(1 for ln in raw_lines if ln.startswith("-") and not ln.startswith("---"))

    truncated = False
    if len(raw_lines) > max_lines:
        raw_lines = [*raw_lines[:max_lines], f"... [diff truncated after {max_lines} lines]\n"]
        truncated = True

    text = scrub_secrets_from_text("".join(raw_lines))
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... [diff truncated at {max_chars} chars]"
        truncated = True

    return text, additions, deletions, len(text.splitlines()), truncated


def build_default_branch_name(task: CodingTask, revision_number: int = 1) -> str:
    """Generate a deterministic, safe branch name like `nex/<slug>-<run8>`."""
    slug = _SLUG_CLEAN_RE.sub("-", (task.instruction or "update").lower()).strip("-")[:28].strip("-")
    if not slug:
        slug = "change"
    run_short = re.sub(r"[^a-z0-9]", "", task.agent_run_id.lower())[:8] or "run"
    suffix = f"-r{revision_number}" if revision_number > 1 else ""
    return f"nex/{slug}-{run_short}{suffix}"[:120]


def build_default_commit_message(task: CodingTask, package: DeveloperReviewPackage) -> str:
    """Build a concise, descriptive commit message from verified task & review summary."""
    headline_raw = (task.instruction or "Apply verified NEX coding changes").strip().splitlines()[0]
    headline = scrub_secrets_from_text(headline_raw)[:68].strip()
    if not headline:
        headline = "Apply verified NEX coding changes"
    body = (
        f"{headline}\n\n"
        f"NEX AgentRun: {package.agent_run_id}\n"
        f"Review Revision: v{package.revision_number} ({package.review_digest[:12]})\n"
        f"Files: +{package.added_count} ~{package.modified_count} -{package.deleted_count}"
    )
    return body[:1800]


def build_default_pr_body(
    task: CodingTask,
    package: DeveloperReviewPackage,
) -> str:
    """Assemble sanitized PR description from verified review, test, and repair data."""
    ver = package.verification_summary or {}
    lines = [
        "## NEX Verified Change Summary",
        "",
        f"**Task:** {scrub_secrets_from_text(task.instruction[:500])}",
        f"**AgentRun ID:** `{package.agent_run_id}`",
        f"**Review Revision:** `v{package.revision_number}` (`{package.review_digest[:12]}`)",
        f"**Files Changed:** +{package.added_count} added, ~{package.modified_count} modified, -{package.deleted_count} deleted",
        "",
        "### Verification Results",
        f"- Status: `{ver.get('verification_status', 'unknown')}`",
        f"- Profiles: `{', '.join(ver.get('command_profiles_executed') or []) or 'none'}`",
        f"- Summary: {scrub_secrets_from_text(str(ver.get('summary') or 'Verified in isolated Docker sandbox.'))}",
    ]
    if package.repair_history:
        lines.extend(["", f"### Autonomous Repair History ({len(package.repair_history)} attempt(s))"])
        for rep in package.repair_history[:5]:
            lines.append(
                f"- Attempt #{rep.get('attempt_number')}: `{rep.get('status')}` — "
                f"{scrub_secrets_from_text(str(rep.get('summary') or ''))[:180]}"
            )
    if package.warnings:
        lines.extend(["", "### Warnings"])
        for w in package.warnings[:10]:
            lines.append(f"- {scrub_secrets_from_text(w)[:240]}")
    return "\n".join(lines)[:15_000]


class DeveloperReviewEngine:
    """Builds verifiable, bounded DeveloperReviewPackage artifacts from workspace state."""

    def __init__(self, workspace_manager: RepositoryWorkspaceManager | None = None) -> None:
        self._workspace_manager = workspace_manager or RepositoryWorkspaceManager()

    async def build_review_package(
        self,
        *,
        coding_state: CodingAgentState,
        actor_user_id: str,
        comments: list[ReviewComment] | None = None,
        correlation_id: str = "",
    ) -> DeveloperReviewPackage:
        """Assemble DeveloperReviewPackage from verified modified run workspace."""
        task = coding_state.task
        desc = await self._workspace_manager.verify_existing_run_workspace(
            task=task,
            actor_user_id=actor_user_id,
            expected_base_revision=task.commit_sha or "",
            correlation_id=correlation_id,
        )

        # Determine authoritative per-file operations from applied audit records (preserving order)
        op_by_path: dict[str, CodeChangeOperation] = {}
        audit_by_path: dict[str, dict[str, str]] = {}
        patch_refs: list[str] = []

        for aud in coding_state.operation_audit_records:
            if aud.status != FileOperationStatus.APPLIED:
                continue
            try:
                safe_p = validate_safe_relative_path(aud.file_path, allow_empty=False, reject_sensitive=True)
            except ValueError:
                continue
            if _is_excluded_source_file(Path(safe_p).name):
                continue
            if safe_p not in op_by_path:
                op_by_path[safe_p] = aud.operation
            elif aud.operation == CodeChangeOperation.DELETE:
                op_by_path[safe_p] = CodeChangeOperation.DELETE
            elif op_by_path[safe_p] == CodeChangeOperation.DELETE and aud.operation == CodeChangeOperation.CREATE:
                op_by_path[safe_p] = CodeChangeOperation.MODIFY

            prev = audit_by_path.get(safe_p, {})
            audit_by_path[safe_p] = {
                "base_hash": prev.get("base_hash") or aud.previous_hash,
                "resulting_hash": aud.resulting_hash,
                "patch_hash": aud.patch_hash,
            }
            if aud.patch_ref:
                patch_refs.append(aud.patch_ref)

        # Fallback if tests construct state with proposed_changes only
        if not op_by_path:
            for ch in coding_state.proposed_changes:
                try:
                    safe_p = validate_safe_relative_path(ch.file_path, allow_empty=False, reject_sensitive=True)
                except ValueError:
                    continue
                op_by_path[safe_p] = ch.operation

        diff_files: list[ReviewDiffFile] = []
        total_lines = 0
        any_truncated = False
        added_count = 0
        modified_count = 0
        deleted_count = 0
        warnings: list[str] = []
        digest_items: list[dict[str, str]] = []

        for rel_path, op in op_by_path.items():
            # Read before bytes from canonical source (if present) and after bytes from coding workspace
            src_file = (desc.source_path / rel_path) if desc.source_path.exists() else None
            before_bytes, before_bin = (
                _safe_read_file_bytes(src_file) if src_file is not None else (None, False)
            )
            try:
                ws_target, _ = resolve_target_path(desc.workspace_path, rel_path)
            except Exception:
                warnings.append(f"Skipped unsafe path during review assembly: {rel_path}")
                continue

            after_bytes, after_bin = _safe_read_file_bytes(ws_target)
            is_binary = before_bin or after_bin

            if op == CodeChangeOperation.CREATE:
                added_count += 1
            elif op == CodeChangeOperation.DELETE:
                deleted_count += 1
            else:
                modified_count += 1

            meta_hashes = audit_by_path.get(rel_path, {})
            if after_bytes is not None:
                if is_binary:
                    resulting_hash = hashlib.sha256(after_bytes).hexdigest()
                else:
                    resulting_hash = compute_sha256(after_bytes.decode("utf-8"))
            else:
                resulting_hash = meta_hashes.get("resulting_hash", "")

            base_hash = meta_hashes.get("base_hash", "")
            if not base_hash and before_bytes is not None and not before_bin:
                base_hash = compute_sha256(before_bytes.decode("utf-8"))

            if is_binary:
                diff_text = "[Binary or oversized file changed; textual diff omitted]"
                adds = 0
                dels = 0
                lines_used = 1
                file_trunc = True
            else:
                before_text = before_bytes.decode("utf-8") if before_bytes is not None else ""
                after_text = after_bytes.decode("utf-8") if after_bytes is not None else ""
                remaining_budget = max(20, MAX_TOTAL_DIFF_LINES - total_lines)
                diff_text, adds, dels, lines_used, file_trunc = _build_bounded_unified_diff(
                    rel_path=rel_path,
                    before_text=before_text,
                    after_text=after_text,
                    operation=op,
                    max_lines=min(MAX_DIFF_LINES_PER_FILE, remaining_budget),
                )

            total_lines += lines_used
            if file_trunc:
                any_truncated = True

            diff_files.append(
                ReviewDiffFile(
                    file_path=rel_path,
                    operation=op,
                    is_binary=is_binary,
                    base_hash=base_hash,
                    resulting_hash=resulting_hash,
                    patch_hash=meta_hashes.get("patch_hash", ""),
                    additions=adds,
                    deletions=dels,
                    unified_diff=diff_text,
                    diff_truncated=file_trunc,
                    summary=f"{op.value} {rel_path} (+{adds}/-{dels})",
                )
            )
            digest_items.append(
                {
                    "file_path": rel_path,
                    "operation": op.value,
                    "base_hash": base_hash,
                    "resulting_hash": resulting_hash,
                    "diff_sha256": hashlib.sha256(diff_text.encode("utf-8")).hexdigest(),
                }
            )

        digest_items.sort(key=lambda item: item["file_path"])
        review_digest = hashlib.sha256(
            json.dumps(
                {
                    "repository_id": task.repository_id.lower(),
                    "agent_run_id": task.agent_run_id,
                    "base_commit_sha": task.commit_sha or desc.base_revision,
                    "files": digest_items,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        latest_ver = coding_state.latest_verification
        ver_summary: dict[str, Any] = (
            {
                "verification_id": latest_ver.verification_id,
                "verification_status": latest_ver.verification_status.value,
                "command_profiles_executed": list(latest_ver.command_profiles_executed),
                "total_tests": latest_ver.total_tests,
                "passed_tests": latest_ver.passed_tests,
                "failed_tests": latest_ver.failed_tests,
                "skipped_tests": latest_ver.skipped_tests,
                "error_count": latest_ver.error_count,
                "summary": latest_ver.summary,
            }
            if latest_ver is not None
            else {"verification_status": coding_state.verification_status.value}
        )

        repair_hist = [
            {
                "attempt_number": att.attempt_number,
                "status": att.status,
                "approval_status": att.approval_status.value,
                "reverification_status": att.reverification_status.value,
                "summary": scrub_secrets_from_text(att.summary)[:300],
            }
            for att in coding_state.repair_attempts
        ]

        risk_cats: list[RiskSensitiveCategory] = []
        if coding_state.generated_artifact and coding_state.generated_artifact.changes:
            risk_cats, _ = classify_risk_sensitive_changes(coding_state.generated_artifact.changes)
        if any(df.operation == CodeChangeOperation.DELETE for df in diff_files) and RiskSensitiveCategory.FILE_DELETION not in risk_cats:
            risk_cats.append(RiskSensitiveCategory.FILE_DELETION)

        next_rev = coding_state.review_revision + 1
        review_id = f"rev-{uuid.uuid4().hex[:12]}"
        summary_txt = (
            f"Review v{next_rev}: {len(diff_files)} file(s) changed "
            f"(+{added_count} ~{modified_count} -{deleted_count}); "
            f"verification={ver_summary.get('verification_status', 'unknown')}."
        )

        return DeveloperReviewPackage(
            review_id=review_id,
            revision_number=next_rev,
            task_id=task.task_id,
            agent_run_id=task.agent_run_id,
            repository_id=task.repository_id,
            base_commit_sha=task.commit_sha or desc.base_revision,
            workspace_revision=desc.base_revision,
            review_digest=review_digest,
            review_status=ReviewStatus.READY_FOR_REVIEW,
            summary=summary_txt,
            recommendation=(
                "ready_for_delivery"
                if ver_summary.get("verification_status") == "passed"
                else "review_required"
            ),
            applied_patch_refs=list(dict.fromkeys(patch_refs)),
            changed_files=diff_files,
            added_count=added_count,
            modified_count=modified_count,
            deleted_count=deleted_count,
            total_diff_lines=total_lines,
            diff_truncated=any_truncated,
            verification_summary=ver_summary,
            repair_history=repair_hist,
            risk_sensitive_categories=risk_cats,
            warnings=warnings,
            comments=list(comments if comments is not None else coding_state.review_comments),
        )
