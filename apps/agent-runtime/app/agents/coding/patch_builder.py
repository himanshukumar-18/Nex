"""NEX Coding Agent — Controlled Patch Builder & Patch Validator (Step 18.4).

Produces reviewable unified diff artifacts without touching or modifying
any files in the developer's repository workspace.
"""

from __future__ import annotations

import difflib

from app.agents.coding.contracts import (
    MAX_GENERATED_CONTENT_BYTES,
    MAX_PATCH_CONTENT_BYTES,
    CodeChangeOperation,
    CodingPlan,
    GeneratedCodeChange,
    GenerationStatus,
    PatchValidationResult,
    validate_safe_relative_path,
)
from app.agents.coding.generation import _check_non_executing_syntax
from app.agents.repo_intelligence.parser import compute_sha256


class PatchBuilder:
    """Converts validated GeneratedCodeChange objects into unified diff artifacts."""

    def build_patches(
        self,
        *,
        changes: list[GeneratedCodeChange],
        base_snapshots: dict[str, str] | None = None,
        expected_base_hashes: dict[str, str] | None = None,
    ) -> tuple[list[GeneratedCodeChange], list[str]]:
        base_map = base_snapshots or {}
        expected_hashes = expected_base_hashes or {}
        seen_ops: dict[str, CodeChangeOperation] = {}
        built: list[GeneratedCodeChange] = []
        errors: list[str] = []

        for ch in changes:
            path = ch.file_path
            if path in seen_ops:
                err = (
                    f"Conflicting/duplicate patch for '{path}' "
                    f"({seen_ops[path].value} vs {ch.operation.value})."
                )
                errors.append(err)
                built.append(
                    ch.model_copy(
                        update={
                            "validation_status": GenerationStatus.REJECTED,
                            "warnings": [*ch.warnings, err],
                        }
                    )
                )
                continue
            seen_ops[path] = ch.operation

            if "\x00" in ch.generated_content:
                err = f"Unsupported binary/NUL content for '{path}'."
                errors.append(err)
                built.append(
                    ch.model_copy(
                        update={"validation_status": GenerationStatus.REJECTED, "warnings": [*ch.warnings, err]}
                    )
                )
                continue

            if ch.operation == CodeChangeOperation.CREATE:
                new_lines = ch.generated_content.splitlines(keepends=True)
                diff = "".join(
                    difflib.unified_diff(
                        [],
                        new_lines,
                        fromfile="/dev/null",
                        tofile=f"b/{path}",
                    )
                )
                if not diff:
                    diff = f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,1 @@\n+{ch.generated_content}\n"
                built.append(ch.model_copy(update={"patch_content": diff}))
                continue

            # MODIFY or DELETE requires verified base snapshot
            if path not in base_map:
                err = f"Missing verified base snapshot for {ch.operation.value} on '{path}'."
                errors.append(err)
                built.append(
                    ch.model_copy(
                        update={
                            "validation_status": GenerationStatus.REJECTED,
                            "warnings": [*ch.warnings, err],
                        }
                    )
                )
                continue

            base_text = base_map[path]
            actual_hash = compute_sha256(base_text)
            expected_hash = expected_hashes.get(path) or ch.base_content_hash
            if expected_hash and actual_hash != expected_hash:
                err = (
                    f"Stale base snapshot for '{path}': expected hash "
                    f"{expected_hash[:12]}, got {actual_hash[:12]}."
                )
                errors.append(err)
                built.append(
                    ch.model_copy(
                        update={
                            "validation_status": GenerationStatus.REJECTED,
                            "warnings": [*ch.warnings, err],
                        }
                    )
                )
                continue

            old_lines = base_text.splitlines(keepends=True)
            if ch.operation == CodeChangeOperation.MODIFY:
                new_lines = ch.generated_content.splitlines(keepends=True)
                diff = "".join(
                    difflib.unified_diff(
                        old_lines,
                        new_lines,
                        fromfile=f"a/{path}",
                        tofile=f"b/{path}",
                    )
                )
                if not diff:
                    err = f"Modify operation on '{path}' produced an empty diff."
                    errors.append(err)
                    built.append(
                        ch.model_copy(
                            update={
                                "validation_status": GenerationStatus.REJECTED,
                                "warnings": [*ch.warnings, err],
                            }
                        )
                    )
                    continue
                built.append(
                    ch.model_copy(
                        update={"patch_content": diff, "base_content_hash": actual_hash}
                    )
                )
            else:
                diff = "".join(
                    difflib.unified_diff(
                        old_lines,
                        [],
                        fromfile=f"a/{path}",
                        tofile="/dev/null",
                    )
                )
                built.append(
                    ch.model_copy(
                        update={"patch_content": diff, "base_content_hash": actual_hash}
                    )
                )

        return built, errors


class PatchValidator:
    """Validates generated unified diffs, paths, base hashes, and size bounds."""

    def validate(
        self,
        *,
        changes: list[GeneratedCodeChange],
        plan: CodingPlan,
        base_snapshots: dict[str, str] | None = None,
    ) -> list[PatchValidationResult]:
        base_map = base_snapshots or {}
        valid_step_ids = {s.step_id for s in plan.implementation_steps}
        seen_paths: set[str] = set()
        results: list[PatchValidationResult] = []

        for ch in changes:
            errors: list[str] = []
            warnings: list[str] = list(ch.warnings)

            try:
                safe_path = validate_safe_relative_path(
                    ch.file_path, allow_empty=False, reject_sensitive=True
                )
            except ValueError as exc:
                errors.append(str(exc))
                safe_path = ch.file_path

            if safe_path in seen_paths:
                errors.append(f"Duplicate target path '{safe_path}'.")
            seen_paths.add(safe_path)

            if ch.validation_status == GenerationStatus.REJECTED:
                errors.append("Change was rejected during generation or patch building.")

            if len(ch.generated_content.encode("utf-8")) > MAX_GENERATED_CONTENT_BYTES:
                errors.append("Generated content exceeds 128 KB size limit.")
            if len(ch.patch_content.encode("utf-8")) > MAX_PATCH_CONTENT_BYTES:
                errors.append("Patch content exceeds 128 KB size limit.")

            if not ch.related_plan_steps or (
                valid_step_ids and not set(ch.related_plan_steps).issubset(valid_step_ids)
            ):
                errors.append("Missing or invalid plan-step association.")

            # Patch syntax & operation consistency
            patch = ch.patch_content
            if not patch.strip() or "--- " not in patch or "+++ " not in patch or "@@ " not in patch:
                errors.append("Malformed unified diff (missing ---, +++, or @@ hunk headers).")
            elif ch.operation == CodeChangeOperation.CREATE and "--- /dev/null" not in patch:
                errors.append("Create patch must use '--- /dev/null'.")
            elif ch.operation == CodeChangeOperation.DELETE and "+++ /dev/null" not in patch:
                errors.append("Delete patch must use '+++ /dev/null'.")
            elif ch.operation == CodeChangeOperation.MODIFY and (
                f"--- a/{safe_path}" not in patch or f"+++ b/{safe_path}" not in patch
            ):
                errors.append("Modify patch headers do not match target file_path.")

            # Base hash verification for modify/delete
            base_verified = False
            if ch.operation in (CodeChangeOperation.MODIFY, CodeChangeOperation.DELETE):
                if safe_path not in base_map:
                    errors.append("Missing base snapshot for base hash verification.")
                elif not ch.base_content_hash:
                    errors.append("Missing base_content_hash.")
                elif compute_sha256(base_map[safe_path]) != ch.base_content_hash:
                    errors.append("Base content hash mismatch (stale source snapshot).")
                else:
                    base_verified = True
            else:
                base_verified = True

            if ch.operation != CodeChangeOperation.DELETE:
                errors.extend(_check_non_executing_syntax(safe_path, ch.generated_content))

            if not ch.source_evidence_refs:
                warnings.append("No source_evidence_refs attached to this change.")

            is_valid = len(errors) == 0
            status = (
                GenerationStatus.READY_FOR_REVIEW if is_valid else GenerationStatus.REJECTED
            )
            results.append(
                PatchValidationResult(
                    change_id=ch.change_id,
                    is_valid=is_valid,
                    validation_status=status,
                    validation_errors=errors,
                    validation_warnings=warnings,
                    affected_paths=[safe_path],
                    base_reference=ch.base_content_hash[:16] if ch.base_content_hash else "",
                    base_hash_verified=base_verified,
                    validation_summary=(
                        f"Patch for '{safe_path}' validated and ready for review (unapplied)."
                        if is_valid
                        else f"Patch for '{safe_path}' rejected: {'; '.join(errors)}"
                    ),
                )
            )

        return results
