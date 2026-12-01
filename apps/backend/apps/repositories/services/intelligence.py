"""
NEX Repositories — Repository Intelligence Persistence & Query Service (Step 14).

Handles database persistence of indexing batches, AST symbols, dependencies,
semantic code chunks with pgvector embeddings, and provides hybrid search
and change impact analysis strictly isolated by repository ownership.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from apps.repositories.models import (
    CodeChunk,
    CodeDependency,
    CodeSymbol,
    IndexedFile,
    Repository,
    RepositoryIndex,
)
from django.conf import settings
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pgvector.django import CosineDistance

logger = logging.getLogger("apps.repositories.intelligence")

DEFAULT_RRF_K = 60
DEFAULT_MAX_CONTEXT_CHARS = 24_000
_SYMBOL_KINDS = {"function", "class", "method", "module", "interface", "variable"}
_VALID_RETRIEVAL_MODES = {"hybrid", "semantic", "lexical"}


def _expected_embedding_dimensions() -> int:
    return int(getattr(settings, "EMBEDDING_DIMENSIONS", 1536) or 1536)


def _expected_embedding_model() -> str:
    return str(getattr(settings, "EMBEDDING_MODEL", "text-embedding-3-small") or "text-embedding-3-small")


def _validate_vector(vector: Any, expected_dims: int | None = None) -> list[float]:
    """Validate that an embedding vector has exact dimensions and finite float values."""
    dims = expected_dims or _expected_embedding_dimensions()
    if not isinstance(vector, (list, tuple)):
        raise ValueError(f"Expected vector list/tuple, got {type(vector).__name__}.")
    if len(vector) != dims:
        raise ValueError(f"Embedding dimension mismatch: expected {dims}, got {len(vector)}.")
    validated: list[float] = []
    for idx, val in enumerate(vector):
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite value in embedding at index {idx}.")
        validated.append(fval)
    return validated


def _extract_query_tokens(query: str) -> list[str]:
    """Extract clean alphanumeric/identifier tokens from query for lexical matching."""
    raw_tokens = re.findall(r"[A-Za-z0-9_./:-]+", query)
    seen: set[str] = set()
    tokens: list[str] = []
    for tok in raw_tokens:
        low = tok.lower().strip("./:-")
        if len(low) >= 2 and low not in seen:
            seen.add(low)
            tokens.append(tok.strip("./:-"))
        if "_" in tok:
            for sub in tok.split("_"):
                sub_low = sub.lower()
                if len(sub_low) >= 2 and sub_low not in seen:
                    seen.add(sub_low)
                    tokens.append(sub)
    return tokens[:12]


def get_reusable_chunk_hashes(
    repository: Repository,
    *,
    embedding_model: str | None = None,
    embedding_dimensions: int | None = None,
) -> set[str]:
    """
    Return content_hashes of non-excluded chunks in PostgreSQL that already have
    valid non-null embeddings matching the active embedding model and dimensions.
    """
    target_model = embedding_model or _expected_embedding_model()
    target_dims = embedding_dimensions or _expected_embedding_dimensions()
    qs = CodeChunk.objects.filter(
        repository=repository,
        indexed_file__is_excluded=False,
        embedding__isnull=False,
    ).exclude(content_hash="")
    qs = qs.filter(
        Q(embedding_dimensions=target_dims) | Q(embedding_dimensions__isnull=True),
        Q(embedding_model=target_model) | Q(embedding_model=""),
    )
    return set(qs.values_list("content_hash", flat=True))


def get_existing_file_hashes_for_indexing(
    repository: Repository,
    *,
    embedding_model: str | None = None,
    embedding_dimensions: int | None = None,
) -> dict[str, str]:
    """
    Return {path: content_hash} for files that are cleanly indexed AND have complete,
    up-to-date embeddings on their non-empty chunks. Files missing embeddings or
    having stale embedding model/dimensions are excluded so incremental runs
    automatically backfill them while reusing valid unchanged chunk embeddings.
    """
    target_model = embedding_model or _expected_embedding_model()
    target_dims = embedding_dimensions or _expected_embedding_dimensions()

    file_rows = list(
        IndexedFile.objects.filter(repository=repository, is_excluded=False, is_binary=False)
        .exclude(content_hash="")
        .values_list("id", "path", "content_hash")
    )
    if not file_rows:
        return {}

    stale_or_missing_file_ids = set(
        CodeChunk.objects.filter(
            repository=repository,
            indexed_file_id__in=[row[0] for row in file_rows],
        )
        .filter(
            Q(embedding__isnull=True)
            | (~Q(embedding_dimensions=target_dims) & ~Q(embedding_dimensions__isnull=True))
            | (~Q(embedding_model=target_model) & ~Q(embedding_model=""))
        )
        .exclude(content__regex=r"^\s*$")
        .values_list("indexed_file_id", flat=True)
    )

    return {
        path: content_hash
        for file_id, path, content_hash in file_rows
        if file_id not in stale_or_missing_file_ids
    }


@transaction.atomic
def save_repository_index_batch(
    repository: Repository,
    batch_data: dict[str, Any],
) -> RepositoryIndex:
    """
    Persist an intelligence indexing batch from Agent Runtime into PostgreSQL.
    Upserts indexed files, symbols, chunks with validated vector embeddings,
    reuses unchanged chunk vectors where flagged, and guards deleted-file pruning
    with inventory_complete.
    """
    latest_index = (
        RepositoryIndex.objects.filter(repository=repository)
        .order_by("-index_version")
        .first()
    )
    next_version = (latest_index.index_version + 1) if latest_index else 1

    requested_status = str(batch_data.get("status") or RepositoryIndex.Status.READY).lower()
    commit_sha = batch_data.get("commit_sha", "")
    branch = batch_data.get("branch", "")
    discovery_summary = batch_data.get("discovery_summary", {})
    correlation_id = batch_data.get("correlation_id", "")
    batch_embed_model = str(batch_data.get("embedding_model") or _expected_embedding_model())
    batch_embed_dims = int(batch_data.get("embedding_dimensions") or _expected_embedding_dimensions())

    if requested_status == RepositoryIndex.Status.FAILED:
        total_indexed_in_db = IndexedFile.objects.filter(repository=repository).count()
        total_symbols_in_db = CodeSymbol.objects.filter(repository=repository).count()
        total_chunks_in_db = CodeChunk.objects.filter(repository=repository).count()
        failed_index = RepositoryIndex.objects.create(
            repository=repository,
            status=RepositoryIndex.Status.FAILED,
            index_version=next_version,
            commit_sha=commit_sha,
            branch=branch,
            total_files=batch_data.get("total_files", total_indexed_in_db),
            indexed_files=total_indexed_in_db,
            total_symbols=total_symbols_in_db,
            total_chunks=total_chunks_in_db,
            discovery_summary=discovery_summary,
            error_message=str(batch_data.get("error_message") or "Repository indexing failed."),
            correlation_id=correlation_id,
            started_at=timezone.now(),
            completed_at=timezone.now(),
        )
        logger.warning(
            "Recorded FAILED RepositoryIndex v%d for %s: %s",
            next_version,
            repository.full_name,
            failed_index.error_message,
        )
        return failed_index

    # Create new index generation record
    repo_index = RepositoryIndex.objects.create(
        repository=repository,
        status=RepositoryIndex.Status.READY,
        index_version=next_version,
        commit_sha=commit_sha,
        branch=branch,
        total_files=batch_data.get("total_files", 0),
        indexed_files=batch_data.get("indexed_files", 0),
        total_symbols=batch_data.get("total_symbols", 0),
        total_chunks=batch_data.get("total_chunks", 0),
        discovery_summary=discovery_summary,
        correlation_id=correlation_id,
        started_at=timezone.now(),
        completed_at=timezone.now(),
    )

    # 1. Prune deleted files when inventory is confirmed complete (or not explicitly incomplete)
    inventory_complete_flag = batch_data.get("inventory_complete")
    deleted_paths = (
        batch_data.get("deleted_files", [])
        if inventory_complete_flag is not False
        else []
    )
    if deleted_paths:
        deleted_files_qs = IndexedFile.objects.filter(repository=repository, path__in=deleted_paths)
        deleted_file_ids = list(deleted_files_qs.values_list("id", flat=True))

        if deleted_file_ids:
            # Clean outgoing dependencies originating from deleted files
            CodeDependency.objects.filter(
                repository=repository, source_file_id__in=deleted_file_ids
            ).delete()
            # Update incoming dependencies targeting deleted files
            CodeDependency.objects.filter(
                repository=repository, target_file_id__in=deleted_file_ids
            ).update(target_file=None, is_internal=False)
            # Clean symbols & chunks belonging to deleted files
            CodeSymbol.objects.filter(
                repository=repository, indexed_file_id__in=deleted_file_ids
            ).delete()
            CodeChunk.objects.filter(
                repository=repository, indexed_file_id__in=deleted_file_ids
            ).delete()
            # Delete IndexedFile records (strictly repository-scoped)
            deleted_files_qs.delete()
            logger.info(
                "Pruned %d deleted files and dependent records for repo %s",
                len(deleted_file_ids),
                repository.full_name,
            )

    files_data = batch_data.get("files", [])
    file_map: dict[str, IndexedFile] = {}

    # Preload reusable embeddings keyed by content_hash BEFORE deleting file chunks
    reuse_hashes: set[str] = set()
    for f_info in files_data:
        for c_info in f_info.get("chunks", []):
            if c_info.get("reuse_existing_embedding") and c_info.get("content_hash"):
                reuse_hashes.add(str(c_info["content_hash"]))

    preserved_embeddings: dict[str, tuple[list[float], str, int]] = {}
    if reuse_hashes:
        existing_vec_qs = CodeChunk.objects.filter(
            repository=repository,
            content_hash__in=reuse_hashes,
            embedding__isnull=False,
        ).filter(
            Q(embedding_dimensions=batch_embed_dims) | Q(embedding_dimensions__isnull=True),
            Q(embedding_model=batch_embed_model) | Q(embedding_model=""),
        )
        for existing_chunk in existing_vec_qs:
            if existing_chunk.content_hash in preserved_embeddings:
                continue
            try:
                raw_vec = list(existing_chunk.embedding)
                valid_vec = _validate_vector(raw_vec, batch_embed_dims)
                preserved_embeddings[existing_chunk.content_hash] = (
                    valid_vec,
                    existing_chunk.embedding_model or batch_embed_model,
                    existing_chunk.embedding_dimensions or batch_embed_dims,
                )
            except Exception:
                continue

    for f_info in files_data:
        path = f_info.get("path", "")
        if not path:
            continue

        # Upsert IndexedFile
        indexed_file, _ = IndexedFile.objects.update_or_create(
            repository=repository,
            path=path,
            defaults={
                "repository_index": repo_index,
                "file_type": f_info.get("file_type", "code"),
                "language": f_info.get("language", ""),
                "size_bytes": f_info.get("size_bytes", 0),
                "content_hash": f_info.get("content_hash", ""),
                "is_binary": f_info.get("is_binary", False),
                "is_generated": f_info.get("is_generated", False),
                "is_excluded": f_info.get("is_excluded", False),
                "exclusion_reason": f_info.get("exclusion_reason", ""),
                "last_indexed_at": timezone.now(),
            },
        )
        file_map[path] = indexed_file

        # Clean existing symbols & chunks for this file
        CodeSymbol.objects.filter(indexed_file=indexed_file).delete()
        CodeChunk.objects.filter(indexed_file=indexed_file).delete()

        # Insert CodeSymbols
        created_symbols_map: dict[str, CodeSymbol] = {}
        for s_info in f_info.get("symbols", []):
            sym = CodeSymbol.objects.create(
                repository=repository,
                indexed_file=indexed_file,
                name=s_info.get("name", ""),
                qualified_name=s_info.get("qualified_name", ""),
                kind=s_info.get("kind", "function"),
                start_line=s_info.get("start_line", 1),
                end_line=s_info.get("end_line", 1),
                docstring=s_info.get("docstring", ""),
                content_hash=s_info.get("content_hash", ""),
                metadata=s_info.get("metadata", {}),
            )
            created_symbols_map[sym.qualified_name] = sym

        # Insert CodeChunks with dimension-validated embeddings or reused vectors
        for c_info in f_info.get("chunks", []):
            sym_name = c_info.get("symbol_name")
            matched_symbol = created_symbols_map.get(sym_name) if sym_name else None

            embedding_data = c_info.get("embedding")
            chunk_model = str(c_info.get("embedding_model") or batch_embed_model)
            chunk_dims = c_info.get("embedding_dimensions") or batch_embed_dims
            content_hash = str(c_info.get("content_hash") or "")

            stored_embedding: list[float] | None = None
            stored_model = ""
            stored_dims: int | None = None

            if embedding_data is not None:
                stored_embedding = _validate_vector(embedding_data, int(chunk_dims))
                stored_model = chunk_model
                stored_dims = len(stored_embedding)
            elif c_info.get("reuse_existing_embedding") and content_hash in preserved_embeddings:
                reused_vec, reused_model, reused_dims = preserved_embeddings[content_hash]
                stored_embedding = reused_vec
                stored_model = reused_model
                stored_dims = reused_dims

            CodeChunk.objects.create(
                repository=repository,
                indexed_file=indexed_file,
                symbol=matched_symbol,
                chunk_type=c_info.get("chunk_type", "code_block"),
                start_line=c_info.get("start_line", 1),
                end_line=c_info.get("end_line", 1),
                content=c_info.get("content", ""),
                content_hash=content_hash,
                language=c_info.get("language", ""),
                embedding=stored_embedding,
                embedding_model=stored_model,
                embedding_dimensions=stored_dims,
                metadata=c_info.get("metadata", {}),
            )

    # Insert / update dependencies
    # First, delete previous outgoing dependencies for processed files
    processed_file_ids = [f.id for f in file_map.values()]
    CodeDependency.objects.filter(source_file_id__in=processed_file_ids).delete()

    # Preload existing files for target resolution
    all_repo_files = {f.path: f for f in IndexedFile.objects.filter(repository=repository)}

    deps_data = batch_data.get("resolved_dependencies", [])
    for d_info in deps_data:
        src_path = d_info.get("source_file", "")
        source_f = file_map.get(src_path) or all_repo_files.get(src_path)
        if not source_f:
            continue

        tgt_path = d_info.get("target_file")
        target_f = all_repo_files.get(tgt_path) if tgt_path else None

        CodeDependency.objects.create(
            repository=repository,
            source_file=source_f,
            target_file=target_f,
            dependency_type=d_info.get("dependency_type", "import"),
            source_symbol=d_info.get("source_symbol", ""),
            target_symbol=d_info.get("target_symbol", ""),
            target_module=d_info.get("target_module", ""),
            is_internal=d_info.get("is_internal", True),
            confidence=d_info.get("confidence", "confirmed"),
        )

    # Reconcile true repository index totals from database records
    total_indexed_in_db = IndexedFile.objects.filter(repository=repository).count()
    total_symbols_in_db = CodeSymbol.objects.filter(repository=repository).count()
    total_chunks_in_db = CodeChunk.objects.filter(repository=repository).count()

    repo_index.indexed_files = total_indexed_in_db
    repo_index.total_symbols = total_symbols_in_db
    repo_index.total_chunks = total_chunks_in_db
    repo_index.save(update_fields=["indexed_files", "total_symbols", "total_chunks"])

    logger.info(
        "Successfully persisted repository index batch [repo=%s, v=%d, files=%d, total_indexed=%d, symbols=%d, chunks=%d]",
        repository.full_name,
        next_version,
        len(file_map),
        total_indexed_in_db,
        total_symbols_in_db,
        total_chunks_in_db,
    )
    return repo_index


def _truncate_excerpt(content: str, max_chars: int = 1200) -> str:
    """Trim chunk content cleanly on a boundary for bounded search/LLM snippets."""
    text = (content or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _normalize_search_filters(
    search_type: str = "all",
    symbol_type: str = "",
) -> tuple[str, str]:
    st = (search_type or "all").strip().lower()
    sym_kind = (symbol_type or "").strip().lower()
    if st in _SYMBOL_KINDS:
        sym_kind = sym_kind or st
        st = "symbol"
    elif st not in {"all", "symbol", "chunk"}:
        st = "all"
    return st, sym_kind


def semantic_search_repository_chunks(
    repository: Repository,
    query_vector: Sequence[float],
    *,
    path_prefix: str = "",
    language: str = "",
    symbol_type: str = "",
    limit: int = 20,
    max_distance: float | None = None,
) -> list[dict[str, Any]]:
    """
    Execute real PostgreSQL pgvector cosine similarity search over CodeChunk.embedding.
    Strictly scoped to the target repository and excludes excluded/binary files.
    """
    expected_dims = _expected_embedding_dimensions()
    validated_vec = _validate_vector(query_vector, expected_dims)

    qs = (
        CodeChunk.objects.filter(
            repository=repository,
            indexed_file__is_excluded=False,
            indexed_file__is_binary=False,
            embedding__isnull=False,
        )
        .filter(Q(embedding_dimensions=expected_dims) | Q(embedding_dimensions__isnull=True))
        .select_related("indexed_file", "symbol")
    )

    if path_prefix:
        qs = qs.filter(indexed_file__path__startswith=path_prefix)
    if language:
        qs = qs.filter(indexed_file__language__iexact=language)
    if symbol_type:
        qs = qs.filter(symbol__kind__iexact=symbol_type)

    qs = qs.annotate(distance=CosineDistance("embedding", validated_vec)).order_by(
        "distance", "indexed_file__path", "start_line"
    )

    candidate_limit = max(limit * 3, 30)
    hits: list[dict[str, Any]] = []
    rank = 0
    for chunk in qs[:candidate_limit]:
        dist = float(chunk.distance)
        if max_distance is not None and dist > max_distance:
            continue
        rank += 1
        similarity = max(0.0, min(1.0, 1.0 - dist))
        snippet = _truncate_excerpt(chunk.content, max_chars=900)
        hits.append(
            {
                "id": str(chunk.id),
                "chunk_id": str(chunk.id),
                "symbol_id": str(chunk.symbol_id) if chunk.symbol_id else None,
                "result_type": "chunk",
                "file_path": chunk.indexed_file.path,
                "name": chunk.symbol.name if chunk.symbol else "",
                "qualified_name": chunk.symbol.qualified_name if chunk.symbol else "",
                "kind": chunk.symbol.kind if chunk.symbol else chunk.chunk_type,
                "chunk_type": chunk.chunk_type,
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
                "language": chunk.language or chunk.indexed_file.language,
                "content": chunk.content,
                "snippet": snippet,
                "similarity_score": round(similarity, 6),
                "cosine_distance": round(dist, 6),
                "semantic_rank": rank,
                "retrieval_source": "semantic",
                "embedding_model": chunk.embedding_model or _expected_embedding_model(),
                "score": round(similarity, 6),
            }
        )
        if rank >= candidate_limit:
            break
    return hits


def lexical_search_repository_intelligence(
    repository: Repository,
    query: str,
    *,
    search_type: str = "all",
    symbol_type: str = "",
    path_prefix: str = "",
    language: str = "",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """
    Execute PostgreSQL Full-Text Search (SearchVector/SearchQuery/SearchRank with GIN)
    combined with exact identifier, symbol-name, and file-path scoring.
    Strictly isolated to target repository.
    """
    clean_query = (query or "").strip()
    effective_type, sym_kind = _normalize_search_filters(search_type, symbol_type)
    tokens = _extract_query_tokens(clean_query)
    clean_lower = clean_query.lower()

    candidate_limit = max(limit * 3, 30)
    raw_items: list[dict[str, Any]] = []

    # 1. PostgreSQL Full-Text + Exact Identifier/Path search across CodeChunk
    if effective_type in ("all", "chunk"):
        chunk_qs = CodeChunk.objects.filter(
            repository=repository,
            indexed_file__is_excluded=False,
            indexed_file__is_binary=False,
        ).select_related("indexed_file", "symbol")

        if path_prefix:
            chunk_qs = chunk_qs.filter(indexed_file__path__startswith=path_prefix)
        if language:
            chunk_qs = chunk_qs.filter(
                Q(language__iexact=language) | Q(indexed_file__language__iexact=language)
            )
        if sym_kind:
            chunk_qs = chunk_qs.filter(symbol__kind__iexact=sym_kind)

        if clean_query:
            search_vector = SearchVector("content", config="english")
            search_query = SearchQuery(clean_query, config="english", search_type="plain")
            lex_q = (
                Q(content_search=search_query)
                | Q(content__icontains=clean_query)
                | Q(indexed_file__path__icontains=clean_query)
                | Q(symbol__name__icontains=clean_query)
                | Q(symbol__qualified_name__icontains=clean_query)
            )
            for tok in tokens[:5]:
                lex_q |= Q(content__icontains=tok) | Q(indexed_file__path__icontains=tok)

            chunk_qs = (
                chunk_qs.annotate(
                    content_search=search_vector,
                    fts_rank=SearchRank(search_vector, search_query),
                )
                .filter(lex_q)
                .order_by("-fts_rank", "indexed_file__path", "start_line")
            )
        else:
            chunk_qs = chunk_qs.order_by("indexed_file__path", "start_line")

        for chunk in chunk_qs[:candidate_limit]:
            fts_val = float(getattr(chunk, "fts_rank", 0.0) or 0.0)
            path_lower = chunk.indexed_file.path.lower()
            sym_name = chunk.symbol.name if chunk.symbol else ""
            sym_qname = chunk.symbol.qualified_name if chunk.symbol else ""
            content_lower = (chunk.content or "").lower()

            exact_boost = 0.0
            if clean_lower:
                if clean_lower in path_lower:
                    exact_boost += 1.4
                if sym_name and sym_name.lower() == clean_lower:
                    exact_boost += 1.6
                elif sym_name and clean_lower in sym_name.lower():
                    exact_boost += 0.9
                elif sym_qname and clean_lower in sym_qname.lower():
                    exact_boost += 0.8
                if clean_lower in content_lower:
                    exact_boost += 0.7
            if tokens:
                token_hits = sum(
                    1 for t in tokens if t.lower() in content_lower or t.lower() in path_lower
                )
                exact_boost += min(1.0, token_hits * 0.2)

            lexical_score = round(fts_val + exact_boost + 0.1, 6)
            raw_items.append(
                {
                    "id": str(chunk.id),
                    "chunk_id": str(chunk.id),
                    "symbol_id": str(chunk.symbol_id) if chunk.symbol_id else None,
                    "result_type": "chunk",
                    "file_path": chunk.indexed_file.path,
                    "name": sym_name,
                    "qualified_name": sym_qname,
                    "kind": chunk.symbol.kind if chunk.symbol else chunk.chunk_type,
                    "chunk_type": chunk.chunk_type,
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "language": chunk.language or chunk.indexed_file.language,
                    "content": chunk.content,
                    "snippet": _truncate_excerpt(chunk.content, max_chars=900),
                    "fts_score": round(fts_val, 6),
                    "lexical_score": lexical_score,
                    "retrieval_source": "lexical",
                    "score": lexical_score,
                }
            )

    # 2. Symbol match search across CodeSymbol
    if effective_type in ("all", "symbol"):
        sym_qs = CodeSymbol.objects.filter(
            repository=repository,
            indexed_file__is_excluded=False,
            indexed_file__is_binary=False,
        ).select_related("indexed_file")

        if path_prefix:
            sym_qs = sym_qs.filter(indexed_file__path__startswith=path_prefix)
        if language:
            sym_qs = sym_qs.filter(indexed_file__language__iexact=language)
        if sym_kind:
            sym_qs = sym_qs.filter(kind__iexact=sym_kind)

        if clean_query:
            sym_q = (
                Q(name__icontains=clean_query)
                | Q(qualified_name__icontains=clean_query)
                | Q(docstring__icontains=clean_query)
                | Q(indexed_file__path__icontains=clean_query)
            )
            for tok in tokens[:5]:
                sym_q |= Q(name__icontains=tok) | Q(docstring__icontains=tok)
            sym_qs = sym_qs.filter(sym_q)

        matched_symbols = list(sym_qs[:candidate_limit])
        # Map symbols to existing CodeChunk if present so RRF fuses symbol+chunk hits seamlessly
        sym_chunk_map: dict[Any, CodeChunk] = {}
        if matched_symbols:
            for ch in CodeChunk.objects.filter(
                repository=repository, symbol_id__in=[s.id for s in matched_symbols]
            ).only("id", "symbol_id", "content", "chunk_type", "start_line", "end_line"):
                sym_chunk_map.setdefault(ch.symbol_id, ch)

        for sym in matched_symbols:
            name_lower = sym.name.lower()
            qname_lower = sym.qualified_name.lower()
            doc_lower = (sym.docstring or "").lower()
            exact_boost = 0.0
            if clean_lower:
                if name_lower == clean_lower:
                    exact_boost = 2.2
                elif clean_lower in name_lower:
                    exact_boost = 1.4
                elif clean_lower in qname_lower:
                    exact_boost = 1.1
                elif clean_lower in doc_lower:
                    exact_boost = 0.7
            if tokens:
                token_hits = sum(
                    1
                    for t in tokens
                    if t.lower() in name_lower or t.lower() in doc_lower
                )
                exact_boost += min(0.8, token_hits * 0.2)

            linked_chunk = sym_chunk_map.get(sym.id)
            snippet = f"{sym.kind} {sym.qualified_name}"
            if sym.docstring:
                snippet += f"\n{sym.docstring[:220]}"
            elif linked_chunk and linked_chunk.content:
                snippet = _truncate_excerpt(linked_chunk.content, max_chars=900)

            raw_items.append(
                {
                    "id": str(linked_chunk.id) if (linked_chunk and effective_type == "all") else str(sym.id),
                    "chunk_id": str(linked_chunk.id) if linked_chunk else None,
                    "symbol_id": str(sym.id),
                    "result_type": "symbol" if effective_type == "symbol" or not linked_chunk else "chunk",
                    "file_path": sym.indexed_file.path,
                    "name": sym.name,
                    "qualified_name": sym.qualified_name,
                    "kind": sym.kind,
                    "chunk_type": linked_chunk.chunk_type if linked_chunk else sym.kind,
                    "start_line": linked_chunk.start_line if linked_chunk else sym.start_line,
                    "end_line": linked_chunk.end_line if linked_chunk else sym.end_line,
                    "language": sym.indexed_file.language,
                    "content": linked_chunk.content if linked_chunk else snippet,
                    "snippet": snippet,
                    "fts_score": 0.0,
                    "lexical_score": round(exact_boost + 0.15, 6),
                    "retrieval_source": "lexical",
                    "score": round(exact_boost + 0.15, 6),
                }
            )

    # Deduplicate same canonical key keeping strongest lexical score
    dedup: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        key = (
            f"chunk:{item['chunk_id']}"
            if item.get("chunk_id") and effective_type != "symbol"
            else f"sym:{item.get('symbol_id') or item['id']}"
        )
        prev = dedup.get(key)
        if prev is None or item["lexical_score"] > prev["lexical_score"]:
            dedup[key] = item

    ranked = sorted(
        dedup.values(),
        key=lambda r: (-r["lexical_score"], r["file_path"], r["start_line"]),
    )
    for idx, item in enumerate(ranked, start=1):
        item["lexical_rank"] = idx
    return ranked


def _attach_dependency_context(
    repository: Repository,
    results: list[dict[str, Any]],
) -> None:
    """Enrich top hits with concise outgoing and incoming module dependency context."""
    paths = sorted({r["file_path"] for r in results if r.get("file_path")})
    if not paths:
        return

    deps = CodeDependency.objects.filter(repository=repository).filter(
        Q(source_file__path__in=paths) | Q(target_file__path__in=paths)
    ).select_related("source_file", "target_file")

    outgoing: dict[str, list[str]] = {}
    incoming: dict[str, list[str]] = {}
    for dep in deps:
        src = dep.source_file.path
        tgt = dep.target_file.path if dep.target_file else dep.target_module
        if src in paths and tgt:
            lst = outgoing.setdefault(src, [])
            if tgt not in lst and len(lst) < 6:
                lst.append(tgt)
        if dep.target_file and dep.target_file.path in paths:
            lst = incoming.setdefault(dep.target_file.path, [])
            if src not in lst and len(lst) < 6:
                lst.append(src)

    for hit in results:
        fp = hit["file_path"]
        hit["dependencies"] = {
            "imports": outgoing.get(fp, []),
            "imported_by": incoming.get(fp, []),
        }


def hybrid_search_repository_intelligence(
    repository: Repository,
    query: str,
    *,
    query_vector: Sequence[float] | None = None,
    semantic_error: str | None = None,
    mode: str = "hybrid",
    search_type: str = "all",
    symbol_type: str = "",
    path_prefix: str = "",
    language: str = "",
    limit: int = 20,
    max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    include_dependencies: bool = False,
    rrf_k: int = DEFAULT_RRF_K,
) -> dict[str, Any]:
    """
    Execute principled hybrid retrieval (pgvector cosine similarity + PostgreSQL FTS/lexical
    fused via Reciprocal Rank Fusion) with explicit degradation reporting and strict
    repository isolation.
    """
    clean_query = (query or "").strip()
    requested_mode = (mode or "hybrid").strip().lower()
    if requested_mode not in _VALID_RETRIEVAL_MODES:
        raise ValueError(f"Unsupported retrieval mode: {mode!r}")

    effective_type, sym_kind = _normalize_search_filters(search_type, symbol_type)
    bounded_limit = max(1, min(int(limit), 100))

    method_status: dict[str, dict[str, Any]] = {
        "semantic": {"attempted": False, "available": False, "hits": 0, "error": None},
        "lexical": {"attempted": False, "available": False, "hits": 0, "error": None},
    }

    semantic_hits: list[dict[str, Any]] = []
    lexical_hits: list[dict[str, Any]] = []

    run_semantic = requested_mode in ("hybrid", "semantic") and effective_type != "symbol"
    run_lexical = requested_mode in ("hybrid", "lexical")

    # 1. Semantic pgvector retrieval
    if run_semantic:
        method_status["semantic"]["attempted"] = True
        if semantic_error:
            method_status["semantic"]["error"] = semantic_error
        elif query_vector is None:
            method_status["semantic"]["error"] = "Query embedding vector was not provided."
        else:
            try:
                semantic_hits = semantic_search_repository_chunks(
                    repository=repository,
                    query_vector=query_vector,
                    path_prefix=path_prefix,
                    language=language,
                    symbol_type=sym_kind,
                    limit=bounded_limit,
                )
                method_status["semantic"]["available"] = True
                method_status["semantic"]["hits"] = len(semantic_hits)
            except Exception as exc:
                logger.warning(
                    "Semantic pgvector search failed for repo %s: %s",
                    repository.id,
                    exc,
                )
                method_status["semantic"]["error"] = str(exc)

    # Strict failure if semantic-only was explicitly requested and failed
    if requested_mode == "semantic" and not method_status["semantic"]["available"]:
        err = method_status["semantic"]["error"] or "Semantic retrieval unavailable."
        raise RuntimeError(err)

    # 2. Lexical PostgreSQL FTS + identifier retrieval
    if run_lexical:
        method_status["lexical"]["attempted"] = True
        try:
            lexical_hits = lexical_search_repository_intelligence(
                repository=repository,
                query=clean_query,
                search_type=effective_type,
                symbol_type=sym_kind,
                path_prefix=path_prefix,
                language=language,
                limit=bounded_limit,
            )
            method_status["lexical"]["available"] = True
            method_status["lexical"]["hits"] = len(lexical_hits)
        except Exception as exc:
            logger.warning(
                "Lexical FTS search failed for repo %s: %s",
                repository.id,
                exc,
            )
            method_status["lexical"]["error"] = str(exc)

    if requested_mode == "hybrid" and not method_status["semantic"]["available"] and not method_status["lexical"]["available"]:
        raise RuntimeError(
            f"All hybrid retrieval backends failed: semantic={method_status['semantic']['error']}; "
            f"lexical={method_status['lexical']['error']}"
        )
    if requested_mode == "lexical" and not method_status["lexical"]["available"]:
        raise RuntimeError(method_status["lexical"]["error"] or "Lexical retrieval failed.")

    # Determine actual mode and explicit degradation status (never silent)
    degraded = False
    degraded_reason: str | None = None
    actual_mode = requested_mode
    if requested_mode == "hybrid":
        sem_ok = method_status["semantic"]["available"]
        lex_ok = method_status["lexical"]["available"]
        if sem_ok and not lex_ok:
            actual_mode = "semantic"
            degraded = True
            degraded_reason = f"Lexical retrieval degraded: {method_status['lexical']['error']}"
        elif lex_ok and not sem_ok:
            actual_mode = "lexical"
            degraded = True
            degraded_reason = f"Semantic retrieval unavailable: {method_status['semantic']['error']}"
    elif requested_mode == "hybrid" and effective_type == "symbol":
        actual_mode = "lexical"

    # 3. Reciprocal Rank Fusion (RRF) + canonical span deduplication
    fused_by_key: dict[str, dict[str, Any]] = {}

    def _canonical_key(item: dict[str, Any]) -> str:
        if item.get("chunk_id") and effective_type != "symbol":
            return f"chunk:{item['chunk_id']}"
        if item.get("symbol_id"):
            return f"sym:{item['symbol_id']}"
        return f"span:{item['file_path']}:{item['start_line']}:{item['end_line']}"

    for item in semantic_hits:
        key = _canonical_key(item)
        sem_rank = int(item["semantic_rank"])
        rrf_contrib = 1.0 / (rrf_k + sem_rank)
        entry = fused_by_key.get(key)
        if entry is None:
            entry = dict(item)
            entry["retrieval_sources"] = ["semantic"]
            entry["rrf_score"] = rrf_contrib
            entry["lexical_rank"] = None
            entry["fts_score"] = 0.0
            entry["lexical_score"] = 0.0
            fused_by_key[key] = entry
        else:
            if "semantic" not in entry["retrieval_sources"]:
                entry["retrieval_sources"].append("semantic")
            entry["rrf_score"] += rrf_contrib
            entry["semantic_rank"] = sem_rank
            entry["similarity_score"] = item["similarity_score"]
            entry["cosine_distance"] = item["cosine_distance"]

    for item in lexical_hits:
        key = _canonical_key(item)
        lex_rank = int(item["lexical_rank"])
        rrf_contrib = 1.0 / (rrf_k + lex_rank)
        entry = fused_by_key.get(key)
        if entry is None:
            entry = dict(item)
            entry["retrieval_sources"] = ["lexical"]
            entry["rrf_score"] = rrf_contrib
            entry["semantic_rank"] = None
            entry["similarity_score"] = None
            entry["cosine_distance"] = None
            fused_by_key[key] = entry
        else:
            if "lexical" not in entry["retrieval_sources"]:
                entry["retrieval_sources"].append("lexical")
            entry["rrf_score"] += rrf_contrib
            entry["lexical_rank"] = lex_rank
            entry["fts_score"] = item.get("fts_score", 0.0)
            entry["lexical_score"] = item.get("lexical_score", 0.0)

    clean_lower = clean_query.lower()
    merged: list[dict[str, Any]] = []
    for entry in fused_by_key.values():
        sources = sorted(set(entry.get("retrieval_sources", [])))
        entry["retrieval_sources"] = sources
        if len(sources) > 1:
            entry["retrieval_source"] = "hybrid"
        elif sources:
            entry["retrieval_source"] = sources[0]

        # Small deterministic tie-breaker boost for exact identifier/symbol/path match
        tie_boost = 0.0
        if clean_lower:
            if (entry.get("name") or "").lower() == clean_lower:
                tie_boost += 0.005
            elif clean_lower in (entry.get("file_path") or "").lower():
                tie_boost += 0.003

        if requested_mode == "semantic" and entry.get("similarity_score") is not None:
            final_score = float(entry["similarity_score"])
        else:
            final_score = float(entry["rrf_score"]) + tie_boost

        entry["rrf_score"] = round(float(entry["rrf_score"]), 6)
        entry["score"] = round(final_score, 6)
        merged.append(entry)

    # Deduplicate overlapping spans within same file if one already captures the span
    merged.sort(key=lambda r: (-r["score"], -(len(r["retrieval_sources"])), r["file_path"], r["start_line"]))

    selected: list[dict[str, Any]] = []
    seen_spans: set[tuple[str, int, int]] = set()
    used_chars = 0
    char_budget = max(1000, int(max_context_chars))

    for hit in merged:
        span_key = (hit["file_path"], int(hit["start_line"]), int(hit["end_line"]))
        if span_key in seen_spans:
            continue
        snippet_text = hit.get("snippet") or ""
        if selected and used_chars + len(snippet_text) > char_budget:
            break
        seen_spans.add(span_key)
        used_chars += len(snippet_text)
        # Drop verbose full raw content unless explicitly bounded cleanly in snippet
        clean_hit = dict(hit)
        clean_hit.pop("content", None)
        selected.append(clean_hit)
        if len(selected) >= bounded_limit:
            break

    if include_dependencies and selected:
        _attach_dependency_context(repository, selected)

    return {
        "repository_id": str(repository.id),
        "query": clean_query,
        "retrieval_mode": requested_mode,
        "retrieval_mode_used": actual_mode,
        "degraded": degraded,
        "degraded_reason": degraded_reason,
        "method_status": method_status,
        "total": len(selected),
        "count": len(selected),
        "results": selected,
        "retrieval_summary": {
            "semantic_hits": len(semantic_hits),
            "lexical_hits": len(lexical_hits),
            "fused_total": len(selected),
            "context_chars": used_chars,
            "rrf_k": rrf_k,
        },
    }


def search_repository_intelligence(
    repository: Repository,
    query: str,
    *,
    query_vector: Sequence[float] | None = None,
    mode: str = "hybrid",
    search_type: str = "all",
    symbol_type: str = "",
    path_prefix: str = "",
    language: str = "",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """
    Backward-compatible search helper returning top ranked hit dicts.
    When query_vector is omitted, falls back transparently to lexical search.
    """
    effective_mode = "lexical" if query_vector is None and mode == "hybrid" else mode
    payload = hybrid_search_repository_intelligence(
        repository=repository,
        query=query,
        query_vector=query_vector,
        mode=effective_mode,
        search_type=search_type,
        symbol_type=symbol_type,
        path_prefix=path_prefix,
        language=language,
        limit=limit,
    )
    return list(payload["results"])


def get_repository_intelligence_overview(repository: Repository) -> dict[str, Any]:
    """
    Retrieve repository intelligence overview including architecture layers,
    vector embedding coverage, and summary metrics.
    """
    latest_index = (
        RepositoryIndex.objects.filter(repository=repository)
        .order_by("-index_version")
        .first()
    )

    embedded_chunks_count = CodeChunk.objects.filter(
        repository=repository,
        indexed_file__is_excluded=False,
        embedding__isnull=False,
    ).count()

    if not latest_index:
        return {
            "repository_id": str(repository.id),
            "repository_name": repository.name,
            "index_status": "not_indexed",
            "index_version": 0,
            "last_indexed_at": None,
            "total_files": 0,
            "total_symbols": 0,
            "total_chunks": 0,
            "embedded_chunks": 0,
            "embedding_model": _expected_embedding_model(),
            "embedding_dimensions": _expected_embedding_dimensions(),
            "error_message": None,
            "discovery_summary": {},
            "architecture_layers": [],
            "circular_dependencies": [],
        }

    summary = latest_index.discovery_summary or {}
    stats = summary.get("stats", {}) if isinstance(summary, dict) else {}
    return {
        "repository_id": str(repository.id),
        "repository_name": repository.name,
        "index_status": latest_index.status,
        "index_version": latest_index.index_version,
        "last_indexed_at": latest_index.completed_at,
        "total_files": latest_index.total_files,
        "total_symbols": latest_index.total_symbols,
        "total_chunks": latest_index.total_chunks,
        "embedded_chunks": embedded_chunks_count,
        "embedding_model": stats.get("embedding_model") or _expected_embedding_model(),
        "embedding_dimensions": stats.get("embedding_dimensions") or _expected_embedding_dimensions(),
        "error_message": latest_index.error_message or None,
        "discovery_summary": summary.get("structure", {}),
        "architecture_layers": summary.get("architecture_layers", []),
        "circular_dependencies": summary.get("circular_dependencies", []),
    }


def compute_repository_impact(
    repository: Repository,
    target_component: str,
    max_depth: int = 3,
) -> dict[str, Any]:
    """
    Perform change blast radius calculation using persisted dependency graph.
    """
    target_norm = target_component.replace("\\", "/").strip()
    target_stem = Path(target_norm).stem.lower()

    deps = CodeDependency.objects.filter(repository=repository).select_related(
        "source_file", "target_file"
    )

    reverse_deps: dict[str, set[str]] = {}
    evidence: list[dict[str, Any]] = []

    for dep in deps:
        src = dep.source_file.path
        tgt = dep.target_file.path if dep.target_file else None

        if tgt:
            reverse_deps.setdefault(tgt, set()).add(src)
            if tgt == target_norm or (target_stem and target_stem == Path(tgt).stem.lower()):
                evidence.append(
                    {
                        "source": src,
                        "relationship": dep.dependency_type,
                        "imported_symbol": dep.target_symbol or dep.target_module,
                        "confidence": dep.confidence,
                    }
                )

        if dep.target_module and (
            target_norm in dep.target_module or target_stem in dep.target_module.lower().split(".")
        ):
            reverse_deps.setdefault(target_norm, set()).add(src)
            evidence.append(
                {
                    "source": src,
                    "relationship": dep.dependency_type,
                    "imported_symbol": dep.target_symbol or dep.target_module,
                    "confidence": dep.confidence,
                }
            )

    direct_affected = sorted(reverse_deps.get(target_norm, set()))
    direct_set = {f for f in direct_affected if f != target_norm}

    # Transitive BFS
    transitive_set: set[str] = set()
    frontier = set(direct_set)
    visited = set(direct_set) | {target_norm}

    for _ in range(max_depth - 1):
        next_frontier: set[str] = set()
        for node in frontier:
            for downstream in reverse_deps.get(node, set()):
                if downstream not in visited:
                    visited.add(downstream)
                    next_frontier.add(downstream)
                    transitive_set.add(downstream)
        frontier = next_frontier
        if not frontier:
            break

    all_affected = direct_set | transitive_set
    affected_tests: set[str] = set()
    affected_apis: set[str] = set()

    for path in all_affected:
        p_lower = path.lower()
        parts = Path(path).parts
        if (
            any(part in {"tests", "test", "__tests__"} for part in parts)
            or "test_" in p_lower
            or ".test." in p_lower
        ):
            affected_tests.add(path)

        if (
            "views.py" in p_lower
            or "router" in p_lower
            or "urls.py" in p_lower
            or "endpoint" in p_lower
            or "/api/" in p_lower
        ):
            affected_apis.add(path)

    return {
        "changed_component": target_component,
        "directly_affected_files": sorted(direct_set),
        "transitively_affected_files": sorted(transitive_set),
        "affected_tests": sorted(affected_tests),
        "affected_api_boundaries": sorted(affected_apis),
        "evidence": evidence[:20],
        "confidence": "high" if direct_set else "low",
        "limitations": [
            "Dynamic runtime imports and reflection-based references are not statically traceable.",
            "External consumers outside repository workspace are not covered.",
        ],
    }
