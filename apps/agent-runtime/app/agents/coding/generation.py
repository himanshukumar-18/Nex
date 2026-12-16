"""NEX Coding Agent — Code Generation Engine & Structural Validator (Step 18.4)."""

from __future__ import annotations

import ast
import json
import uuid

from app.agents.coding.contracts import (
    MAX_GENERATED_CONTENT_BYTES,
    CodeChangeOperation,
    CodingPlan,
    CodingTask,
    FailureAnalysisReport,
    FunctionalVerificationResult,
    GeneratedCodeArtifact,
    GeneratedCodeChange,
    GenerationStatus,
    RepairAttemptRecord,
    RepositoryContextPackage,
    RepositoryContextRef,
    TaskUnderstanding,
    validate_safe_relative_path,
)
from app.agents.coding.llm_utils import invoke_structured_llm
from app.agents.coding.prompt_builder import CodeGenerationPromptBuilder
from app.agents.repo_intelligence.parser import compute_sha256
from app.core.config import settings
from pydantic import BaseModel, ConfigDict, Field


class GeneratedChangeLLMItem(BaseModel):
    """Structured LLM schema for one proposed code change."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(min_length=1, max_length=1024)
    operation: CodeChangeOperation
    change_summary: str = Field(min_length=1, max_length=2000)
    implementation_rationale: str = Field(default="", max_length=2000)
    generated_content: str = Field(default="", max_length=MAX_GENERATED_CONTENT_BYTES)
    related_plan_steps: list[str] = Field(default_factory=list)


class CodeGenerationLLMOutput(BaseModel):
    """Structured LLM output schema for CodeGenerationEngine."""

    model_config = ConfigDict(extra="forbid")

    generation_summary: str = Field(min_length=1, max_length=4000)
    changes: list[GeneratedChangeLLMItem] = Field(default_factory=list)
    unresolved_issues: list[str] = Field(default_factory=list)


def _check_non_executing_syntax(file_path: str, content: str) -> list[str]:
    """Perform safe, non-executing syntax validation for Python and JSON files."""
    errors: list[str] = []
    lower = file_path.lower()
    if lower.endswith(".py") and content.strip():
        try:
            ast.parse(content, filename=file_path)
        except SyntaxError as exc:
            errors.append(f"Python syntax error at line {exc.lineno}: {exc.msg}")
    elif lower.endswith(".json") and content.strip():
        try:
            json.loads(content)
        except ValueError as exc:
            errors.append(f"JSON syntax error: {exc}")
    return errors


class CodeGenerationValidator:
    """Validates generated code changes before patch building (non-executing)."""

    def validate_changes(
        self,
        *,
        changes: list[GeneratedCodeChange],
        plan: CodingPlan,
    ) -> tuple[list[GeneratedCodeChange], list[str]]:
        valid_step_ids = {s.step_id for s in plan.implementation_steps}
        seen_paths: set[str] = set()
        validated: list[GeneratedCodeChange] = []
        errors: list[str] = []

        for ch in changes:
            item_errors: list[str] = []
            try:
                safe_path = validate_safe_relative_path(
                    ch.file_path, allow_empty=False, reject_sensitive=True
                )
            except ValueError as exc:
                item_errors.append(str(exc))
                safe_path = ch.file_path

            if safe_path in seen_paths:
                item_errors.append(f"Duplicate generated change targeting '{safe_path}'.")
            seen_paths.add(safe_path)

            if len(ch.generated_content.encode("utf-8")) > MAX_GENERATED_CONTENT_BYTES:
                item_errors.append(f"Generated content for '{safe_path}' exceeds size limit.")

            if ch.operation == CodeChangeOperation.CREATE and not ch.generated_content.strip():
                item_errors.append(f"Create operation for '{safe_path}' requires non-empty generated_content.")
            if ch.operation == CodeChangeOperation.DELETE and ch.generated_content.strip():
                item_errors.append(f"Delete operation for '{safe_path}' must not carry generated_content.")

            if not ch.related_plan_steps:
                item_errors.append(f"Change '{safe_path}' has no related_plan_steps.")
            elif valid_step_ids and not set(ch.related_plan_steps).issubset(valid_step_ids):
                item_errors.append(f"Change '{safe_path}' references unknown plan step(s).")

            if ch.operation != CodeChangeOperation.DELETE:
                item_errors.extend(_check_non_executing_syntax(safe_path, ch.generated_content))

            if item_errors:
                errors.extend(item_errors)
                validated.append(
                    ch.model_copy(
                        update={
                            "validation_status": GenerationStatus.REJECTED,
                            "warnings": [*ch.warnings, *item_errors],
                        }
                    )
                )
            else:
                validated.append(
                    ch.model_copy(update={"validation_status": GenerationStatus.STRUCTURALLY_VALIDATED})
                )

        return validated, errors


class CodeGenerationEngine:
    """Generates structured, reviewable code changes via centralized LLMProvider."""

    def __init__(self, prompt_builder: CodeGenerationPromptBuilder | None = None) -> None:
        self._prompt_builder = prompt_builder or CodeGenerationPromptBuilder()

    async def generate(
        self,
        *,
        task: CodingTask,
        understanding: TaskUnderstanding,
        plan: CodingPlan,
        context_package: RepositoryContextPackage,
        base_snapshots: dict[str, str] | None = None,
    ) -> GeneratedCodeArtifact:
        artifact_id = f"art-{uuid.uuid4().hex[:12]}"
        step = plan.implementation_steps[0] if plan.implementation_steps else None
        messages, sufficient, omitted = self._prompt_builder.build(
            task=task,
            understanding=understanding,
            plan=plan,
            step=step,
            context_package=context_package,
        )
        if not sufficient:
            return GeneratedCodeArtifact(
                artifact_id=artifact_id,
                task_id=task.task_id,
                repository_id=task.repository_id,
                generation_status=GenerationStatus.CONTEXT_INSUFFICIENT,
                changes=[],
                generation_summary="Insufficient repository context to safely generate code changes.",
                unresolved_issues=[
                    "No selected files, snippets, or target files available for code generation."
                ],
                context_completeness=context_package.context_completeness,
                functional_verification_pending=True,
            )

        parsed = await invoke_structured_llm(
            CodeGenerationLLMOutput,
            messages,
            task="code_generation",
        )

        # Deterministic normalization ONLY for MockChatModel placeholder strings in test mode.
        if (
            (settings.app_env == "test" or settings.llm_provider == "mock")
            and parsed.generation_summary == "mock_value"
        ):
            target_file = (
                plan.affected_files[0]
                if plan.affected_files
                else (
                    context_package.selected_files[0].file_path
                    if context_package.selected_files
                    else "src/generated_stub.py"
                )
            )
            step_id = step.step_id if step else "step-1"
            base_map = base_snapshots or {}
            if target_file in base_map:
                op = CodeChangeOperation.MODIFY
                gen_content = base_map[target_file].rstrip("\n") + "\n# mock update\n"
                base_hash = compute_sha256(base_map[target_file])
            else:
                op = CodeChangeOperation.CREATE
                gen_content = f'"""Mock generated change for {understanding.primary_objective}."""\n'
                base_hash = ""
            changes = [
                GeneratedCodeChange(
                    change_id=f"chg-{uuid.uuid4().hex[:8]}",
                    file_path=target_file,
                    operation=op,
                    change_summary=f"Proposed update for {target_file}",
                    implementation_rationale=understanding.primary_objective,
                    generated_content=gen_content,
                    base_content_hash=base_hash,
                    related_plan_steps=[step_id],
                    source_evidence_refs=[
                        r for r in context_package.evidence_refs if r.file_path == target_file
                    ][:5],
                )
            ]
            summary = f"Generated {len(changes)} proposed change(s) for plan '{plan.plan_id}'."
            unresolved = list(omitted)
        else:
            ref_map: dict[str, list[RepositoryContextRef]] = {}
            for ref in context_package.evidence_refs:
                ref_map.setdefault(ref.file_path, []).append(ref)

            base_map = base_snapshots or {}
            changes = []
            for item in parsed.changes:
                base_text = base_map.get(item.file_path)
                base_hash = compute_sha256(base_text) if base_text is not None else ""
                changes.append(
                    GeneratedCodeChange(
                        change_id=f"chg-{uuid.uuid4().hex[:8]}",
                        file_path=item.file_path,
                        operation=item.operation,
                        change_summary=item.change_summary,
                        implementation_rationale=item.implementation_rationale,
                        generated_content=item.generated_content,
                        base_content_hash=base_hash,
                        related_plan_steps=item.related_plan_steps or ([step.step_id] if step else []),
                        source_evidence_refs=ref_map.get(item.file_path, [])[:5],
                    )
                )
            summary = parsed.generation_summary
            unresolved = list(dict.fromkeys([*parsed.unresolved_issues, *omitted]))

        return GeneratedCodeArtifact(
            artifact_id=artifact_id,
            task_id=task.task_id,
            repository_id=task.repository_id,
            generation_status=GenerationStatus.GENERATED,
            changes=changes,
            generation_summary=summary,
            unresolved_issues=unresolved,
            context_completeness=context_package.context_completeness,
            functional_verification_pending=True,
        )

    async def generate_repair(
        self,
        *,
        task: CodingTask,
        plan: CodingPlan | None,
        failure_analysis: FailureAnalysisReport,
        verification_result: FunctionalVerificationResult,
        current_snapshots: dict[str, str],
        previous_repair_attempts: list[RepairAttemptRecord] | None = None,
    ) -> GeneratedCodeArtifact:
        """Generate an isolated repair patch artifact targeting verified sandbox failures."""
        artifact_id = f"rep-{uuid.uuid4().hex[:12]}"
        messages, sufficient, omitted = self._prompt_builder.build_repair_prompt(
            task=task,
            plan=plan,
            failure_analysis=failure_analysis,
            verification_result=verification_result,
            current_snapshots=current_snapshots,
            previous_repair_attempts=previous_repair_attempts,
        )
        if not sufficient:
            return GeneratedCodeArtifact(
                artifact_id=artifact_id,
                task_id=task.task_id,
                repository_id=task.repository_id,
                generation_status=GenerationStatus.CONTEXT_INSUFFICIENT,
                changes=[],
                generation_summary="Insufficient modified workspace context to propose a repair.",
                unresolved_issues=[
                    "No modified workspace snapshots or confirmed affected files available for repair."
                ],
                context_completeness="partial",
                functional_verification_pending=True,
            )

        parsed = await invoke_structured_llm(
            CodeGenerationLLMOutput,
            messages,
            task="debugging",
        )

        default_steps = [plan.implementation_steps[0].step_id] if (plan and plan.implementation_steps) else ["step-1"]
        if (
            (settings.app_env == "test" or settings.llm_provider == "mock")
            and parsed.generation_summary == "mock_value"
        ):
            target_file = (
                failure_analysis.affected_files[0]
                if failure_analysis.affected_files
                else (next(iter(current_snapshots)) if current_snapshots else "src/repair_target.py")
            )
            base_text = current_snapshots.get(target_file)
            if base_text is not None:
                op = CodeChangeOperation.MODIFY
                gen_content = base_text.rstrip("\n") + "\n# mock repair update\n"
                base_hash = compute_sha256(base_text)
            else:
                op = CodeChangeOperation.CREATE
                gen_content = '"""Mock repair file."""\n'
                base_hash = ""
            changes = [
                GeneratedCodeChange(
                    change_id=f"rchg-{uuid.uuid4().hex[:8]}",
                    file_path=target_file,
                    operation=op,
                    change_summary=f"Targeted repair for {target_file}",
                    implementation_rationale=failure_analysis.confirmed_root_cause
                    or failure_analysis.recommended_repair_strategy
                    or "Repair verified test failure",
                    generated_content=gen_content,
                    base_content_hash=base_hash,
                    related_plan_steps=default_steps,
                )
            ]
            summary = f"Generated {len(changes)} repair change(s) addressing {failure_analysis.category.value}."
            unresolved = list(omitted)
        else:
            changes = []
            for item in parsed.changes:
                base_text = current_snapshots.get(item.file_path)
                base_hash = compute_sha256(base_text) if base_text is not None else ""
                changes.append(
                    GeneratedCodeChange(
                        change_id=f"rchg-{uuid.uuid4().hex[:8]}",
                        file_path=item.file_path,
                        operation=item.operation,
                        change_summary=item.change_summary,
                        implementation_rationale=item.implementation_rationale,
                        generated_content=item.generated_content,
                        base_content_hash=base_hash,
                        related_plan_steps=item.related_plan_steps or default_steps,
                    )
                )
            summary = parsed.generation_summary
            unresolved = list(dict.fromkeys([*parsed.unresolved_issues, *omitted]))

        return GeneratedCodeArtifact(
            artifact_id=artifact_id,
            task_id=task.task_id,
            repository_id=task.repository_id,
            generation_status=GenerationStatus.GENERATED,
            changes=changes,
            generation_summary=summary,
            unresolved_issues=unresolved,
            context_completeness="complete" if not omitted else "partial",
            functional_verification_pending=True,
        )
