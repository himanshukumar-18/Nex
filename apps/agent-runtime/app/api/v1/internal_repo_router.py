"""
NEX Agent Runtime — Internal Repository Intelligence Router (Step 14).

Provides authenticated internal endpoints for Django Backend to trigger
and coordinate repository intelligence operations:
  - POST /api/v1/internal/repositories/{repository_id}/index/
  - POST /api/v1/internal/repositories/impact/
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from app.agents.llm_provider import llm_provider
from app.agents.repo_intelligence.impact import analyze_change_impact
from app.agents.repo_intelligence.indexer import repository_indexer
from app.agents.repo_intelligence.schemas import (
    ExtractedDependency,
    ImpactReport,
)
from app.api.v1.schemas import (
    EmbedQueryRequestSchema,
    EmbedQueryResponseSchema,
    RepoIndexRequestSchema,
    RepoIndexResponseSchema,
)
from fastapi import APIRouter, HTTPException, Path, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

logger = logging.getLogger("agent_runtime.api.internal_repo")

internal_repo_router = APIRouter(prefix="/internal/repositories", tags=["Internal Repositories"])


def _validate_repo_uuid(repo_id: str) -> None:
    try:
        UUID(repo_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid repository_id format '{repo_id}'. Must be a valid UUIDv4.",
        ) from exc


class ImpactAnalysisRequest(BaseModel):
    target_component: str
    dependencies: list[dict[str, Any]] = Field(default_factory=list)
    file_inventory: list[str] = Field(default_factory=list)
    max_depth: int = 3


@internal_repo_router.post(
    "/{repository_id}/index/",
    response_model=RepoIndexResponseSchema,
    status_code=status.HTTP_200_OK,
    summary="Index repository intelligence",
)
@internal_repo_router.post(
    "/{repository_id}/index",
    response_model=RepoIndexResponseSchema,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def index_repository(
    payload: RepoIndexRequestSchema,
    repository_id: str = Path(..., description="Repository UUID"),
) -> JSONResponse:
    """
    Trigger progressive incremental indexing across repository files.
    Extracts AST symbols, chunk embeddings, architecture layers, and dependencies.
    """
    _validate_repo_uuid(repository_id)
    res = await repository_indexer.index_repository(
        repository_id=repository_id,
        file_samples=payload.file_samples,
        manifests=payload.manifests,
        file_inventory=payload.file_inventory,
        existing_hashes=payload.existing_hashes,
        existing_chunk_hashes=payload.existing_chunk_hashes,
        inventory_complete=payload.inventory_complete,
        reindex=payload.reindex,
        commit_sha=payload.commit_sha,
        branch=payload.branch,
        correlation_id=payload.correlation_id or "",
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=res)


@internal_repo_router.post(
    "/embed-query/",
    response_model=EmbedQueryResponseSchema,
    status_code=status.HTTP_200_OK,
    summary="Generate query embedding vector",
)
@internal_repo_router.post(
    "/embed-query",
    response_model=EmbedQueryResponseSchema,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def embed_query(payload: EmbedQueryRequestSchema) -> JSONResponse:
    """
    Generate a dense query embedding via the centralized LLMProvider for Django hybrid search.
    """
    meta = llm_provider.get_embedding_metadata()
    vector = llm_provider.embed_query(payload.query)
    response = EmbedQueryResponseSchema(
        embedding=vector,
        model=str(meta["model"]),
        dimensions=len(vector),
        provider=str(meta["provider"]),
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=response.model_dump())


@internal_repo_router.post(
    "/impact/",
    response_model=ImpactReport,
    status_code=status.HTTP_200_OK,
    summary="Analyze change blast radius impact",
)
@internal_repo_router.post(
    "/impact",
    response_model=ImpactReport,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
async def compute_impact(payload: ImpactAnalysisRequest) -> JSONResponse:
    """
    Calculate downstream blast radius for a modified file or symbol.
    """
    deps = [ExtractedDependency(**d) for d in payload.dependencies]
    res = analyze_change_impact(
        target_component=payload.target_component,
        all_dependencies=deps,
        file_inventory=payload.file_inventory,
        max_depth=payload.max_depth,
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=res.model_dump())
