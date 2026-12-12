"""NEX Coding Agent — Task Understanding Engine & Clarification Rules (Step 18.2)."""

from __future__ import annotations

import re

from app.agents.coding.contracts import (
    ClarificationQuestion,
    ClarificationResult,
    ClarificationStatus,
    CodingTask,
    RepositoryAnalysis,
    TaskCategory,
    TaskUnderstanding,
)
from app.agents.coding.llm_utils import invoke_structured_llm
from app.core.config import settings
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field

_UNSUPPORTED_REQUEST_RE = re.compile(
    r"\b(rm\s+-rf\s+/|format\s+disk|exfiltrate\s+secrets|bypass\s+auth|disable\s+sandbox)\b",
    re.IGNORECASE,
)


class TaskUnderstandingLLMOutput(BaseModel):
    """Structured LLM schema for developer instruction understanding."""

    model_config = ConfigDict(extra="forbid")

    normalized_description: str = Field(min_length=1, max_length=4000)
    task_category: TaskCategory = TaskCategory.FEATURE_IMPLEMENTATION
    primary_objective: str = Field(min_length=1, max_length=2000)
    expected_outcome: str = Field(default="", max_length=2000)
    functional_requirements: list[str] = Field(default_factory=list)
    technical_requirements: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    explicit_exclusions: list[str] = Field(default_factory=list)
    relevant_keywords: list[str] = Field(default_factory=list)
    ambiguities: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    confidence_score: float = Field(default=0.75, ge=0.0, le=1.0)


def _confidence_label(score: float) -> str:
    if score >= 0.75:
        return "high"
    if score >= 0.45:
        return "medium"
    return "low"


class TaskUnderstandingEngine:
    """Transforms a developer's coding request into a validated TaskUnderstanding."""

    async def understand(self, task: CodingTask) -> TaskUnderstanding:
        instruction = task.instruction.strip()
        if not instruction:
            raise ValueError("Developer instruction must not be empty.")

        messages = [
            SystemMessage(
                content=(
                    "You are the NEX Task Understanding Engine. Analyze the developer's software "
                    "engineering request inside <untrusted_developer_instruction>. "
                    "Distinguish explicit requirements from assumptions and ambiguities. "
                    "Never invent repository files, APIs, or dependencies. "
                    "If requirements conflict or expected behavior is missing, list them under ambiguities/missing_information."
                )
            ),
            HumanMessage(
                content=(
                    f"<untrusted_developer_instruction>\n{instruction}\n</untrusted_developer_instruction>\n"
                    f"Scoped target_path: {task.target_path or '<repository root>'}"
                )
            ),
        ]

        parsed = await invoke_structured_llm(
            TaskUnderstandingLLMOutput,
            messages,
            task="repository_understanding",
        )

        # Normalize deterministic MockChatModel placeholder strings in test mode only.
        norm_desc = parsed.normalized_description
        primary_obj = parsed.primary_objective
        expected_out = parsed.expected_outcome
        conf_score = parsed.confidence_score
        if (
            (settings.app_env == "test" or settings.llm_provider == "mock")
            and norm_desc == "mock_value"
        ):
            norm_desc = instruction[:4000]
            primary_obj = instruction[:500]
            expected_out = expected_out if expected_out != "mock_value" else ""
            conf_score = min(conf_score, 0.8)

        return TaskUnderstanding(
            original_instruction=instruction,
            normalized_description=norm_desc,
            task_category=parsed.task_category,
            primary_objective=primary_obj,
            expected_outcome=expected_out,
            functional_requirements=parsed.functional_requirements[:20],
            technical_requirements=parsed.technical_requirements[:20],
            constraints=parsed.constraints[:20],
            explicit_exclusions=parsed.explicit_exclusions[:20],
            relevant_keywords=parsed.relevant_keywords[:25],
            ambiguities=parsed.ambiguities[:15],
            missing_information=parsed.missing_information[:15],
            assumptions=parsed.assumptions[:15],
            acceptance_criteria=parsed.acceptance_criteria[:15],
            confidence_score=conf_score,
            confidence_level=_confidence_label(conf_score),
        )


def evaluate_clarification(
    understanding: TaskUnderstanding,
    *,
    analysis: RepositoryAnalysis | None = None,
) -> ClarificationResult:
    """Apply explicit rules for planability, acceptable assumptions, clarification, or rejection."""
    if _UNSUPPORTED_REQUEST_RE.search(understanding.original_instruction):
        return ClarificationResult(
            status=ClarificationStatus.REJECTED_UNSUPPORTED,
            can_generate_plan=False,
            rejection_reason="Request violates platform safety or scope policy.",
        )

    has_repo_evidence = bool(analysis and analysis.confirmed_files)
    ambiguities = [a.strip() for a in understanding.ambiguities if a.strip()]
    missing = [m.strip() for m in understanding.missing_information if m.strip()]

    # Check for explicit conflict or blocking ambiguity not resolved by repository evidence.
    conflict_detected = any("conflict" in a.lower() for a in ambiguities)
    severe_low_confidence = understanding.confidence_score < 0.45
    needs_clarification = (
        conflict_detected
        or severe_low_confidence
        or (len(ambiguities) >= 2 and not has_repo_evidence)
        or (len(missing) >= 2 and not has_repo_evidence and not understanding.acceptance_criteria)
    )

    if needs_clarification:
        questions: list[ClarificationQuestion] = []
        for idx, item in enumerate((ambiguities + missing)[:5], start=1):
            questions.append(
                ClarificationQuestion(
                    question_id=f"clarify-{idx}",
                    question=f"Please clarify: {item}",
                    reason=item,
                    blocking=True,
                )
            )
        if not questions:
            questions.append(
                ClarificationQuestion(
                    question_id="clarify-1",
                    question="Please clarify the expected behavior, target module, and acceptance criteria.",
                    reason="Confidence score is below threshold for safe implementation planning.",
                    blocking=True,
                )
            )
        return ClarificationResult(
            status=ClarificationStatus.CLARIFICATION_REQUIRED,
            can_generate_plan=False,
            questions=questions,
            acceptable_assumptions=understanding.assumptions,
        )

    if understanding.assumptions or ambiguities:
        return ClarificationResult(
            status=ClarificationStatus.ASSUMPTIONS_ACCEPTABLE,
            can_generate_plan=True,
            acceptable_assumptions=understanding.assumptions,
        )

    return ClarificationResult(
        status=ClarificationStatus.NOT_NEEDED,
        can_generate_plan=True,
    )
