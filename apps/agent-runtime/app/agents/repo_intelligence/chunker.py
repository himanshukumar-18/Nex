"""
NEX Agent Runtime — Semantic Code Chunking Engine (Step 14).

Partitions repository source code, manifests, and documentation into
bounded semantic chunks for vector embeddings and search retrieval.
Prioritizes symbol boundaries (classes, functions) with line-range accuracy.
"""

from __future__ import annotations

import hashlib

from app.agents.repo_intelligence.schemas import ExtractedChunk, ExtractedSymbol


def compute_sha256(text: str) -> str:
    """Compute hex SHA-256 digest of text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chunk_source_file(
    file_path: str,
    content: str,
    language: str,
    symbols: list[ExtractedSymbol] | None = None,
    *,
    max_chunk_lines: int = 100,
    overlap_lines: int = 10,
) -> list[ExtractedChunk]:
    """
    Split a source file into semantic chunks with 1-based line ranges and stable content hashes.

    1. Symbol-based chunks: One chunk per extracted class/function.
    2. Header chunk: Lines before the first symbol (imports, module docstrings).
    3. Fallback sliding window: For files without extracted symbols or non-code files.
    """
    chunks: list[ExtractedChunk] = []
    lines = content.splitlines()
    if not lines:
        return []

    symbols = symbols or []

    # 1. Symbol-aware chunking if symbols exist
    if symbols:
        # Sort symbols by start line
        sorted_syms = sorted(symbols, key=lambda s: (s.start_line, -s.end_line))

        # A. Module Header chunk (lines 1 to start of first top-level symbol)
        first_start = sorted_syms[0].start_line
        if first_start > 1:
            header_end = min(first_start - 1, 40)
            header_content = "\n".join(lines[:header_end])
            if header_content.strip():
                chunks.append(
                    ExtractedChunk(
                        chunk_type="module_header",
                        start_line=1,
                        end_line=header_end,
                        content=header_content,
                        content_hash=compute_sha256(header_content),
                        language=language,
                        metadata={"file_path": file_path, "is_header": True},
                    )
                )

        # B. Chunk for each top-level class or function
        for sym in sorted_syms:
            s_start = max(1, sym.start_line)
            s_end = min(len(lines), max(s_start, sym.end_line))
            sym_lines = lines[s_start - 1 : s_end]
            sym_content = "\n".join(sym_lines)

            if not sym_content.strip():
                continue

            # If symbol is reasonably sized, keep as single chunk
            if len(sym_lines) <= max_chunk_lines:
                chunks.append(
                    ExtractedChunk(
                        chunk_type="symbol",
                        start_line=s_start,
                        end_line=s_end,
                        content=sym_content,
                        content_hash=compute_sha256(sym_content),
                        language=language,
                        symbol_name=sym.qualified_name,
                        metadata={
                            "file_path": file_path,
                            "symbol_kind": sym.kind,
                            "docstring": sym.docstring,
                        },
                    )
                )
            else:
                # Sub-chunk very large classes/functions
                for offset in range(0, len(sym_lines), max_chunk_lines - overlap_lines):
                    sub_slice = sym_lines[offset : offset + max_chunk_lines]
                    if not sub_slice:
                        break
                    sub_start = s_start + offset
                    sub_end = min(s_end, sub_start + len(sub_slice) - 1)
                    sub_content = "\n".join(sub_slice)

                    chunks.append(
                        ExtractedChunk(
                            chunk_type="symbol",
                            start_line=sub_start,
                            end_line=sub_end,
                            content=sub_content,
                            content_hash=compute_sha256(sub_content),
                            language=language,
                            symbol_name=sym.qualified_name,
                            metadata={
                                "file_path": file_path,
                                "symbol_kind": sym.kind,
                                "is_subchunk": True,
                            },
                        )
                    )

        return chunks

    # 2. Sliding window chunking for non-symbol files (configs, manifests, docs)
    is_manifest = file_path.endswith(
        ("pyproject.toml", "package.json", "Cargo.toml", "go.mod", "Dockerfile", "docker-compose.yml")
    )
    chunk_type = "manifest" if is_manifest else "code_block"

    total_lines = len(lines)
    for start_idx in range(0, total_lines, max_chunk_lines - overlap_lines):
        slice_lines = lines[start_idx : start_idx + max_chunk_lines]
        if not slice_lines:
            break
        c_start = start_idx + 1
        c_end = min(total_lines, c_start + len(slice_lines) - 1)
        c_content = "\n".join(slice_lines)

        if not c_content.strip():
            continue

        chunks.append(
            ExtractedChunk(
                chunk_type=chunk_type,
                start_line=c_start,
                end_line=c_end,
                content=c_content,
                content_hash=compute_sha256(c_content),
                language=language,
                metadata={"file_path": file_path},
            )
        )

    return chunks
