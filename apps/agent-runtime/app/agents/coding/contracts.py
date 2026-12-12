"""NEX Coding Agent — Core Domain Contracts (Step 18.1).

Defines strict Pydantic v2 models for coding tasks, implementation plans,
proposed code changes, LangGraph domain state, and final results.

Security invariants:
- No credentials, API keys, JWTs, or host secrets may appear in contracts.
- User identity (`user_id`) and authorization (`repository_id`, `agent_run_id`)
  must originate from trusted execution context, never untrusted tool arguments.
- File paths in CodeChange and CodingTask reject traversal, absolute paths,
  NUL bytes, and sensitive credential filenames.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

_SENSITIVE_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)\.git(/|$)", re.IGNORECASE),
    re.compile(r"(^|/)\.env($|\.)", re.IGNORECASE),
    re.compile(r"\.(pem|key|p12|pfx|jks)$", re.IGNORECASE),
    re.compile(r"(^|/)(id_rsa|id_ed25519|secrets)(/|$|\.)", re.IGNORECASE),
    re.compile(r"(^|/)\.(npmrc|pypirc|netrc|git-credentials)$", re.IGNORECASE),
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def validate_safe_relative_path(raw_path: str, *, allow_empty: bool = False, reject_sensitive: bool = True) -> str:
    """Validate a repository-relative POSIX path without traversal or host escapes."""
    value = str(raw_path or "").strip()
    if not value:
        if allow_empty:
            return ""
        raise ValueError("file_path must not be empty.")
    if value.startswith("/") or "\\" in value or "\x00" in value:
        raise ValueError("Path must be a safe repository-relative POSIX path.")
    segments = [seg for seg in value.split("/") if seg]
    if not segments or any(seg in (".", "..") for seg in segments):
        raise ValueError("Path must not contain '.' or '..' traversal segments.")
    normalized = "/".join(segments)
    if reject_sensitive:
        for pattern in _SENSITIVE_PATH_PATTERNS:
            if pattern.search(normalized):
                raise ValueError(f"Path '{normalized}' targets a protected or sensitive location.")
    return normalized


class CodingTaskStatus(StrEnum):
    """Explicit lifecycle states for a NEX CodingTask."""

    SUBMITTED = "submitted"
    UNDERSTANDING = "understanding"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    IMPLEMENTING = "implementing"
    TESTING = "testing"
    REVIEWING = "reviewing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class CodeChangeOperation(StrEnum):
    """Supported workspace file change operations."""

    CREATE = "create"
    MODIFY = "modify"
    DELETE = "delete"


class ChangeValidationStatus(StrEnum):
    """Validation and application status of a proposed CodeChange."""

    PROPOSED = "proposed"
    VALIDATED = "validated"
    REJECTED = "rejected"
    APPLIED = "applied"


class ApprovalStatus(StrEnum):
    """Human-in-the-loop approval state for a coding task."""

    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class TaskCategory(StrEnum):
    """Software engineering task categories recognized by TaskUnderstandingEngine."""

    FEATURE_IMPLEMENTATION = "feature_implementation"
    BUG_FIXING = "bug_fixing"
    REFACTORING = "refactoring"
    API_DEVELOPMENT = "api_development"
    UI_DEVELOPMENT = "ui_development"
    BACKEND_DEVELOPMENT = "backend_development"
    DATABASE_CHANGES = "database_changes"
    INTEGRATION = "integration"
    PERFORMANCE_IMPROVEMENT = "performance_improvement"
    DOCUMENTATION = "documentation"
    TESTING = "testing"
    REPOSITORY_QUESTION = "repository_question"


class ClarificationStatus(StrEnum):
    """Clarification and confidence outcome before planning."""

    NOT_NEEDED = "not_needed"
    ASSUMPTIONS_ACCEPTABLE = "assumptions_acceptable"
    CLARIFICATION_REQUIRED = "clarification_required"
    REJECTED_UNSUPPORTED = "rejected_unsupported"


class TaskUnderstanding(BaseModel):
    """Structured representation of a developer instruction (Step 18.2)."""

    model_config = ConfigDict(extra="forbid")

    original_instruction: str = Field(min_length=1, max_length=16_000)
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
    confidence_level: str = Field(default="medium", max_length=16)


class ClarificationQuestion(BaseModel):
    """Explicit question raised when ambiguity blocks safe planning."""

    model_config = ConfigDict(extra="forbid")

    question_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=1000)
    reason: str = Field(default="", max_length=1000)
    blocking: bool = True
    suggested_options: list[str] = Field(default_factory=list)


class ClarificationResult(BaseModel):
    """Structured clarification decision determining whether planning may proceed."""

    model_config = ConfigDict(extra="forbid")

    status: ClarificationStatus = ClarificationStatus.NOT_NEEDED
    can_generate_plan: bool = True
    questions: list[ClarificationQuestion] = Field(default_factory=list)
    acceptable_assumptions: list[str] = Field(default_factory=list)
    rejection_reason: str = Field(default="", max_length=1000)


class RepositoryAnalysis(BaseModel):
    """Grounded repository analysis derived strictly from RepositoryIntelligenceBoundary."""

    model_config = ConfigDict(extra="forbid")

    repository_id: str
    relevant_modules: list[str] = Field(default_factory=list)
    existing_implementations: list[str] = Field(default_factory=list)
    architectural_patterns: list[str] = Field(default_factory=list)
    relevant_symbols: list[str] = Field(default_factory=list)
    api_endpoints: list[str] = Field(default_factory=list)
    models_and_serializers: list[str] = Field(default_factory=list)
    frontend_components: list[str] = Field(default_factory=list)
    test_conventions: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    confirmed_files: list[str] = Field(default_factory=list)
    uncertain_files: list[str] = Field(default_factory=list)
    architectural_constraints: list[str] = Field(default_factory=list)
    evidence_refs: list[RepositoryContextRef] = Field(default_factory=list)
    degraded: bool = False
    degraded_reason: str | None = None


class CodingTask(BaseModel):
    """Represents an authenticated developer coding request bound to an AgentRun."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=64)
    agent_run_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=36, max_length=64)
    user_id: str = Field(min_length=1, max_length=128)
    instruction: str = Field(min_length=1, max_length=16_000)
    target_path: str = Field(default="", max_length=1024)
    task_status: CodingTaskStatus = CodingTaskStatus.SUBMITTED
    max_iterations: int = Field(default=3, ge=1, le=10)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @field_validator("repository_id")
    @classmethod
    def validate_repository_uuid(cls, v: str) -> str:
        cleaned = v.strip()
        if not _UUID_RE.fullmatch(cleaned):
            raise ValueError("repository_id must be a canonical UUID string.")
        return str(uuid.UUID(cleaned))

    @field_validator("instruction")
    @classmethod
    def validate_instruction(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned or "\x00" in cleaned:
            raise ValueError("instruction must be non-empty and free of NUL bytes.")
        return cleaned

    @field_validator("target_path")
    @classmethod
    def validate_target_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=True, reject_sensitive=True)


class RepositoryContextRef(BaseModel):
    """Grounded reference to repository intelligence evidence."""

    model_config = ConfigDict(extra="forbid")

    repository_id: str
    file_path: str
    symbol_name: str = ""
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=1, ge=1)
    retrieval_source: str = "hybrid"
    score: float = 0.0

    @field_validator("file_path")
    @classmethod
    def validate_file_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=False)


class CodingPlanStep(BaseModel):
    """Single actionable step inside a CodingPlan."""

    model_config = ConfigDict(extra="forbid")

    step_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=256)
    description: str = Field(min_length=1, max_length=2000)
    purpose: str = Field(default="", max_length=1000)
    expected_outcome: str = Field(default="", max_length=1000)
    target_files: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    verification_command: str = Field(default="", max_length=256)
    verification_criteria: str = Field(default="", max_length=1000)
    is_destructive_or_high_impact: bool = False

    @field_validator("target_files")
    @classmethod
    def validate_target_files(cls, files: list[str]) -> list[str]:
        return [
            validate_safe_relative_path(item, allow_empty=False, reject_sensitive=True)
            for item in files
        ]


class CodingPlan(BaseModel):
    """Structured implementation plan produced before code changes are applied."""

    model_config = ConfigDict(extra="forbid")

    plan_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    summary: str = Field(min_length=1, max_length=4000)
    primary_objective: str = Field(default="", max_length=2000)
    expected_result: str = Field(default="", max_length=2000)
    objectives: list[str] = Field(default_factory=list)
    implementation_steps: list[CodingPlanStep] = Field(default_factory=list)
    affected_files: list[str] = Field(default_factory=list)
    uncertain_files: list[str] = Field(default_factory=list)
    reusable_components: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    technical_considerations: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    required_approvals: list[str] = Field(default_factory=list)
    verification_strategy: str = Field(default="", max_length=2000)
    acceptance_criteria: list[str] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    migration_required: bool = False
    tests_needed: list[str] = Field(default_factory=list)
    approval_required: bool = True

    @field_validator("affected_files", "uncertain_files")
    @classmethod
    def validate_affected_files(cls, files: list[str]) -> list[str]:
        return [
            validate_safe_relative_path(item, allow_empty=False, reject_sensitive=True)
            for item in files
        ]


class CodeChange(BaseModel):
    """Proposed file modification restricted to the authorized repository workspace."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(min_length=1, max_length=1024)
    operation: CodeChangeOperation
    change_summary: str = Field(min_length=1, max_length=2000)
    diff_ref: str = Field(default="", max_length=16_000)
    validation_status: ChangeValidationStatus = ChangeValidationStatus.PROPOSED

    @field_validator("file_path")
    @classmethod
    def validate_change_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=True)


class FileRelevanceCategory(StrEnum):
    """Relevance classification for selected repository files (Step 18.3)."""

    PRIMARY = "primary"
    DEPENDENCY = "dependency"
    TEST = "test"
    CONFIGURATION = "configuration"
    DOCUMENTATION = "documentation"
    REFERENCE = "reference"
    UNCERTAIN = "uncertain"


class RelationshipConfidence(StrEnum):
    """Epistemic confidence level for file or dependency relationships."""

    CONFIRMED = "confirmed"
    INFERRED = "inferred"
    UNKNOWN = "unknown"


class FileSelectionStatus(StrEnum):
    """Final selection disposition of a candidate file."""

    SELECTED = "selected"
    EXCLUDED = "excluded"
    UNCERTAIN = "uncertain"


class RepositoryStructureSummary(BaseModel):
    """Framework-agnostic repository structure summary derived from indexed metadata."""

    model_config = ConfigDict(extra="forbid")

    repository_id: str
    indexed: bool = False
    partial_index: bool = False
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    directories: list[str] = Field(default_factory=list)
    app_boundaries: list[str] = Field(default_factory=list)
    backend_modules: list[str] = Field(default_factory=list)
    frontend_modules: list[str] = Field(default_factory=list)
    config_files: list[str] = Field(default_factory=list)
    entry_points: list[str] = Field(default_factory=list)
    api_routes: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    serializers_and_schemas: list[str] = Field(default_factory=list)
    services: list[str] = Field(default_factory=list)
    ui_components: list[str] = Field(default_factory=list)
    state_management: list[str] = Field(default_factory=list)
    tests: list[str] = Field(default_factory=list)
    manifests: list[str] = Field(default_factory=list)
    documentation: list[str] = Field(default_factory=list)
    unavailable_reasons: list[str] = Field(default_factory=list)


class RepositorySymbolReference(BaseModel):
    """Grounded symbol-level reference inside a selected repository file."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    symbol_name: str = Field(min_length=1, max_length=512)
    symbol_type: str = Field(default="symbol", max_length=64)
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=1, ge=1)
    retrieval_source: str = "hybrid"
    evidence_ref: str = ""

    @field_validator("file_path")
    @classmethod
    def validate_symbol_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=False)

    @field_validator("end_line")
    @classmethod
    def validate_line_range(cls, v: int, info: Any) -> int:
        start = info.data.get("start_line", 1)
        return max(v, start)


class RepositoryDependency(BaseModel):
    """Directed relationship between two repository files/modules."""

    model_config = ConfigDict(extra="forbid")

    source_file: str
    target_file: str
    relationship_type: str = Field(min_length=1, max_length=64)
    confidence: RelationshipConfidence = RelationshipConfidence.INFERRED
    evidence_ref: str = ""

    @field_validator("source_file", "target_file")
    @classmethod
    def validate_dep_paths(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=False)


class RepositoryFileCandidate(BaseModel):
    """Scored and categorized candidate file produced by RepositoryFileSelector."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    relevance_category: FileRelevanceCategory
    relevance_score: float = Field(ge=0.0, le=1.0)
    selection_reason: str = Field(min_length=1, max_length=1000)
    evidence_refs: list[RepositoryContextRef] = Field(default_factory=list)
    associated_plan_steps: list[str] = Field(default_factory=list)
    confidence: RelationshipConfidence = RelationshipConfidence.CONFIRMED
    selection_status: FileSelectionStatus = FileSelectionStatus.SELECTED
    score_breakdown: dict[str, float] = Field(default_factory=dict)

    @field_validator("file_path")
    @classmethod
    def validate_candidate_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=True)


class RepositoryFileSelection(BaseModel):
    """Evidence-backed file selection output for a CodingTask."""

    model_config = ConfigDict(extra="forbid")

    repository_id: str
    agent_run_id: str
    selected_files: list[RepositoryFileCandidate] = Field(default_factory=list)
    excluded_files: list[RepositoryFileCandidate] = Field(default_factory=list)
    selection_summary: str = ""
    unresolved_questions: list[str] = Field(default_factory=list)
    selection_complete: bool = True


class ContextSnippet(BaseModel):
    """Bounded, secret-scrubbed code snippet included in RepositoryContextPackage."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    symbol_name: str = ""
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=1, ge=1)
    content: str = ""
    char_count: int = Field(default=0, ge=0)
    retrieval_source: str = "hybrid"

    @field_validator("file_path")
    @classmethod
    def validate_snippet_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=True)


class ImpactSummary(BaseModel):
    """Dependency and blast-radius impact analysis summary."""

    model_config = ConfigDict(extra="forbid")

    directly_affected: list[str] = Field(default_factory=list)
    dependents: list[str] = Field(default_factory=list)
    related_tests: list[str] = Field(default_factory=list)
    shared_caution_components: list[str] = Field(default_factory=list)
    integration_boundaries: list[str] = Field(default_factory=list)
    regression_areas: list[str] = Field(default_factory=list)
    circular_dependencies: list[list[str]] = Field(default_factory=list)


class RepositoryContextPackage(BaseModel):
    """Bounded, verified repository context bundle prepared for future coding stages."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    repository_id: str
    plan_id: str
    task_summary: str
    plan_steps: list[CodingPlanStep] = Field(default_factory=list)
    repository_structure: RepositoryStructureSummary
    selected_files: list[RepositoryFileCandidate] = Field(default_factory=list)
    symbol_references: list[RepositorySymbolReference] = Field(default_factory=list)
    dependencies: list[RepositoryDependency] = Field(default_factory=list)
    impact_summary: ImpactSummary = Field(default_factory=ImpactSummary)
    snippets: list[ContextSnippet] = Field(default_factory=list)
    related_tests: list[str] = Field(default_factory=list)
    configuration_references: list[str] = Field(default_factory=list)
    context_completeness: str = Field(default="complete", max_length=32)
    context_budget_chars: int = Field(default=12_000, ge=500)
    used_chars: int = Field(default=0, ge=0)
    truncated: bool = False
    omitted_files: list[str] = Field(default_factory=list)
    truncation_reason: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    evidence_refs: list[RepositoryContextRef] = Field(default_factory=list)


MAX_GENERATED_CONTENT_BYTES = 128 * 1024
MAX_PATCH_CONTENT_BYTES = 128 * 1024


class GenerationStatus(StrEnum):
    """Explicit lifecycle/validation status for generated changes and patches (Step 18.4)."""

    GENERATED = "generated"
    STRUCTURALLY_VALIDATED = "structurally_validated"
    READY_FOR_REVIEW = "ready_for_review"
    REJECTED = "rejected"
    CONTEXT_INSUFFICIENT = "context_insufficient"
    FAILED = "failed"


class CodeGenerationRequest(BaseModel):
    """Typed request scoping LLM code generation to an approved plan step."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=64)
    agent_run_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=36, max_length=64)
    plan_id: str = Field(min_length=1, max_length=64)
    plan_step_id: str = Field(min_length=1, max_length=64)
    instruction: str = Field(min_length=1, max_length=16_000)
    repository_context_ref: str = Field(default="", max_length=256)
    constraints: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    base_snapshots: dict[str, str] = Field(default_factory=dict)


class GeneratedCodeChange(BaseModel):
    """Single generated code modification and isolated unified diff artifact."""

    model_config = ConfigDict(extra="forbid")

    change_id: str = Field(min_length=1, max_length=64)
    file_path: str = Field(min_length=1, max_length=1024)
    operation: CodeChangeOperation
    change_summary: str = Field(min_length=1, max_length=2000)
    implementation_rationale: str = Field(default="", max_length=2000)
    generated_content: str = Field(default="", max_length=MAX_GENERATED_CONTENT_BYTES)
    patch_content: str = Field(default="", max_length=MAX_PATCH_CONTENT_BYTES)
    base_content_hash: str = Field(default="", max_length=128)
    related_plan_steps: list[str] = Field(default_factory=list)
    source_evidence_refs: list[RepositoryContextRef] = Field(default_factory=list)
    validation_status: GenerationStatus = GenerationStatus.GENERATED
    warnings: list[str] = Field(default_factory=list)

    @field_validator("file_path")
    @classmethod
    def validate_generated_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=True)

    @field_validator("generated_content", "patch_content")
    @classmethod
    def reject_nul_bytes(cls, v: str) -> str:
        if "\x00" in v:
            raise ValueError("Generated content or patch must not contain NUL bytes.")
        return v


class GeneratedCodeArtifact(BaseModel):
    """Isolated bundle of generated code changes (never applied to workspace)."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=36, max_length=64)
    generation_status: GenerationStatus = GenerationStatus.GENERATED
    changes: list[GeneratedCodeChange] = Field(default_factory=list)
    generation_summary: str = ""
    unresolved_issues: list[str] = Field(default_factory=list)
    context_completeness: str = "complete"
    functional_verification_pending: bool = True
    created_at: datetime = Field(default_factory=_utcnow)


class PatchValidationResult(BaseModel):
    """Result of structural, path, base-hash, and syntax validation on a patch."""

    model_config = ConfigDict(extra="forbid")

    change_id: str
    is_valid: bool
    validation_status: GenerationStatus
    validation_errors: list[str] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)
    affected_paths: list[str] = Field(default_factory=list)
    base_reference: str = ""
    base_hash_verified: bool = False
    validation_summary: str = ""


class CodeGenerationResult(BaseModel):
    """Consolidated Step 18.4 code generation and review-readiness outcome."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    agent_run_id: str
    repository_id: str
    generation_status: GenerationStatus
    generated_artifact_ref: str = ""
    generated_changes: list[GeneratedCodeChange] = Field(default_factory=list)
    validation_results: list[PatchValidationResult] = Field(default_factory=list)
    unresolved_issues: list[str] = Field(default_factory=list)
    functional_verification_pending: bool = True
    summary: str = ""


class CodingAgentState(BaseModel):
    """Structured domain state serialized inside AgentState.metadata['coding_agent']."""

    model_config = ConfigDict(extra="forbid")

    task: CodingTask
    understanding: TaskUnderstanding | None = None
    clarification: ClarificationResult | None = None
    repository_context_refs: list[RepositoryContextRef] = Field(default_factory=list)
    repository_analysis: RepositoryAnalysis | None = None
    repository_structure: RepositoryStructureSummary | None = None
    file_selection: RepositoryFileSelection | None = None
    context_package: RepositoryContextPackage | None = None
    context_package_validated: bool = False
    context_degraded: bool = False
    context_degraded_reason: str | None = None
    current_plan: CodingPlan | None = None
    plan_validated: bool = False
    plan_validation_errors: list[str] = Field(default_factory=list)
    current_stage: CodingTaskStatus = CodingTaskStatus.SUBMITTED
    relevant_files: list[str] = Field(default_factory=list)
    proposed_changes: list[CodeChange] = Field(default_factory=list)
    mcp_execution_refs: list[str] = Field(default_factory=list)
    sandbox_execution_refs: list[str] = Field(default_factory=list)
    test_report_refs: list[dict[str, Any]] = Field(default_factory=list)
    generated_artifact: GeneratedCodeArtifact | None = None
    patch_validation_results: list[PatchValidationResult] = Field(default_factory=list)
    generation_result: CodeGenerationResult | None = None
    functional_verification_pending: bool = True
    iteration_count: int = Field(default=0, ge=0)
    max_iterations: int = Field(default=3, ge=1, le=10)
    approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    errors: list[dict[str, str]] = Field(default_factory=list)
    final_summary: str = ""


class CodingAgentResult(BaseModel):
    """Final structured result returned by the Coding Agent workflow."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    agent_run_id: str
    repository_id: str
    task_status: CodingTaskStatus
    implementation_summary: str
    understanding: TaskUnderstanding | None = None
    clarification: ClarificationResult | None = None
    plan: CodingPlan | None = None
    file_selection: RepositoryFileSelection | None = None
    context_package: RepositoryContextPackage | None = None
    generated_artifact: GeneratedCodeArtifact | None = None
    patch_validation_results: list[PatchValidationResult] = Field(default_factory=list)
    generation_result: CodeGenerationResult | None = None
    functional_verification_pending: bool = True
    changed_files: list[CodeChange] = Field(default_factory=list)
    verification_results: list[dict[str, Any]] = Field(default_factory=list)
    unresolved_issues: list[str] = Field(default_factory=list)
    approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    iteration_count: int = 0
