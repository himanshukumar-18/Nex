"""
NEX Agent Runtime — Version 1 API Request and Response Schemas.

Pydantic models defining strict validation contracts for inter-service communication
between Django Backend and FastAPI Agent Runtime.
"""

from typing import Any

from pydantic import BaseModel, Field


class ServicePingRequest(BaseModel):
    """Payload sent by Django to verify inter-service connectivity and credentials."""

    message: str = Field(..., min_length=1, max_length=256, description="Test message")
    client_service: str = Field(default="django-backend", min_length=1, max_length=64)


class ServicePingResponse(BaseModel):
    """Response returned to Django upon successful service ping."""

    status: str = Field(default="ok")
    service: str = Field(default="nex-agent-runtime")
    echo_message: str
    timestamp: str


class AgentTaskRequest(BaseModel):
    """Contract for initiating or verifying agent task execution requests from Django."""

    task_id: str = Field(..., min_length=1, max_length=64, description="Unique task identifier")
    action: str = Field(..., min_length=1, max_length=64, description="Action to perform")
    parameters: dict[str, Any] = Field(default_factory=dict, description="Action-specific parameters")


class AgentTaskResponse(BaseModel):
    """Contract returned for agent task requests."""

    task_id: str
    status: str
    result: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Phase 2: Internal Execution Coordinator Schemas
# ---------------------------------------------------------------------------


class ExecutionRequestSchema(BaseModel):
    """Payload dispatched by Django to request workflow execution."""

    run_id: str | None = Field(default=None, description="AgentRun UUID (optional if provided in URL path)")
    command: str = Field(..., min_length=1, max_length=32, description="Target command")
    task_description: str = Field(default="", max_length=10000, description="Task prompt")
    target_path: str = Field(default="", max_length=512, description="Target relative path")
    repository_id: str | None = Field(default=None, description="Repository UUID")
    commit_sha: str | None = Field(default=None, max_length=40, description="Commit SHA")
    config: dict[str, Any] = Field(default_factory=dict, description="Execution parameters")
    timeout_seconds: float | None = Field(default=None, ge=1.0, le=1800.0, description="Execution timeout")
    dispatch_id: str | None = Field(default=None, max_length=64, description="Idempotency identifier")

    @classmethod
    def validate_target_path(cls, v: str) -> str:
        clean = v.strip()
        if ".." in clean or clean.startswith("/"):
            raise ValueError("Target path must be relative without directory traversal (..).")
        return clean


class ExecutionResponseSchema(BaseModel):
    """Acknowledgement returned when an execution request is accepted."""

    run_id: str
    status: str = "accepted"
    attempt_id: str
    command: str
    message: str = "Execution started."


class ExecutionStatusSchema(BaseModel):
    """Status details returned for an active execution."""

    run_id: str
    attempt_id: str
    status: str
    command: str
    started_at: float | None = None
    cancellation_requested: bool = False


class ExecutionCancelResponseSchema(BaseModel):
    """Acknowledgement returned for an execution cancellation request."""

    run_id: str
    status: str = "cancellation_requested"
    message: str = "Cancellation signal delivered."


class ExecutionResumeRequestSchema(BaseModel):
    """Payload dispatched by Django when human approval decision is rendered."""

    approved: bool = Field(..., description="Whether human reviewer approved or rejected the action")
    reason: str = Field(default="", max_length=1000, description="Optional explanation for decision")
    actor_id: str = Field(default="", max_length=64, description="User ID of human reviewer")
    command: str = Field(default="inspect", max_length=32, description="Workflow command name")
    explicit_risk_acknowledged: bool = Field(
        default=False,
        description="Explicit acknowledgement for risk-sensitive coding operations",
    )
    allow_deletions: bool = Field(
        default=False,
        description="Explicit acknowledgement for file deletion operations",
    )
    extra_decision: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional Step 18.7 review/delivery decision fields",
    )


class ExecutionResumeResponseSchema(BaseModel):
    """Acknowledgement returned when an execution resumption request is processed."""

    run_id: str
    status: str
    attempt_id: str | None = None
    message: str


# ---------------------------------------------------------------------------
# Step 14: Repository Intelligence Schemas
# ---------------------------------------------------------------------------


class RepoIndexRequestSchema(BaseModel):
    """Payload dispatched by Django or CLI to initiate repository indexing."""

    repository_id: str = Field(..., description="Repository UUID")
    file_samples: list[dict[str, Any]] = Field(default_factory=list, description="File samples with paths and content")
    manifests: dict[str, str] = Field(default_factory=dict, description="Manifest files mapping path to text")
    file_inventory: list[str] = Field(default_factory=list, description="List of relative file paths")
    existing_hashes: dict[str, str] = Field(default_factory=dict, description="Existing file content hashes")
    existing_chunk_hashes: list[str] = Field(
        default_factory=list,
        description="Existing chunk content hashes in DB with matching embedding model/dimensions",
    )
    inventory_complete: bool = Field(
        default=False,
        description="True only when file_inventory spans the full repository tree and deletions may be pruned",
    )
    reindex: bool = Field(default=False, description="Whether to perform full reindexing")
    commit_sha: str = Field(default="", max_length=64, description="Commit SHA")
    branch: str = Field(default="", max_length=255, description="Branch name")
    correlation_id: str | None = Field(default=None, description="Correlation ID")


class RepoIndexResponseSchema(BaseModel):
    """Acknowledgement returned when a repository indexing request is processed."""

    repository_id: str
    status: str
    message: str = "Indexing operation completed or in progress."
    files_indexed: int = 0
    files_unchanged: int = 0
    files_deleted: int = 0
    total_symbols: int = 0
    total_chunks: int = 0
    chunks_embedded: int = 0
    chunks_reused: int = 0
    chunks_skipped_empty: int = 0
    embedding_model: str = ""
    embedding_dimensions: int = 0
    error_message: str | None = None
    summary: dict[str, Any] = Field(default_factory=dict)


class EmbedQueryRequestSchema(BaseModel):
    """Internal request payload to embed a repository search query via LLMProvider."""

    query: str = Field(..., min_length=1, max_length=4000, description="Query string to embed")
    correlation_id: str | None = Field(default=None, description="Correlation ID")


class EmbedQueryResponseSchema(BaseModel):
    """Dense query vector generated by the centralized LLMProvider embeddings client."""

    embedding: list[float]
    model: str
    dimensions: int
    provider: str


