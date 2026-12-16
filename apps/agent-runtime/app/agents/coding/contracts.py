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
    re.compile(r"\.(pem|key|p12|pfx|jks|keystore|kdbx)$", re.IGNORECASE),
    re.compile(
        r"(^|/)(id_rsa|id_ed25519|id_ecdsa|id_dsa|secrets|\.ssh|\.aws|\.gnupg|\.nex|\.nex-meta)(/|$|\.)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(^|/)(\.(npmrc|pypirc|netrc|git-credentials)|credentials\.json|.*service[_-]?account.*\.json|firebase.*adminsdk.*\.json)$",
        re.IGNORECASE,
    ),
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
    commit_sha: str = Field(default="", max_length=128)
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
MAX_OPERATION_BATCH_SIZE = 50
MAX_FILE_OPERATION_BYTES = MAX_GENERATED_CONTENT_BYTES


class FileOperationStatus(StrEnum):
    """Per-file controlled workspace operation outcome (Step 18.5)."""

    PENDING = "pending"
    APPLIED = "applied"
    FAILED = "failed"
    SKIPPED = "skipped"
    REJECTED = "rejected"
    ROLLED_BACK = "rolled_back"


class BatchOperationStatus(StrEnum):
    """Overall status for a controlled workspace operation batch (Step 18.5)."""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    PARTIAL_FAILURE = "partial_failure"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ROLLED_BACK = "rolled_back"


class ApprovalScope(StrEnum):
    """Explicit scope preventing plan, patch, and delivery approvals from crossing boundaries."""

    PLAN = "plan"
    PATCH = "patch"
    DELIVERY = "delivery"


class RiskSensitiveCategory(StrEnum):
    """High-risk repository change classifications requiring explicit approval."""

    FILE_DELETION = "file_deletion"
    DATABASE_MIGRATION = "database_migration"
    DEPENDENCY_MANIFEST = "dependency_manifest"
    LOCKFILE = "lockfile"
    CI_CD_CONFIG = "ci_cd_config"
    AUTH_AUTHORIZATION = "auth_authorization"
    INFRASTRUCTURE_CONFIG = "infrastructure_config"


class PatchApprovalRecord(BaseModel):
    """Bound human approval artifact authorizing specific repository file mutations."""

    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1, max_length=64)
    approval_scope: ApprovalScope = ApprovalScope.PATCH
    user_id: str = Field(min_length=1, max_length=128)
    repository_id: str = Field(min_length=36, max_length=64)
    agent_run_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    plan_id: str = Field(min_length=1, max_length=64)
    artifact_id: str = Field(min_length=1, max_length=64)
    approved: bool
    approved_change_hashes: dict[str, str] = Field(default_factory=dict)
    approved_base_hashes: dict[str, str] = Field(default_factory=dict)
    risk_sensitive_categories: list[RiskSensitiveCategory] = Field(default_factory=list)
    explicit_risk_acknowledged: bool = False
    allow_deletions: bool = False
    actor_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="", max_length=1000)
    decided_at: datetime = Field(default_factory=_utcnow)
    expires_at: datetime | None = None
    revoked: bool = False

    @field_validator("repository_id")
    @classmethod
    def validate_patch_approval_repo(cls, v: str) -> str:
        clean = v.strip().lower()
        if not _UUID_RE.fullmatch(clean):
            raise ValueError("repository_id must be a canonical UUID.")
        return clean


class FileOperationRequest(BaseModel):
    """Controlled, validated repository workspace write request (Step 18.5)."""

    model_config = ConfigDict(extra="forbid")

    operation_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    agent_run_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=36, max_length=64)
    change_id: str = Field(min_length=1, max_length=64)
    file_path: str = Field(min_length=1, max_length=1024)
    operation: CodeChangeOperation
    patch_ref: str = Field(min_length=1, max_length=128)
    patch_hash: str = Field(min_length=16, max_length=128)
    generated_content: str = Field(default="", max_length=MAX_FILE_OPERATION_BYTES)
    patch_content: str = Field(min_length=1, max_length=MAX_PATCH_CONTENT_BYTES)
    expected_base_hash: str = Field(default="", max_length=128)
    approval_ref: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128)

    @field_validator("repository_id")
    @classmethod
    def validate_op_repo(cls, v: str) -> str:
        clean = v.strip().lower()
        if not _UUID_RE.fullmatch(clean):
            raise ValueError("repository_id must be a canonical UUID.")
        return clean

    @field_validator("file_path")
    @classmethod
    def validate_op_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=True)

    @field_validator("generated_content", "patch_content")
    @classmethod
    def validate_no_nul_bytes(cls, v: str) -> str:
        if "\x00" in v:
            raise ValueError("File operation content or patch must not contain NUL bytes.")
        return v


class FileOperationResult(BaseModel):
    """Accurate outcome of a single controlled repository file operation (Step 18.5)."""

    model_config = ConfigDict(extra="forbid")

    operation_id: str
    change_id: str
    file_path: str
    operation: CodeChangeOperation
    status: FileOperationStatus
    previous_hash: str = ""
    resulting_hash: str = ""
    bytes_written: int = Field(default=0, ge=0)
    idempotency_key: str = ""
    reused_idempotent_result: bool = False
    rolled_back: bool = False
    error_code: str = ""
    error_summary: str = Field(default="", max_length=1000)


class WorkspaceOperationBatch(BaseModel):
    """Bounded batch of controlled repository workspace mutations (Step 18.5)."""

    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=36, max_length=64)
    agent_run_id: str = Field(min_length=1, max_length=64)
    operations: list[FileOperationRequest] = Field(
        default_factory=list,
        max_length=MAX_OPERATION_BATCH_SIZE,
    )
    results: list[FileOperationResult] = Field(default_factory=list)
    batch_status: BatchOperationStatus = BatchOperationStatus.PENDING
    rollback_attempted: bool = False
    rollback_succeeded: bool = False
    created_at: datetime = Field(default_factory=_utcnow)
    completed_at: datetime | None = None

    @field_validator("repository_id")
    @classmethod
    def validate_batch_repo(cls, v: str) -> str:
        clean = v.strip().lower()
        if not _UUID_RE.fullmatch(clean):
            raise ValueError("repository_id must be a canonical UUID.")
        return clean


class WorkspaceOperationAudit(BaseModel):
    """Sanitized audit record for every attempted workspace file operation (Step 18.5)."""

    model_config = ConfigDict(extra="forbid")

    operation_id: str
    user_id: str
    repository_id: str
    agent_run_id: str
    task_id: str
    file_path: str
    operation: CodeChangeOperation
    approval_status: ApprovalStatus
    approval_ref: str = ""
    patch_ref: str = ""
    patch_hash: str = ""
    previous_hash: str = ""
    resulting_hash: str = ""
    status: FileOperationStatus
    error_code: str = ""
    error_summary: str = Field(default="", max_length=512)
    timestamp: datetime = Field(default_factory=_utcnow)


class WorkspaceVerificationReport(BaseModel):
    """Post-write non-executing workspace integrity & confinement verification report."""

    model_config = ConfigDict(extra="forbid")

    repository_id: str
    agent_run_id: str
    task_id: str
    workspace_verified: bool
    expected_files_present: list[str] = Field(default_factory=list)
    deleted_files_absent: list[str] = Field(default_factory=list)
    verified_hashes: dict[str, str] = Field(default_factory=dict)
    unexpected_paths_modified: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    summary: str = ""
    functional_verification_pending: bool = True


class VerificationStatus(StrEnum):
    """Explicit outcome states for Step 18.6 functional verification runs."""

    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    VERIFICATION_UNAVAILABLE = "verification_unavailable"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    ERROR = "error"


class FailureCategory(StrEnum):
    """Failure classification taxonomy produced by FailureAnalysisEngine."""

    IMPLEMENTATION_BUG = "implementation_bug"
    REGRESSION = "regression"
    TEST_FAILURE = "test_failure"
    SYNTAX_OR_IMPORT_ERROR = "syntax_or_import_error"
    DEPENDENCY_ISSUE = "dependency_issue"
    ENVIRONMENT_ISSUE = "environment_issue"
    CONFIGURATION_ISSUE = "configuration_issue"
    TIMEOUT = "timeout"
    INFRASTRUCTURE_FAILURE = "infrastructure_failure"
    UNKNOWN = "unknown"


class VerificationCommandRecord(BaseModel):
    """Structured record of one isolated sandbox command execution."""

    model_config = ConfigDict(extra="forbid")

    execution_id: str = ""
    runtime_profile: str
    command_profile: str
    argv: list[str] = Field(default_factory=list)
    status: str
    exit_code: int | None = None
    duration_ms: float | None = None
    timed_out: bool = False
    oom_killed: bool = False
    report_status: str = "unavailable"
    framework: str = ""
    total_tests: int | None = None
    passed_tests: int | None = None
    failed_tests: int | None = None
    skipped_tests: int | None = None
    error_count: int | None = None
    failures: list[dict[str, Any]] = Field(default_factory=list)
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    truncated_output: bool = False
    error_code: str = ""
    error_message: str = ""
    cleanup_status: str = "pending"


class FunctionalVerificationResult(BaseModel):
    """Step 18.6 functional verification report bound to workspace revision and patch hashes."""

    model_config = ConfigDict(extra="forbid")

    verification_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    agent_run_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=36, max_length=64)
    attempt_number: int = Field(ge=0)
    verification_status: VerificationStatus
    workspace_source: str = "coding_workspace"
    workspace_revision: str = ""
    applied_patch_hashes: dict[str, str] = Field(default_factory=dict)
    command_profiles_executed: list[str] = Field(default_factory=list)
    executions: list[VerificationCommandRecord] = Field(default_factory=list)
    sandbox_execution_ids: list[str] = Field(default_factory=list)
    total_tests: int | None = None
    passed_tests: int | None = None
    failed_tests: int | None = None
    skipped_tests: int | None = None
    error_count: int | None = None
    duration_ms: float | None = None
    failure_signature: str = ""
    unavailable_reason: str = ""
    summary: str = ""
    created_at: datetime = Field(default_factory=_utcnow)

    @field_validator("repository_id")
    @classmethod
    def validate_verification_repo(cls, v: str) -> str:
        clean = v.strip().lower()
        if not _UUID_RE.fullmatch(clean):
            raise ValueError("repository_id must be a canonical UUID.")
        return clean


class FailureAnalysisReport(BaseModel):
    """Structured failure diagnosis separating confirmed evidence from hypotheses."""

    model_config = ConfigDict(extra="forbid")

    analysis_id: str = Field(min_length=1, max_length=64)
    verification_id: str = Field(min_length=1, max_length=64)
    attempt_number: int = Field(ge=0)
    category: FailureCategory = FailureCategory.UNKNOWN
    repair_appropriate: bool = False
    non_repairable_reason: str = ""
    confirmed_root_cause: str = ""
    hypotheses: list[str] = Field(default_factory=list)
    affected_files: list[str] = Field(default_factory=list)
    failed_tests: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    recommended_repair_strategy: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    created_at: datetime = Field(default_factory=_utcnow)


class RepairAttemptRecord(BaseModel):
    """Bounded audit entry for one repair generation -> approval -> apply -> reverify cycle."""

    model_config = ConfigDict(extra="forbid")

    attempt_number: int = Field(ge=1)
    verification_id: str = ""
    analysis_id: str = ""
    failure_signature: str = ""
    repair_artifact_id: str = ""
    patch_hashes: dict[str, str] = Field(default_factory=dict)
    approval_id: str = ""
    approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    applied_operation_ids: list[str] = Field(default_factory=list)
    applied: bool = False
    reverification_status: VerificationStatus = VerificationStatus.PENDING
    status: str = Field(default="proposed", max_length=64)
    summary: str = ""
    created_at: datetime = Field(default_factory=_utcnow)


class ReviewStatus(StrEnum):
    """Developer review lifecycle states (Step 18.7)."""

    PENDING = "pending"
    READY_FOR_REVIEW = "ready_for_review"
    AWAITING_REVIEW = "awaiting_review"
    CHANGES_REQUESTED = "changes_requested"
    APPROVED = "approved"
    REJECTED = "rejected"
    STALE = "stale"


class DeliveryMode(StrEnum):
    """Developer-selected delivery target after review."""

    REVIEW_ONLY = "review_only"
    COMMIT_ONLY = "commit_only"
    PUSH_AND_PR = "push_and_pr"


class DeliveryAction(StrEnum):
    """Allowlisted atomic Git delivery actions (never arbitrary shell commands)."""

    CREATE_BRANCH = "create_branch"
    STAGE_CHANGES = "stage_changes"
    CREATE_COMMIT = "create_commit"
    PUSH_BRANCH = "push_branch"
    CREATE_PULL_REQUEST = "create_pull_request"


class DeliveryStatus(StrEnum):
    """Explicit Git delivery lifecycle states."""

    NOT_STARTED = "not_started"
    REVIEW_ONLY = "review_only"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    IN_PROGRESS = "in_progress"
    BRANCH_CREATED = "branch_created"
    STAGED = "staged"
    COMMITTED = "committed"
    PUSHED = "pushed"
    PR_CREATED = "pr_created"
    COMPLETED = "completed"
    CONFLICT = "conflict"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class ReviewComment(BaseModel):
    """Untrusted developer review comment (general, file-scoped, or line-scoped)."""

    model_config = ConfigDict(extra="forbid")

    comment_id: str = Field(min_length=1, max_length=64)
    reviewer_id: str = Field(min_length=1, max_length=128)
    file_path: str = Field(default="", max_length=1024)
    line_number: int | None = Field(default=None, ge=1)
    body: str = Field(min_length=1, max_length=4000)
    created_at: datetime = Field(default_factory=_utcnow)

    @field_validator("file_path")
    @classmethod
    def validate_comment_file_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=True, reject_sensitive=True)


class ReviewDiffFile(BaseModel):
    """Bounded, secret-scrubbed file diff entry inside DeveloperReviewPackage."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(min_length=1, max_length=1024)
    operation: CodeChangeOperation
    is_binary: bool = False
    is_renamed: bool = False
    previous_path: str = ""
    base_hash: str = ""
    resulting_hash: str = ""
    patch_hash: str = ""
    additions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    unified_diff: str = ""
    diff_truncated: bool = False
    summary: str = ""

    @field_validator("file_path")
    @classmethod
    def validate_diff_path(cls, v: str) -> str:
        return validate_safe_relative_path(v, allow_empty=False, reject_sensitive=True)


class DeveloperReviewPackage(BaseModel):
    """Immutable-per-revision developer review bundle bound to verified workspace hashes."""

    model_config = ConfigDict(extra="forbid")

    review_id: str = Field(min_length=1, max_length=64)
    revision_number: int = Field(default=1, ge=1)
    task_id: str = Field(min_length=1, max_length=64)
    agent_run_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=36, max_length=64)
    base_commit_sha: str = ""
    workspace_revision: str = ""
    review_digest: str = Field(min_length=16, max_length=128)
    review_status: ReviewStatus = ReviewStatus.READY_FOR_REVIEW
    summary: str = ""
    recommendation: str = "ready_for_delivery"
    applied_patch_refs: list[str] = Field(default_factory=list)
    changed_files: list[ReviewDiffFile] = Field(default_factory=list)
    added_count: int = Field(default=0, ge=0)
    modified_count: int = Field(default=0, ge=0)
    deleted_count: int = Field(default=0, ge=0)
    total_diff_lines: int = Field(default=0, ge=0)
    diff_truncated: bool = False
    verification_summary: dict[str, Any] = Field(default_factory=dict)
    repair_history: list[dict[str, Any]] = Field(default_factory=list)
    risk_sensitive_categories: list[RiskSensitiveCategory] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    comments: list[ReviewComment] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_utcnow)


class ReviewRevisionRecord(BaseModel):
    """Historical audit entry for each developer review revision."""

    model_config = ConfigDict(extra="forbid")

    revision_number: int = Field(ge=1)
    review_id: str
    review_digest: str
    review_status: ReviewStatus
    comments_count: int = 0
    feedback_summary: str = ""
    decided_by: str = ""
    decided_at: datetime = Field(default_factory=_utcnow)


class DeliveryApprovalRecord(BaseModel):
    """Explicit human approval bound to user, repo, run, review revision, digest, and base SHA."""

    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1, max_length=64)
    approval_scope: ApprovalScope = ApprovalScope.DELIVERY
    user_id: str = Field(min_length=1, max_length=128)
    actor_id: str = Field(min_length=1, max_length=128)
    repository_id: str = Field(min_length=36, max_length=64)
    agent_run_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    review_id: str = Field(min_length=1, max_length=64)
    review_revision: int = Field(ge=1)
    review_digest: str = Field(min_length=16, max_length=128)
    expected_base_sha: str = ""
    delivery_mode: DeliveryMode = DeliveryMode.PUSH_AND_PR
    approved_actions: list[DeliveryAction] = Field(default_factory=list)
    branch_name: str = Field(min_length=1, max_length=160)
    commit_message: str = Field(min_length=1, max_length=2000)
    pr_title: str = Field(default="", max_length=256)
    pr_body: str = Field(default="", max_length=16_000)
    approved: bool
    reason: str = Field(default="", max_length=1000)
    decided_at: datetime = Field(default_factory=_utcnow)
    expires_at: datetime | None = None
    revoked: bool = False

    @field_validator("repository_id")
    @classmethod
    def validate_delivery_repo(cls, v: str) -> str:
        clean = v.strip().lower()
        if not _UUID_RE.fullmatch(clean):
            raise ValueError("repository_id must be a canonical UUID.")
        return clean


class GitOperationRecord(BaseModel):
    """Idempotent audit record of a single Git delivery action."""

    model_config = ConfigDict(extra="forbid")

    operation_id: str
    idempotency_key: str
    action: DeliveryAction
    status: str
    branch_name: str = ""
    base_sha: str = ""
    tree_sha: str = ""
    commit_sha: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    detail: str = ""
    timestamp: datetime = Field(default_factory=_utcnow)


class GitConflictReport(BaseModel):
    """Structured conflict diagnostic returned when remote or base state diverged."""

    model_config = ConfigDict(extra="forbid")

    conflict_type: str
    message: str
    branch_name: str = ""
    expected_base_sha: str = ""
    actual_remote_sha: str = ""
    conflicting_files: list[str] = Field(default_factory=list)


class GitDeliveryResult(BaseModel):
    """Consolidated Step 18.7 Git delivery outcome (distinguishing commit, push, and PR)."""

    model_config = ConfigDict(extra="forbid")

    delivery_id: str
    delivery_mode: DeliveryMode
    delivery_status: DeliveryStatus
    review_id: str = ""
    review_revision: int = 0
    review_digest: str = ""
    branch_name: str = ""
    base_sha: str = ""
    tree_sha: str = ""
    commit_sha: str = ""
    push_status: str = "not_pushed"
    pr_number: int | None = None
    pr_url: str = ""
    operations: list[GitOperationRecord] = Field(default_factory=list)
    conflict: GitConflictReport | None = None
    error_summary: str = ""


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
    plan_approval_ref: str = ""
    patch_approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    patch_approval_record: PatchApprovalRecord | None = None
    consumed_approval_ids: list[str] = Field(default_factory=list)
    applied_operation_ids: list[str] = Field(default_factory=list)
    workspace_batch: WorkspaceOperationBatch | None = None
    operation_audit_records: list[WorkspaceOperationAudit] = Field(default_factory=list)
    workspace_verification: WorkspaceVerificationReport | None = None
    patches_applied: bool = False
    functional_verification_pending: bool = True
    planned_verification_profiles: list[dict[str, str]] = Field(default_factory=list)
    verification_status: VerificationStatus = VerificationStatus.PENDING
    verification_results_history: list[FunctionalVerificationResult] = Field(default_factory=list)
    latest_verification: FunctionalVerificationResult | None = None
    failure_analyses: list[FailureAnalysisReport] = Field(default_factory=list)
    repair_attempts: list[RepairAttemptRecord] = Field(default_factory=list)
    repair_attempt_count: int = Field(default=0, ge=0)
    max_repair_attempts: int = Field(default=2, ge=0, le=5)
    sandbox_executions_used: int = Field(default=0, ge=0)
    max_sandbox_executions: int = Field(default=6, ge=1, le=20)
    seen_failure_signatures: list[str] = Field(default_factory=list)
    seen_repair_patch_hashes: list[str] = Field(default_factory=list)
    pending_repair_artifact: GeneratedCodeArtifact | None = None
    pending_repair_validation_results: list[PatchValidationResult] = Field(default_factory=list)
    repair_approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    repair_approval_record: PatchApprovalRecord | None = None
    repair_exhausted: bool = False
    repair_stop_reason: str = ""
    review_revision: int = Field(default=0, ge=0)
    review_status: ReviewStatus = ReviewStatus.PENDING
    review_package: DeveloperReviewPackage | None = None
    review_history: list[ReviewRevisionRecord] = Field(default_factory=list)
    review_comments: list[ReviewComment] = Field(default_factory=list)
    pending_review_feedback: str = ""
    delivery_mode: DeliveryMode = DeliveryMode.REVIEW_ONLY
    delivery_status: DeliveryStatus = DeliveryStatus.NOT_STARTED
    delivery_branch_name: str = ""
    delivery_commit_message: str = ""
    delivery_pr_title: str = ""
    delivery_pr_body: str = ""
    delivery_approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    delivery_approval_record: DeliveryApprovalRecord | None = None
    git_operations: list[GitOperationRecord] = Field(default_factory=list)
    git_delivery_result: GitDeliveryResult | None = None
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
    patch_approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    patch_approval_record: PatchApprovalRecord | None = None
    workspace_batch: WorkspaceOperationBatch | None = None
    operation_audit_records: list[WorkspaceOperationAudit] = Field(default_factory=list)
    workspace_verification: WorkspaceVerificationReport | None = None
    patches_applied: bool = False
    functional_verification_pending: bool = True
    changed_files: list[CodeChange] = Field(default_factory=list)
    verification_results: list[dict[str, Any]] = Field(default_factory=list)
    verification_status: VerificationStatus = VerificationStatus.PENDING
    latest_verification: FunctionalVerificationResult | None = None
    verification_results_history: list[FunctionalVerificationResult] = Field(default_factory=list)
    failure_analyses: list[FailureAnalysisReport] = Field(default_factory=list)
    repair_attempts: list[RepairAttemptRecord] = Field(default_factory=list)
    repair_attempt_count: int = 0
    max_repair_attempts: int = 2
    sandbox_executions_used: int = 0
    repair_exhausted: bool = False
    repair_stop_reason: str = ""
    review_revision: int = 0
    review_status: ReviewStatus = ReviewStatus.PENDING
    review_package: DeveloperReviewPackage | None = None
    review_history: list[ReviewRevisionRecord] = Field(default_factory=list)
    delivery_mode: DeliveryMode = DeliveryMode.REVIEW_ONLY
    delivery_status: DeliveryStatus = DeliveryStatus.NOT_STARTED
    delivery_approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    delivery_approval_record: DeliveryApprovalRecord | None = None
    git_operations: list[GitOperationRecord] = Field(default_factory=list)
    git_delivery_result: GitDeliveryResult | None = None
    unresolved_issues: list[str] = Field(default_factory=list)
    approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED
    iteration_count: int = 0
