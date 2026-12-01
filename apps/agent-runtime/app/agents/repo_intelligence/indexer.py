"""
NEX Agent Runtime — Incremental Repository Indexer & Coordinator (Step 14).

Coordinates repository intelligence collection, incremental content-hash diffing,
AST code parsing, semantic chunking, vector embedding generation, architecture
classification, circular import detection, and distributed Redis claim locking.
"""

from __future__ import annotations

import logging
import posixpath
import time
from typing import Any

from app.agents.llm_provider import llm_provider
from app.agents.repo_intelligence.architecture import classify_architecture_layers
from app.agents.repo_intelligence.chunker import chunk_source_file
from app.agents.repo_intelligence.dependencies import build_dependency_graph
from app.agents.repo_intelligence.discovery import discover_repository_structure
from app.agents.repo_intelligence.parser import (
    compute_sha256,
    detect_file_language_and_type,
    parse_code_file,
)
from app.agents.repo_intelligence.schemas import (
    ExtractedChunk,
    ExtractedDependency,
    FileParseResult,
)
from app.core.http_client import get_http_client_instance
from app.core.redis import init_redis_pool

logger = logging.getLogger("agent_runtime.repo_intelligence.indexer")

_SENSITIVE_DIR_SEGMENTS = {
    ".git",
    ".svn",
    ".hg",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
}
_SENSITIVE_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".jks", ".crt", ".der"}


def _is_sensitive_or_excluded_path(rel_path: str) -> tuple[bool, str]:
    """Defense-in-depth exclusion for secrets, private keys, and build artifacts."""
    normalized = rel_path.replace("\\", "/").strip("/")
    if not normalized:
        return True, "empty_path"
    parts = [p for p in normalized.split("/") if p]
    if any(part in _SENSITIVE_DIR_SEGMENTS for part in parts[:-1]):
        return True, "excluded_directory"
    basename = posixpath.basename(normalized).lower()
    if basename == ".env" or (
        basename.startswith(".env.") and basename not in {".env.example", ".env.template", ".env.sample"}
    ):
        return True, "sensitive_env_file"
    if basename.startswith(("id_rsa", "id_ed25519", "id_dsa")):
        return True, "private_ssh_key"
    _, ext = posixpath.splitext(basename)
    if ext in _SENSITIVE_EXTENSIONS:
        return True, f"sensitive_extension:{ext}"
    return False, ""


class RepositoryIndexer:
    """
    Executes incremental repository intelligence indexing with distributed Redis locking.
    """

    LOCK_KEY_PREFIX = "nex:repo_index_lock:"

    @classmethod
    async def acquire_indexing_lock(cls, repository_id: str, ttl_seconds: int = 120) -> bool:
        """Attempt to acquire atomic Redis lock for repository indexing."""
        try:
            redis_client = await init_redis_pool()
            key = f"{cls.LOCK_KEY_PREFIX}{repository_id}"
            acquired = await redis_client.set(key, str(time.time()), ex=ttl_seconds, nx=True)
            return bool(acquired)
        except Exception as exc:
            logger.warning("Redis lock error for repo %s (proceeding fail-open in standalone tests): %s", repository_id, exc)
            return True

    @classmethod
    async def release_indexing_lock(cls, repository_id: str) -> None:
        """Release Redis lock after indexing completes or fails."""
        try:
            redis_client = await init_redis_pool()
            key = f"{cls.LOCK_KEY_PREFIX}{repository_id}"
            await redis_client.delete(key)
        except Exception as exc:
            logger.warning("Error releasing Redis indexing lock for repo %s: %s", repository_id, exc)

    async def _report_failed_index(
        self,
        *,
        repository_id: str,
        error_message: str,
        correlation_id: str = "",
    ) -> None:
        """Best-effort notification to Django so RepositoryIndex records status='failed'."""
        try:
            client = await get_http_client_instance()
            await client.post(
                f"/api/v1/internal/repositories/{repository_id}/index-batch/",
                json={
                    "status": "failed",
                    "error_message": error_message[:2000],
                    "files": [],
                    "deleted_files": [],
                    "inventory_complete": False,
                    "correlation_id": correlation_id,
                },
            )
        except Exception as notify_exc:
            logger.warning(
                "Could not notify Django of failed indexing for repo %s: %s",
                repository_id,
                notify_exc,
            )

    async def index_repository(
        self,
        *,
        repository_id: str,
        file_samples: list[dict[str, Any]],
        manifests: dict[str, str],
        file_inventory: list[str],
        existing_hashes: dict[str, str] | None = None,
        existing_chunk_hashes: list[str] | set[str] | None = None,
        inventory_complete: bool = False,
        reindex: bool = False,
        commit_sha: str = "",
        branch: str = "",
        correlation_id: str = "",
    ) -> dict[str, Any]:
        """
        Run progressive incremental indexing across repository files and sync to Django.

        Args:
            repository_id: UUID of repository in NEX.
            file_samples: Collected file sample contents with paths and sizes.
            manifests: Raw text content of priority manifests.
            file_inventory: Relative file path listing of repository.
            existing_hashes: Map of path -> content_hash from previous index.
            existing_chunk_hashes: Hashes of DB chunks that already have valid vectors
                for the active embedding model and dimension.
            inventory_complete: True only when file_inventory includes the full repo tree.
            reindex: When True, bypasses hash-diffing and reindexes/re-embeds all files.
            commit_sha: Git commit hash being indexed.
            branch: Git branch being indexed.
            correlation_id: Correlation tracing ID.
        """
        existing_hashes = existing_hashes or {}
        reusable_chunk_hashes = set(existing_chunk_hashes or [])

        # 1. Acquire distributed lock
        lock_acquired = await self.acquire_indexing_lock(repository_id)
        if not lock_acquired:
            logger.warning("Repository %s is already being indexed. Skipping duplicate job.", repository_id)
            return {
                "repository_id": repository_id,
                "status": "already_indexing",
                "message": "Another indexing job is currently active for this repository.",
            }

        try:
            embed_meta = llm_provider.get_embedding_metadata()
            embed_model = str(embed_meta["model"])
            embed_dims = int(embed_meta["dimensions"])

            logger.info(
                "Starting repository indexing [repo_id=%s, files=%d, reindex=%s, inventory_complete=%s, cid=%s]",
                repository_id,
                len(file_inventory),
                reindex,
                inventory_complete,
                correlation_id,
            )

            # 2. Stage: Discovery
            total_bytes = sum(f.get("size", 0) for f in file_samples)
            repo_structure = discover_repository_structure(
                file_inventory=file_inventory,
                manifests=manifests,
                total_bytes=total_bytes,
            )

            # 3. Stage: Architecture Classification
            architecture_layers = classify_architecture_layers(file_inventory)

            # 4. Stage: File Parsing & Semantic Chunking
            parsed_files: list[FileParseResult] = []
            all_raw_dependencies: list[ExtractedDependency] = []
            chunks_to_process: list[ExtractedChunk] = []

            unchanged_count = 0
            processed_count = 0

            for sample in file_samples:
                path = sample.get("path", "")
                content = sample.get("content", "")
                size = sample.get("size", len(content.encode("utf-8")) if isinstance(content, str) else 0)

                if not path:
                    continue

                is_sensitive, exclusion_reason = _is_sensitive_or_excluded_path(path)
                if sample.get("is_excluded") or is_sensitive:
                    logger.debug("Skipping excluded/sensitive file during indexing: %s (%s)", path, exclusion_reason or "sample_excluded")
                    continue

                if sample.get("is_binary"):
                    lang, f_type = detect_file_language_and_type(path)
                    content_hash = compute_sha256(content) if isinstance(content, str) and content else ""
                    parsed_files.append(
                        FileParseResult(
                            path=path,
                            language=lang,
                            file_type=f_type,
                            size_bytes=size,
                            content_hash=content_hash,
                            is_binary=True,
                            is_excluded=True,
                            exclusion_reason="binary_file",
                            parsing_status="unsupported_language",
                        )
                    )
                    continue

                content_hash = compute_sha256(content)
                prev_hash = existing_hashes.get(path)

                # Incremental optimization: skip parsing/embedding if file hash matches
                if not reindex and prev_hash and prev_hash == content_hash:
                    unchanged_count += 1
                    continue

                processed_count += 1
                lang, f_type = detect_file_language_and_type(path)

                # Parse symbols and imports
                syms, deps, lang_detected, status = parse_code_file(path, content)
                effective_lang = lang_detected or lang

                # Semantic chunking
                chunks = chunk_source_file(
                    file_path=path,
                    content=content,
                    language=effective_lang,
                    symbols=syms,
                )

                parsed_files.append(
                    FileParseResult(
                        path=path,
                        language=effective_lang,
                        file_type=f_type,
                        size_bytes=size,
                        content_hash=content_hash,
                        symbols=syms,
                        dependencies=deps,
                        chunks=chunks,
                        is_binary=False,
                        parsing_status=status,
                    )
                )

                all_raw_dependencies.extend(deps)
                chunks_to_process.extend(chunks)

            # 5. Generate Vector Embeddings for Non-Empty Chunks (with reuse for identical hashes)
            pending_embed_chunks: list[ExtractedChunk] = []
            chunks_reused = 0
            chunks_embedded = 0
            chunks_skipped_empty = 0

            for chunk in chunks_to_process:
                if not chunk.content or not chunk.content.strip():
                    chunks_skipped_empty += 1
                    continue
                if not reindex and chunk.content_hash in reusable_chunk_hashes:
                    chunk.reuse_existing_embedding = True
                    chunk.embedding_model = embed_model
                    chunk.embedding_dimensions = embed_dims
                    chunks_reused += 1
                else:
                    pending_embed_chunks.append(chunk)

            if pending_embed_chunks:
                chunk_texts = [c.content for c in pending_embed_chunks]
                try:
                    embeddings = llm_provider.embed_chunks(chunk_texts)
                except Exception as exc:
                    err_msg = f"Embedding generation failed for repo {repository_id}: {exc}"
                    logger.error(err_msg)
                    await self._report_failed_index(
                        repository_id=repository_id,
                        error_message=err_msg,
                        correlation_id=correlation_id,
                    )
                    return {
                        "repository_id": repository_id,
                        "status": "failed",
                        "message": err_msg,
                        "error_message": err_msg,
                        "files_indexed": processed_count,
                        "files_unchanged": unchanged_count,
                        "files_deleted": 0,
                        "total_symbols": sum(len(f.symbols) for f in parsed_files),
                        "total_chunks": len(chunks_to_process),
                        "chunks_embedded": 0,
                        "chunks_reused": chunks_reused,
                        "chunks_skipped_empty": chunks_skipped_empty,
                        "embedding_model": embed_model,
                        "embedding_dimensions": embed_dims,
                    }

                for chunk, emb in zip(pending_embed_chunks, embeddings, strict=True):
                    if emb is not None:
                        chunk.embedding = emb
                        chunk.embedding_model = embed_model
                        chunk.embedding_dimensions = embed_dims
                        chunks_embedded += 1
                    else:
                        chunks_skipped_empty += 1

            # 6. Stage: Dependency Graph & Circular Import Analysis
            resolved_dependencies, circular_cycles = build_dependency_graph(
                dependencies=all_raw_dependencies,
                all_files=set(file_inventory),
            )

            # Detect deleted files ONLY when caller confirms full repository inventory
            deleted_files = (
                sorted(list(set(existing_hashes.keys()) - set(file_inventory)))
                if inventory_complete
                else []
            )

            # 7. Compile Aggregate Ingestion Batch
            discovery_summary = {
                "structure": repo_structure.model_dump(),
                "architecture_layers": [layer.model_dump() for layer in architecture_layers],
                "circular_dependencies": [c.model_dump() for c in circular_cycles],
                "stats": {
                    "total_files": len(file_inventory),
                    "processed_files": processed_count,
                    "unchanged_files": unchanged_count,
                    "deleted_files": len(deleted_files),
                    "total_symbols": sum(len(f.symbols) for f in parsed_files),
                    "total_chunks": len(chunks_to_process),
                    "chunks_embedded": chunks_embedded,
                    "chunks_reused": chunks_reused,
                    "chunks_skipped_empty": chunks_skipped_empty,
                    "embedding_model": embed_model,
                    "embedding_dimensions": embed_dims,
                },
            }

            batch_payload = {
                "status": "ready",
                "commit_sha": commit_sha,
                "branch": branch,
                "inventory_complete": inventory_complete,
                "embedding_model": embed_model,
                "embedding_dimensions": embed_dims,
                "discovery_summary": discovery_summary,
                "files": [f.model_dump() for f in parsed_files],
                "deleted_files": deleted_files,
                "resolved_dependencies": [d.model_dump() for d in resolved_dependencies],
                "total_files": len(file_inventory),
                "indexed_files": processed_count + unchanged_count,
                "total_symbols": sum(len(f.symbols) for f in parsed_files),
                "total_chunks": len(chunks_to_process),
                "correlation_id": correlation_id,
            }

            # 8. Transmit Batch to Django Internal API (persistence must succeed before status="ready")
            try:
                client = await get_http_client_instance()
                resp = await client.post(
                    f"/api/v1/internal/repositories/{repository_id}/index-batch/",
                    json=batch_payload,
                )
            except Exception as exc:
                err_msg = f"Failed to transmit index batch to Django backend: {exc}"
                logger.error(err_msg)
                return {
                    "repository_id": repository_id,
                    "status": "failed",
                    "message": err_msg,
                    "error_message": err_msg,
                    "files_indexed": processed_count,
                    "files_unchanged": unchanged_count,
                    "files_deleted": 0,
                    "total_symbols": sum(len(f.symbols) for f in parsed_files),
                    "total_chunks": len(chunks_to_process),
                    "chunks_embedded": chunks_embedded,
                    "chunks_reused": chunks_reused,
                    "chunks_skipped_empty": chunks_skipped_empty,
                    "embedding_model": embed_model,
                    "embedding_dimensions": embed_dims,
                }

            if resp.status_code not in (200, 201):
                err_msg = (
                    f"Django rejected repository index batch with HTTP {resp.status_code}: "
                    f"{resp.text[:300]}"
                )
                logger.error(err_msg)
                return {
                    "repository_id": repository_id,
                    "status": "failed",
                    "message": err_msg,
                    "error_message": err_msg,
                    "files_indexed": processed_count,
                    "files_unchanged": unchanged_count,
                    "files_deleted": 0,
                    "total_symbols": sum(len(f.symbols) for f in parsed_files),
                    "total_chunks": len(chunks_to_process),
                    "chunks_embedded": chunks_embedded,
                    "chunks_reused": chunks_reused,
                    "chunks_skipped_empty": chunks_skipped_empty,
                    "embedding_model": embed_model,
                    "embedding_dimensions": embed_dims,
                }

            logger.info(
                "Completed repository indexing [repo_id=%s, processed=%d, unchanged=%d, deleted=%d, symbols=%d, chunks=%d, embedded=%d, reused=%d]",
                repository_id,
                processed_count,
                unchanged_count,
                len(deleted_files),
                sum(len(f.symbols) for f in parsed_files),
                len(chunks_to_process),
                chunks_embedded,
                chunks_reused,
            )

            return {
                "repository_id": repository_id,
                "status": "ready",
                "message": "Repository indexing completed.",
                "summary": discovery_summary,
                "files_indexed": processed_count,
                "files_unchanged": unchanged_count,
                "files_deleted": len(deleted_files),
                "total_symbols": sum(len(f.symbols) for f in parsed_files),
                "total_chunks": len(chunks_to_process),
                "chunks_embedded": chunks_embedded,
                "chunks_reused": chunks_reused,
                "chunks_skipped_empty": chunks_skipped_empty,
                "embedding_model": embed_model,
                "embedding_dimensions": embed_dims,
            }

        except Exception as exc:
            err_msg = str(exc)
            logger.exception("Repository indexing failed for %s: %s", repository_id, exc)
            await self._report_failed_index(
                repository_id=repository_id,
                error_message=err_msg,
                correlation_id=correlation_id,
            )
            return {
                "repository_id": repository_id,
                "status": "failed",
                "message": err_msg,
                "error_message": err_msg,
            }
        finally:
            await self.release_indexing_lock(repository_id)


# Global indexer instance
repository_indexer = RepositoryIndexer()
