"""
NEX Agent Runtime — Reusable Hybrid RAG Evidence Retriever (Step 15).

Coordinates query embedding via the centralized LLMProvider and executes
internal hybrid search (PostgreSQL pgvector + FTS + Reciprocal Rank Fusion)
against the Django Backend, returning bounded, prompt-injection-hardened
evidence bundles for LangGraph workflows.
"""

from __future__ import annotations

import inspect
import logging
import re
from typing import Any

from app.agents.llm_provider import llm_provider
from app.core.http_client import get_http_client_instance
from pydantic import BaseModel, Field

logger = logging.getLogger("agent_runtime.repo_intelligence.retriever")

DEFAULT_RAG_LIMIT = 8
DEFAULT_RAG_MAX_CONTEXT_CHARS = 12_000


class RetrievedEvidenceItem(BaseModel):
    """Single bounded evidence hit returned by hybrid repository retrieval."""

    id: str = ""
    chunk_id: str | None = None
    symbol_id: str | None = None
    result_type: str = "chunk"
    file_path: str
    name: str = ""
    qualified_name: str = ""
    kind: str = ""
    start_line: int = 1
    end_line: int = 1
    snippet: str = ""
    score: float = 0.0
    rrf_score: float | None = None
    similarity_score: float | None = None
    cosine_distance: float | None = None
    fts_score: float | None = None
    retrieval_source: str = "hybrid"
    retrieval_sources: list[str] = Field(default_factory=list)
    language: str = ""
    dependencies: dict[str, list[str]] = Field(default_factory=dict)


class RetrievalBundle(BaseModel):
    """Structured RAG retrieval output with explicit degradation and error metadata."""

    repository_id: str
    query: str
    mode_requested: str = "hybrid"
    mode_used: str = "hybrid"
    degraded: bool = False
    degraded_reason: str | None = None
    error: str | None = None
    method_status: dict[str, Any] = Field(default_factory=dict)
    items: list[RetrievedEvidenceItem] = Field(default_factory=list)
    context_chars: int = 0
    formatted_context: str = ""


def _sanitize_attr(val: str) -> str:
    """Sanitize XML-like tag attributes to prevent tag/quote breakout."""
    return re.sub(r'["<>\r\n]+', "_", val or "").strip()


def _sanitize_untrusted_body(text: str) -> str:
    """Prevent untrusted repository text from prematurely closing boundary tags."""
    if not text:
        return ""
    return re.sub(
        r"</\s*untrusted_file_content\s*>",
        "</untrusted_file_content_escaped>",
        text,
        flags=re.IGNORECASE,
    )


def format_untrusted_evidence_context(
    items: list[RetrievedEvidenceItem],
    *,
    max_chars: int = DEFAULT_RAG_MAX_CONTEXT_CHARS,
) -> tuple[str, int]:
    """
    Assemble bounded LLM prompt context wrapping every retrieved snippet inside
    strict ``<untrusted_file_content>`` security boundaries.
    """
    if not items:
        return "", 0

    blocks: list[str] = []
    used = 0
    budget = max(500, int(max_chars))

    for item in items:
        safe_path = _sanitize_attr(item.file_path)
        safe_symbol = _sanitize_attr(item.qualified_name or item.name)
        safe_source = _sanitize_attr(item.retrieval_source or "hybrid")
        body = _sanitize_untrusted_body(item.snippet)

        attrs = f'path="{safe_path}" lines="{int(item.start_line)}-{int(item.end_line)}" source="{safe_source}"'
        if safe_symbol:
            attrs += f' symbol="{safe_symbol}"'

        dep_lines = ""
        imports = (item.dependencies or {}).get("imports") or []
        if imports:
            dep_lines = f"[imports: {', '.join(_sanitize_attr(x) for x in imports[:4])}]\n"

        block = f"<untrusted_file_content {attrs}>\n{dep_lines}{body}\n</untrusted_file_content>"
        if blocks and used + len(block) + 2 > budget:
            break
        if not blocks and len(block) > budget:
            # Ensure even single large snippet respects strict budget
            allowed_body = max(100, budget - 160)
            block = (
                f"<untrusted_file_content {attrs}>\n"
                f"{dep_lines}{body[:allowed_body]}...\n</untrusted_file_content>"
            )
        blocks.append(block)
        used += len(block) + (2 if len(blocks) > 1 else 0)

    joined = "\n\n".join(blocks)
    return joined, len(joined)


async def retrieve_repository_evidence(
    *,
    repository_id: str,
    query: str,
    run_id: str | None = None,
    mode: str = "hybrid",
    search_type: str = "all",
    symbol_type: str = "",
    path_prefix: str = "",
    language: str = "",
    limit: int = DEFAULT_RAG_LIMIT,
    max_context_chars: int = DEFAULT_RAG_MAX_CONTEXT_CHARS,
    include_dependencies: bool = True,
    client: Any | None = None,
) -> RetrievalBundle:
    """
    Retrieve grounded repository evidence via embeddings + Django pgvector hybrid search.

    Guarantees:
    - Never silently substitutes lexical results when mode=='semantic' fails.
    - Reports explicit degraded state when semantic embedding fails under mode=='hybrid'.
    - Wraps formatted code context inside `<untrusted_file_content>` prompt-injection tags.
    """
    clean_query = (query or "").strip()
    if not clean_query:
        return RetrievalBundle(
            repository_id=str(repository_id),
            query="",
            mode_requested=mode,
            mode_used="none",
            degraded=True,
            degraded_reason="Empty search query provided to retriever.",
            error="Empty query",
        )

    query_vector: list[float] | None = None
    semantic_error: str | None = None

    if mode in ("hybrid", "semantic") and search_type != "symbol":
        try:
            query_vector = llm_provider.embed_query(clean_query)
        except Exception as exc:
            semantic_error = str(exc)
            logger.warning(
                "Query embedding failed for repo %s retrieval: %s",
                repository_id,
                semantic_error,
            )
            if mode == "semantic":
                return RetrievalBundle(
                    repository_id=str(repository_id),
                    query=clean_query,
                    mode_requested="semantic",
                    mode_used="failed",
                    degraded=True,
                    degraded_reason=f"Semantic query embedding failed: {semantic_error}",
                    error=semantic_error,
                    method_status={
                        "semantic": {"attempted": True, "available": False, "hits": 0, "error": semantic_error},
                        "lexical": {"attempted": False, "available": False, "hits": 0, "error": None},
                    },
                )

    payload: dict[str, Any] = {
        "query": clean_query,
        "query_vector": query_vector,
        "semantic_error": semantic_error,
        "mode": mode,
        "type": search_type,
        "symbol_type": symbol_type,
        "path": path_prefix,
        "language": language,
        "limit": limit,
        "max_context_chars": max_context_chars,
        "include_dependencies": include_dependencies,
    }
    if run_id:
        payload["run_id"] = str(run_id)

    try:
        http_client = client or await get_http_client_instance()
        resp = await http_client.post(
            f"/api/v1/internal/repositories/{repository_id}/search/",
            json=payload,
        )
    except Exception as exc:
        err_msg = f"Internal repository search transport error: {exc}"
        logger.warning("%s [repo_id=%s]", err_msg, repository_id)
        return RetrievalBundle(
            repository_id=str(repository_id),
            query=clean_query,
            mode_requested=mode,
            mode_used="failed",
            degraded=True,
            degraded_reason=err_msg,
            error=err_msg,
            method_status={
                "semantic": {"attempted": query_vector is not None, "available": False, "hits": 0, "error": semantic_error},
                "lexical": {"attempted": True, "available": False, "hits": 0, "error": err_msg},
            },
        )

    if resp.status_code != 200:
        err_msg = f"Internal repository search failed (HTTP {resp.status_code}): {resp.text[:250]}"
        logger.warning("%s [repo_id=%s]", err_msg, repository_id)
        return RetrievalBundle(
            repository_id=str(repository_id),
            query=clean_query,
            mode_requested=mode,
            mode_used="failed",
            degraded=True,
            degraded_reason=err_msg,
            error=err_msg,
        )

    data = resp.json()
    if inspect.iscoroutine(data):
        data = await data

    raw_results = data.get("results", []) if isinstance(data, dict) else []
    items = [RetrievedEvidenceItem.model_validate(r) for r in raw_results if isinstance(r, dict)]
    formatted_context, context_chars = format_untrusted_evidence_context(
        items, max_chars=max_context_chars
    )

    return RetrievalBundle(
        repository_id=str(repository_id),
        query=clean_query,
        mode_requested=data.get("retrieval_mode", mode),
        mode_used=data.get("retrieval_mode_used", mode),
        degraded=bool(data.get("degraded", False)),
        degraded_reason=data.get("degraded_reason"),
        error=None,
        method_status=data.get("method_status", {}),
        items=items,
        context_chars=context_chars,
        formatted_context=formatted_context,
    )
