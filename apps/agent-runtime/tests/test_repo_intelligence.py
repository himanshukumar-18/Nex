"""NEX Agent Runtime — Repository Intelligence Unit & Integration Tests.

Verifies:
1. Python AST and lexical code parsers for classes, methods, functions, and imports.
2. Symbol-aware code chunking with token estimation and SHA-256 content hashes.
3. Architecture layer classification (API, domain, data, jobs, tests).
4. Dependency graph resolution and Tarjan's cycle detection.
5. Downstream change blast radius impact simulator.
6. Incremental indexing with content-hash diffing and mock embeddings.
7. Internal API router endpoints for indexing and impact analysis.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from app.agents.llm_provider import DeterministicMockEmbeddings
from app.agents.repo_intelligence.architecture import classify_architecture_layers
from app.agents.repo_intelligence.chunker import chunk_source_file
from app.agents.repo_intelligence.dependencies import (
    build_dependency_graph,
)
from app.agents.repo_intelligence.impact import analyze_change_impact
from app.agents.repo_intelligence.indexer import RepositoryIndexer
from app.agents.repo_intelligence.parser import parse_code_file
from app.agents.repo_intelligence.schemas import (
    ExtractedDependency,
)
from app.main import app
from fastapi.testclient import TestClient


class TestASTAndLexicalParser:
    """Verify AST and lexical parsers across supported languages."""

    def test_python_ast_parsing(self) -> None:
        """Verify extraction of classes, methods, functions, and imports in Python."""
        code = '''"""Module docstring."""
import os
from sys import path
from app.core import config

class EngineManager:
    """Manager for execution engines."""
    
    def __init__(self, name: str) -> None:
        self.name = name

    def execute_task(self, task_id: str) -> bool:
        """Run task execution."""
        return True

def standalone_helper(value: int) -> int:
    """Helper function."""
    return value * 2
'''
        symbols, imports, lang, status_code = parse_code_file("app/core/engine.py", code)
        assert lang == "Python"
        assert status_code == "success"
        assert len(symbols) == 4  # EngineManager, __init__, execute_task, standalone_helper

        # Verify class
        cls_sym = next(s for s in symbols if s.kind == "class")
        assert cls_sym.name == "EngineManager"
        assert cls_sym.docstring == "Manager for execution engines."
        assert cls_sym.start_line == 6

        # Verify method
        method_sym = next(s for s in symbols if s.name == "execute_task")
        assert method_sym.kind == "method"
        assert method_sym.docstring == "Run task execution."
        assert method_sym.start_line == 12

        # Verify imports
        assert len(imports) == 3
        assert any(i.target_module == "os" for i in imports)
        assert any(i.target_symbol == "path" for i in imports)
        assert any(i.target_symbol == "config" for i in imports)

    def test_javascript_lexical_parsing(self) -> None:
        """Verify regex lexical parsing of JavaScript and TypeScript code."""
        js_code = """import React, { useState } from 'react';
import { executeCommand } from './utils';

export class RunnerService {
  constructor(options) {
    this.options = options;
  }
}

export function handleAction(event) {
  return true;
}

const computeTotal = (items) => {
  return items.length;
};
"""
        symbols, imports, lang, status_code = parse_code_file("src/services/runner.js", js_code)
        assert "JavaScript" in lang or "React" in lang
        assert len(symbols) >= 2
        assert any(s.name == "RunnerService" and s.kind == "class" for s in symbols)
        assert any(s.name == "handleAction" and s.kind == "function" for s in symbols)
        assert len(imports) >= 1

    def test_unsupported_language_fallback(self) -> None:
        """Verify fallback on unsupported language without throwing unhandled exceptions."""
        symbols, imports, lang, status_code = parse_code_file("data/archive.unknown", "random unstructured content")
        assert symbols == []
        assert imports == []
        assert status_code == "unsupported_language"


class TestChunkerAndEmbeddings:
    """Verify semantic symbol-aware chunking and deterministic embeddings."""

    def test_chunk_source_file_symbol_boundaries(self) -> None:
        """Verify chunker isolates class/function symbols into individual chunks."""
        code = '''class Worker:
    def run(self):
        return True

def process():
    return 123
'''
        symbols, _, lang, _ = parse_code_file("worker.py", code)
        chunks = chunk_source_file("worker.py", code, language=lang, symbols=symbols)

        assert len(chunks) >= 2
        # Verify hashes and content
        for ch in chunks:
            assert len(ch.content_hash) == 64
            assert len(ch.content) > 0

    def test_deterministic_mock_embeddings(self) -> None:
        """Verify deterministic vector generation produces 1536-dim unit-normalized vectors."""
        mock_emb = DeterministicMockEmbeddings(dimensions=1536)
        vectors = mock_emb.embed_documents(["class Worker:", "def process():"])

        assert len(vectors) == 2
        assert len(vectors[0]) == 1536
        assert len(vectors[1]) == 1536

        # Determinism check: same input text produces identical vector
        v1 = mock_emb.embed_query("identical test input")
        v2 = mock_emb.embed_query("identical test input")
        assert v1 == v2


class TestDependenciesAndCycles:
    """Verify dependency graph construction and circular cycle detection."""

    def test_circular_dependency_detection(self) -> None:
        """Verify Tarjan's algorithm flags circular import loops (A -> B -> C -> A)."""
        deps = [
            ExtractedDependency(
                source_file="module_a.py",
                target_module="module_b",
                resolved_target_file="module_b.py",
                is_internal=True,
            ),
            ExtractedDependency(
                source_file="module_b.py",
                target_module="module_c",
                resolved_target_file="module_c.py",
                is_internal=True,
            ),
            ExtractedDependency(
                source_file="module_c.py",
                target_module="module_a",
                resolved_target_file="module_a.py",
                is_internal=True,
            ),
            ExtractedDependency(
                source_file="module_c.py",
                target_module="os",
                is_internal=False,
            ),
        ]

        all_files = {"module_a.py", "module_b.py", "module_c.py"}
        resolved_deps, cycles = build_dependency_graph(deps, all_files=all_files)
        assert len(cycles) >= 1
        cycle = cycles[0]
        # Verify cycle contains the loop
        assert "module_a.py" in cycle.cycle
        assert "module_b.py" in cycle.cycle
        assert "module_c.py" in cycle.cycle


class TestArchitectureAndImpact:
    """Verify layer classification and change impact blast radius."""

    def test_architecture_classification(self) -> None:
        """Verify files are assigned to architectural layers."""
        files = [
            "apps/api/v1/router.py",
            "apps/core/models.py",
            "apps/services/pipeline.py",
            "tests/test_pipeline.py",
            "config/settings.py",
        ]
        layers = classify_architecture_layers(files)

        layer_names = {layer.layer_name for layer in layers}
        assert "api" in layer_names
        assert "domain" in layer_names
        assert "tests" in layer_names

    def test_change_blast_radius_simulator(self) -> None:
        """Verify forward and reverse dependency blast radius traversal."""
        deps = [
            ExtractedDependency(
                source_file="apps/api/views.py",
                target_module="apps.services.auth",
                resolved_target_file="apps/services/auth.py",
                is_internal=True,
            ),
            ExtractedDependency(
                source_file="tests/test_auth.py",
                target_module="apps.services.auth",
                resolved_target_file="apps/services/auth.py",
                is_internal=True,
            ),
        ]

        report = analyze_change_impact(
            target_component="apps/services/auth.py",
            all_dependencies=deps,
            max_depth=3,
        )

        assert report.changed_component == "apps/services/auth.py"
        assert "apps/api/views.py" in report.directly_affected_files
        assert "tests/test_auth.py" in report.affected_tests
        assert "apps/api/views.py" in report.affected_api_boundaries


class TestIncrementalIndexer:
    """Verify incremental content-hash diffing."""

    @pytest.mark.asyncio
    async def test_incremental_hash_skipping(self) -> None:
        """Unchanged files matching existing_hashes are skipped from re-parsing."""
        from app.agents.repo_intelligence.parser import compute_sha256

        unchanged_content = "class Unchanged: pass\n"
        new_content = "class NewFile: pass\n"
        unchanged_hash = compute_sha256(unchanged_content)
        new_hash = compute_sha256(new_content)

        existing_hashes = {
            "file_unchanged.py": unchanged_hash,
        }
        file_samples = [
            {
                "path": "file_unchanged.py",
                "content": unchanged_content,
                "content_hash": unchanged_hash,
                "size": len(unchanged_content),
            },
            {
                "path": "file_new.py",
                "content": new_content,
                "content_hash": new_hash,
                "size": len(new_content),
            },
        ]

        indexer = RepositoryIndexer()

        with patch("httpx.AsyncClient.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=201, text="{}")
            res = await indexer.index_repository(
                repository_id="00000000-0000-0000-0000-000000000001",
                file_samples=file_samples,
                manifests={},
                file_inventory=["file_unchanged.py", "file_new.py"],
                existing_hashes=existing_hashes,
                reindex=False,
            )

            assert res["status"] == "ready"
            assert res["files_indexed"] == 1  # file_unchanged was skipped!
            assert res["files_unchanged"] == 1

    @pytest.mark.asyncio
    async def test_incremental_deleted_files_detection(self) -> None:
        """Files in existing_hashes but missing from file_inventory are flagged as deleted."""
        from app.agents.repo_intelligence.parser import compute_sha256

        keep_content = "class Keep: pass\n"
        keep_hash = compute_sha256(keep_content)

        existing_hashes = {
            "file_keep.py": keep_hash,
            "file_deleted_1.py": "hash2",
            "file_deleted_2.py": "hash3",
        }
        file_samples = [
            {
                "path": "file_keep.py",
                "content": keep_content,
                "content_hash": keep_hash,
                "size": len(keep_content),
            }
        ]
        indexer = RepositoryIndexer()
        with patch("httpx.AsyncClient.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=201, text="{}")
            res = await indexer.index_repository(
                repository_id="00000000-0000-0000-0000-000000000001",
                file_samples=file_samples,
                manifests={},
                file_inventory=["file_keep.py"],
                existing_hashes=existing_hashes,
                inventory_complete=True,
                reindex=False,
            )

            assert res["status"] == "ready"
            assert res["files_deleted"] == 2
            assert res["files_unchanged"] == 1
            assert res["files_indexed"] == 0
            # Verify batch payload sent to Django includes deleted_files
            call_kwargs = mock_post.call_args[1]
            batch_json = call_kwargs["json"]
            assert batch_json["deleted_files"] == ["file_deleted_1.py", "file_deleted_2.py"]
            assert batch_json["inventory_complete"] is True

    @pytest.mark.asyncio
    async def test_incomplete_inventory_never_deletes_files(self) -> None:
        """When inventory_complete=False, missing existing_hashes entries are NOT marked deleted."""
        from app.agents.repo_intelligence.parser import compute_sha256

        keep_content = "def keep(): return 1\n"
        keep_hash = compute_sha256(keep_content)
        indexer = RepositoryIndexer()
        with patch("httpx.AsyncClient.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=201, text="{}")
            res = await indexer.index_repository(
                repository_id="00000000-0000-0000-0000-000000000002",
                file_samples=[{"path": "keep.py", "content": keep_content, "size": len(keep_content)}],
                manifests={},
                file_inventory=["keep.py"],
                existing_hashes={"keep.py": keep_hash, "remote_only.py": "abc123"},
                inventory_complete=False,
                reindex=False,
            )
            assert res["status"] == "ready"
            assert res["files_deleted"] == 0
            batch_json = mock_post.call_args[1]["json"]
            assert batch_json["deleted_files"] == []
            assert batch_json["inventory_complete"] is False

    @pytest.mark.asyncio
    async def test_chunk_embedding_reuse_and_sensitive_file_skip(self) -> None:
        """Unchanged chunk hashes skip OpenAI re-embedding and sensitive .env files are ignored."""
        from app.agents.repo_intelligence.chunker import chunk_source_file
        from app.agents.repo_intelligence.parser import parse_code_file

        code = "def verified_fn():\n    return 'ok'\n"
        syms, deps, lang, _ = parse_code_file("app/service.py", code)
        chunks = chunk_source_file(file_path="app/service.py", content=code, language=lang or "python", symbols=syms)
        reused_hash = chunks[0].content_hash

        indexer = RepositoryIndexer()
        with patch("httpx.AsyncClient.post") as mock_post, patch(
            "app.agents.repo_intelligence.indexer.llm_provider.embed_chunks"
        ) as mock_embed:
            mock_post.return_value = MagicMock(status_code=201, text="{}")
            res = await indexer.index_repository(
                repository_id="00000000-0000-0000-0000-000000000003",
                file_samples=[
                    {"path": "app/service.py", "content": code, "size": len(code)},
                    {"path": ".env.production", "content": "SECRET=supersecret", "size": 18},
                    {"path": "keys/server.pem", "content": "PRIVATE KEY", "size": 11},
                ],
                manifests={},
                file_inventory=["app/service.py"],
                existing_hashes={},
                existing_chunk_hashes=[reused_hash],
                inventory_complete=True,
                reindex=False,
            )
            assert res["status"] == "ready"
            assert res["chunks_reused"] >= 1
            assert res["chunks_embedded"] == 0
            # Reused chunk hash did not trigger an embed call!
            mock_embed.assert_not_called()
            sent_paths = [f["path"] for f in mock_post.call_args[1]["json"]["files"]]
            assert ".env.production" not in sent_paths
            assert "keys/server.pem" not in sent_paths

    @pytest.mark.asyncio
    async def test_indexer_returns_failed_on_embedding_or_persistence_error(self) -> None:
        """Embedding failures and HTTP >= 400 Django rejections must return status='failed'."""
        from app.agents.exceptions import LLMRateLimitError

        code = "def compute():\n    return 42\n"
        indexer = RepositoryIndexer()

        # 1. Embedding error notifies Django of failure and returns status='failed'
        with patch("httpx.AsyncClient.post") as mock_post, patch(
            "app.agents.repo_intelligence.indexer.llm_provider.embed_chunks",
            side_effect=LLMRateLimitError("Rate limit exceeded"),
        ):
            mock_post.return_value = MagicMock(status_code=201, text="{}")
            res = await indexer.index_repository(
                repository_id="00000000-0000-0000-0000-000000000004",
                file_samples=[{"path": "a.py", "content": code, "size": len(code)}],
                manifests={},
                file_inventory=["a.py"],
            )
            assert res["status"] == "failed"
            assert "Rate limit" in res["error_message"]
            assert mock_post.call_args[1]["json"]["status"] == "failed"

        # 2. Django HTTP 500 persistence error never returns status='ready'
        with patch("httpx.AsyncClient.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=500, text="Internal Server Error")
            res2 = await indexer.index_repository(
                repository_id="00000000-0000-0000-0000-000000000004",
                file_samples=[{"path": "a.py", "content": code, "size": len(code)}],
                manifests={},
                file_inventory=["a.py"],
            )
            assert res2["status"] == "failed"
            assert "HTTP 500" in res2["error_message"]


class TestInternalRepoRouter:
    """Verify FastAPI internal router endpoints."""

    def test_repo_impact_endpoint(self) -> None:
        """Verify POST /api/v1/internal/repositories/impact/ returns blast radius."""
        client = TestClient(app)
        payload = {
            "target_component": "apps/core/models.py",
            "dependencies": [
                {
                    "source_file": "apps/api/views.py",
                    "target_module": "apps.core.models",
                    "resolved_target_file": "apps/core/models.py",
                    "is_internal": True,
                }
            ],
            "max_depth": 3,
        }

        # Need internal service secret header
        from app.core.config import settings

        headers = {"X-Internal-Service-Key": settings.internal_service_secret}
        resp = client.post(
            "/api/v1/internal/repositories/impact/",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "apps/api/views.py" in data["directly_affected_files"]

    @pytest.mark.asyncio
    async def test_embed_query_endpoint_auth_validation_and_vector(
        self,
        client: Any,
        unauth_client: Any,
    ) -> None:
        """Verify POST /api/v1/internal/repositories/embed-query/ enforces internal auth and returns 1536-dim vector."""
        url = "/api/v1/internal/repositories/embed-query/"

        # Unauthenticated rejected
        unauth_resp = await unauth_client.post(url, json={"query": "authentication service"})
        assert unauth_resp.status_code == 401

        # Empty query rejected
        empty_resp = await client.post(url, json={"query": ""})
        assert empty_resp.status_code == 422

        # Whitespace query rejected cleanly
        blank_resp = await client.post(url, json={"query": "   "})
        assert blank_resp.status_code == 422

        # Valid query returns exact dimension vector
        ok_resp = await client.post(url, json={"query": "pgvector hybrid semantic search"})
        assert ok_resp.status_code == 200
        data = ok_resp.json()
        assert data["dimensions"] == 1536
        assert len(data["embedding"]) == 1536
        assert data["model"] == "text-embedding-3-small"
        assert data["provider"] == "mock"
