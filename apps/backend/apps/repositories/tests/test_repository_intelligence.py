"""NEX Repositories — Repository Intelligence & pgvector Integration Tests.

Verifies:
1. RepositoryIndex, IndexedFile, CodeSymbol, CodeDependency, CodeChunk persistence with pgvector.
2. Tenant isolation and object-level permissions (IDOR defense).
3. Repository indexing trigger and status endpoints.
4. Overview, search, symbols, dependencies, and impact analysis APIs.
5. Internal service-key authenticated batch ingestion endpoint.
"""

from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.agent_runs.models import AgentRun
from apps.api.runtime_client import AgentRuntimeUnavailableError
from apps.repositories.models import (
    CodeChunk,
    CodeDependency,
    CodeSymbol,
    GitHubInstallation,
    IndexedFile,
    Repository,
    RepositoryIndex,
)
from apps.repositories.services.intelligence import (
    compute_repository_impact,
    get_existing_file_hashes_for_indexing,
    get_repository_intelligence_overview,
    get_reusable_chunk_hashes,
    hybrid_search_repository_intelligence,
    lexical_search_repository_intelligence,
    save_repository_index_batch,
    search_repository_intelligence,
    semantic_search_repository_chunks,
)


class RepositoryIntelligenceTestCase(TestCase):
    """Test suite for repository intelligence models, services, and REST APIs."""

    def setUp(self) -> None:
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="intel-tester@nex.dev",
            firebase_uid="uid-intel-tester-001",
        )
        self.other_user = User.objects.create_user(
            email="intel-intruder@nex.dev",
            firebase_uid="uid-intel-intruder-002",
        )

        self.installation = GitHubInstallation.objects.create(
            user=self.user,
            installation_id=445566,
            account_login="nex-intel-org",
            status=GitHubInstallation.Status.ACTIVE,
        )

        self.repo = Repository.objects.create(
            installation=self.installation,
            owner=self.user,
            github_repo_id=88123,
            name="intel-service",
            full_name="nex-intel-org/intel-service",
            is_active=True,
            is_archived=False,
            html_url="https://github.com/nex-intel-org/intel-service",
            clone_url="https://github.com/nex-intel-org/intel-service.git",
        )

    def test_save_repository_index_batch_and_models(self) -> None:
        """Verify batch persistence of files, AST symbols, dependencies, and vector chunks."""
        mock_embedding = [0.05] * 1536
        batch_data = {
            "branch": "main",
            "commit_sha": "abcdef123456",
            "total_files": 2,
            "indexed_files": 2,
            "total_symbols": 2,
            "total_chunks": 1,
            "files": [
                {
                    "path": "apps/core/models.py",
                    "language": "python",
                    "content_hash": "a" * 64,
                    "size_bytes": 1200,
                    "symbols": [
                        {
                            "name": "BaseEngine",
                            "qualified_name": "apps.core.models.BaseEngine",
                            "kind": "class",
                            "start_line": 10,
                            "end_line": 35,
                            "docstring": "Core abstract base engine for workflows.",
                        },
                        {
                            "name": "execute",
                            "qualified_name": "apps.core.models.BaseEngine.execute",
                            "kind": "method",
                            "start_line": 20,
                            "end_line": 30,
                            "docstring": "Execute engine step.",
                        },
                    ],
                    "chunks": [
                        {
                            "chunk_type": "symbol_block",
                            "start_line": 1,
                            "end_line": 35,
                            "token_count": 80,
                            "content": "class BaseEngine:\n    def execute(self, step: str) -> bool:\n        return True\n",
                            "content_hash": "b" * 64,
                            "embedding": mock_embedding,
                        }
                    ],
                },
                {
                    "path": "apps/core/services.py",
                    "language": "python",
                    "content_hash": "c" * 64,
                    "size_bytes": 800,
                    "symbols": [],
                    "chunks": [],
                },
            ],
            "resolved_dependencies": [
                {
                    "source_file": "apps/core/services.py",
                    "target_file": "apps/core/models.py",
                    "dependency_type": "import",
                    "is_internal": True,
                }
            ],
            "discovery_summary": {
                "structure": {
                    "languages": {"python": 2},
                    "frameworks": ["django"],
                    "entry_points": ["apps/core/models.py"],
                },
                "architecture_layers": [
                    {"name": "data", "file_count": 1},
                    {"name": "domain", "file_count": 1},
                ],
                "circular_dependencies": [],
            },
        }

        repo_index = save_repository_index_batch(
            repository=self.repo,
            batch_data=batch_data,
        )

        self.assertEqual(repo_index.status, RepositoryIndex.Status.READY)
        self.assertEqual(repo_index.total_files, 2)
        self.assertEqual(repo_index.total_symbols, 2)
        self.assertEqual(repo_index.total_chunks, 1)

        # Verify DB records
        self.assertEqual(IndexedFile.objects.filter(repository=self.repo).count(), 2)
        self.assertEqual(CodeSymbol.objects.filter(repository=self.repo).count(), 2)
        self.assertEqual(CodeDependency.objects.filter(repository=self.repo).count(), 1)
        self.assertEqual(CodeChunk.objects.filter(repository=self.repo).count(), 1)

        # Verify vector storage
        chunk = CodeChunk.objects.filter(repository=self.repo).first()
        self.assertIsNotNone(chunk)
        self.assertEqual(len(chunk.embedding), 1536)

    def test_repository_overview_and_search_services(self) -> None:
        """Verify overview generation, impact analysis, and search query execution."""
        mock_embedding = [0.1] * 1536
        batch_data = {
            "branch": "main",
            "commit_sha": "sha1",
            "total_files": 1,
            "indexed_files": 1,
            "total_symbols": 1,
            "total_chunks": 1,
            "files": [
                {
                    "path": "apps/api/views.py",
                    "language": "python",
                    "content_hash": "d" * 64,
                    "size_bytes": 500,
                    "symbols": [
                        {
                            "name": "HealthCheckView",
                            "qualified_name": "apps.api.views.HealthCheckView",
                            "kind": "class",
                            "start_line": 5,
                            "end_line": 20,
                            "docstring": "API view for monitoring liveness.",
                        }
                    ],
                    "chunks": [
                        {
                            "chunk_type": "symbol_block",
                            "start_line": 1,
                            "end_line": 20,
                            "token_count": 40,
                            "content": "class HealthCheckView:\n    def get(self):\n        return ok\n",
                            "content_hash": "e" * 64,
                            "embedding": mock_embedding,
                        }
                    ],
                }
            ],
            "resolved_dependencies": [],
            "discovery_summary": {
                "structure": {"languages": {"python": 1}, "frameworks": []},
                "architecture_layers": [{"name": "api", "file_count": 1}],
                "circular_dependencies": [],
            },
        }
        save_repository_index_batch(
            repository=self.repo,
            batch_data=batch_data,
        )

        overview = get_repository_intelligence_overview(self.repo)
        self.assertEqual(overview["index_status"], "ready")
        self.assertEqual(overview["total_files"], 1)
        self.assertEqual(overview["total_symbols"], 1)

        # Search service
        results = search_repository_intelligence(self.repo, query="HealthCheck")
        self.assertTrue(len(results) >= 1)
        self.assertEqual(results[0]["name"], "HealthCheckView")

        # Impact service
        impact = compute_repository_impact(self.repo, target_component="apps/api/views.py")
        self.assertEqual(impact["changed_component"], "apps/api/views.py")
        self.assertIn("affected_api_boundaries", impact)
        self.assertIn("directly_affected_files", impact)

    def test_repository_intelligence_views_and_tenant_isolation(self) -> None:
        """Verify REST API endpoints and IDOR prevention."""
        self.client.force_authenticate(user=self.user)

        # 1. Trigger Indexing API
        with patch("apps.repositories.views.runtime_client.trigger_repository_index") as mock_trigger:
            mock_trigger.return_value = {"status": "indexing", "repository_id": str(self.repo.id)}
            url = f"/api/v1/repositories/{self.repo.id}/index/"
            response = self.client.post(url, {"force": True}, format="json")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            mock_trigger.assert_called_once()

        # 2. Status API
        status_url = f"/api/v1/repositories/{self.repo.id}/index/status/"
        resp = self.client.get(status_url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # 3. Overview API
        overview_url = f"/api/v1/repositories/{self.repo.id}/intelligence/"
        resp = self.client.get(overview_url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # 4. Search API
        with patch("apps.repositories.views.runtime_client.embed_query") as mock_embed:
            mock_embed.return_value = {"embedding": [0.1] * 1536, "model": "text-embedding-3-small"}
            search_url = f"/api/v1/repositories/{self.repo.id}/intelligence/search/?q=Health"
            resp = self.client.get(search_url)
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertIn("results", resp.data)
            self.assertEqual(resp.data["retrieval_mode"], "hybrid")

        # 5. Symbols API
        symbols_url = f"/api/v1/repositories/{self.repo.id}/intelligence/symbols/"
        resp = self.client.get(symbols_url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # 6. Dependencies API
        deps_url = f"/api/v1/repositories/{self.repo.id}/intelligence/dependencies/"
        resp = self.client.get(deps_url)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # 7. Impact API
        impact_url = f"/api/v1/repositories/{self.repo.id}/intelligence/impact/"
        resp = self.client.post(
            impact_url, {"file_path": "apps/core/models.py"}, format="json"
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        # 8. Tenant Isolation (IDOR Check): other user cannot access repo intelligence
        self.client.force_authenticate(user=self.other_user)
        resp = self.client.get(overview_url)
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

        resp = self.client.post(impact_url, {"file_path": "apps/core/models.py"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(INTERNAL_SERVICE_SECRET="test-secret-service-key-999")
    def test_internal_batch_ingestion_api(self) -> None:
        """Verify internal service batch ingestion endpoint with X-Internal-Service-Key."""
        batch_url = f"/api/v1/internal/repositories/{self.repo.id}/index-batch/"
        payload = {
            "branch": "main",
            "commit_sha": "f" * 40,
            "total_files": 1,
            "indexed_files": 1,
            "files": [
                {
                    "path": "main.py",
                    "language": "python",
                    "content_hash": "1" * 64,
                    "size_bytes": 100,
                    "symbols": [],
                    "chunks": [],
                }
            ],
            "resolved_dependencies": [],
            "discovery_summary": {"structure": {"languages": {"python": 1}}},
        }

        # 1. Reject without key
        resp = self.client.post(batch_url, payload, format="json")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

        # 2. Reject with wrong key
        resp = self.client.post(
            batch_url,
            payload,
            format="json",
            HTTP_X_INTERNAL_SERVICE_KEY="wrong-key",
        )
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

        # 3. Accept with correct internal service secret
        resp = self.client.post(
            batch_url,
            payload,
            format="json",
            HTTP_X_INTERNAL_SERVICE_KEY="test-secret-service-key-999",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp.data["status"], "persisted")

    def test_deleted_file_handling_incremental_indexing(self) -> None:
        """Verify deleted files and dependent symbols, chunks, and dependencies are safely pruned."""
        # 1. Setup repository with 3 files: a.py, b.py, c.py
        initial_batch = {
            "branch": "main",
            "commit_sha": "sha-initial",
            "total_files": 3,
            "indexed_files": 3,
            "files": [
                {
                    "path": "src/a.py",
                    "language": "python",
                    "content_hash": "hash_a",
                    "symbols": [{"name": "func_a", "qualified_name": "src.a.func_a", "kind": "function", "start_line": 1, "end_line": 5}],
                    "chunks": [{"chunk_type": "symbol", "start_line": 1, "end_line": 5, "content": "def func_a(): pass"}],
                },
                {
                    "path": "src/b.py",
                    "language": "python",
                    "content_hash": "hash_b",
                    "symbols": [{"name": "func_b", "qualified_name": "src.b.func_b", "kind": "function", "start_line": 1, "end_line": 5}],
                    "chunks": [{"chunk_type": "symbol", "start_line": 1, "end_line": 5, "content": "def func_b(): pass"}],
                },
                {
                    "path": "src/c.py",
                    "language": "python",
                    "content_hash": "hash_c",
                    "symbols": [{"name": "func_c", "qualified_name": "src.c.func_c", "kind": "function", "start_line": 1, "end_line": 5}],
                    "chunks": [{"chunk_type": "symbol", "start_line": 1, "end_line": 5, "content": "def func_c(): pass"}],
                },
            ],
            "resolved_dependencies": [
                {"source_file": "src/a.py", "target_file": "src/b.py", "target_module": "src.b", "is_internal": True},
                {"source_file": "src/b.py", "target_file": "src/c.py", "target_module": "src.c", "is_internal": True},
            ],
        }
        idx1 = save_repository_index_batch(self.repo, initial_batch)
        self.assertEqual(IndexedFile.objects.filter(repository=self.repo).count(), 3)
        self.assertEqual(CodeSymbol.objects.filter(repository=self.repo).count(), 3)
        self.assertEqual(CodeChunk.objects.filter(repository=self.repo).count(), 3)
        self.assertEqual(CodeDependency.objects.filter(repository=self.repo).count(), 2)
        self.assertEqual(idx1.indexed_files, 3)

        # Also create a file in another user's repository with identical path "src/c.py" to verify tenant isolation
        other_installation = GitHubInstallation.objects.create(
            user=self.other_user,
            installation_id=999888,
            account_login="other-org",
            status=GitHubInstallation.Status.ACTIVE,
        )
        other_repo = Repository.objects.create(
            installation=other_installation,
            owner=self.other_user,
            github_repo_id=999123,
            name="other-repo",
            full_name="other-org/other-repo",
            is_active=True,
        )
        other_batch = {
            "branch": "main",
            "files": [
                {
                    "path": "src/c.py",
                    "language": "python",
                    "content_hash": "hash_other_c",
                    "symbols": [{"name": "other_func_c", "qualified_name": "src.c.other_func_c", "kind": "function", "start_line": 1, "end_line": 5}],
                    "chunks": [],
                }
            ],
        }
        save_repository_index_batch(other_repo, other_batch)
        self.assertEqual(IndexedFile.objects.filter(repository=other_repo).count(), 1)

        # 2. Delete single file: src/c.py
        del_single_batch = {
            "branch": "main",
            "commit_sha": "sha-del-1",
            "total_files": 2,
            "deleted_files": ["src/c.py"],
            "files": [],  # no new or modified files
            "resolved_dependencies": [],
        }
        idx2 = save_repository_index_batch(self.repo, del_single_batch)

        # Assert src/c.py is gone from self.repo
        self.assertFalse(IndexedFile.objects.filter(repository=self.repo, path="src/c.py").exists())
        self.assertEqual(IndexedFile.objects.filter(repository=self.repo).count(), 2)
        self.assertFalse(CodeSymbol.objects.filter(repository=self.repo, name="func_c").exists())
        self.assertEqual(CodeSymbol.objects.filter(repository=self.repo).count(), 2)
        self.assertEqual(CodeChunk.objects.filter(repository=self.repo).count(), 2)

        # Verify dependency from src/b.py targeting src/c.py has target_file=None and is_internal=False
        dep_b_to_c = CodeDependency.objects.filter(repository=self.repo, source_file__path="src/b.py").first()
        self.assertIsNotNone(dep_b_to_c)
        self.assertIsNone(dep_b_to_c.target_file)
        self.assertFalse(dep_b_to_c.is_internal)

        # Verify remaining files src/a.py and src/b.py are intact
        self.assertTrue(IndexedFile.objects.filter(repository=self.repo, path="src/a.py").exists())
        self.assertTrue(IndexedFile.objects.filter(repository=self.repo, path="src/b.py").exists())
        self.assertEqual(idx2.indexed_files, 2)
        self.assertEqual(idx2.total_symbols, 2)
        self.assertEqual(idx2.total_chunks, 2)

        # Verify tenant isolation: other_repo's src/c.py was NOT affected
        self.assertTrue(IndexedFile.objects.filter(repository=other_repo, path="src/c.py").exists())
        self.assertEqual(IndexedFile.objects.filter(repository=other_repo).count(), 1)

        # 3. Idempotent re-indexing with the same deleted file
        idx3 = save_repository_index_batch(self.repo, del_single_batch)
        self.assertEqual(IndexedFile.objects.filter(repository=self.repo).count(), 2)
        self.assertEqual(idx3.indexed_files, 2)

        # 4. Delete multiple remaining files: src/a.py and src/b.py (empty repo)
        del_multi_batch = {
            "branch": "main",
            "commit_sha": "sha-del-all",
            "total_files": 0,
            "deleted_files": ["src/a.py", "src/b.py"],
            "files": [],
            "resolved_dependencies": [],
        }
        idx4 = save_repository_index_batch(self.repo, del_multi_batch)
        self.assertEqual(IndexedFile.objects.filter(repository=self.repo).count(), 0)
        self.assertEqual(CodeSymbol.objects.filter(repository=self.repo).count(), 0)
        self.assertEqual(CodeChunk.objects.filter(repository=self.repo).count(), 0)
        self.assertEqual(CodeDependency.objects.filter(repository=self.repo).count(), 0)
        self.assertEqual(idx4.indexed_files, 0)
        self.assertEqual(idx4.total_symbols, 0)
        self.assertEqual(idx4.total_chunks, 0)

    @override_settings(INTERNAL_SERVICE_SECRET="test-secret-service-key-999")
    def test_internal_repository_intelligence_endpoint(self) -> None:
        """Verify GET /api/v1/internal/repositories/{id}/intelligence/ authentication and response."""
        intel_url = f"/api/v1/internal/repositories/{self.repo.id}/intelligence/"
        api_client = APIClient()

        # 1. Reject request without X-Internal-Service-Key
        resp = api_client.get(intel_url)
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

        # 2. Reject request with invalid X-Internal-Service-Key
        resp = api_client.get(intel_url, HTTP_X_INTERNAL_SERVICE_KEY="invalid-key")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

        # 3. Accept with valid X-Internal-Service-Key
        resp = api_client.get(intel_url, HTTP_X_INTERNAL_SERVICE_KEY="test-secret-service-key-999")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["repository_id"], str(self.repo.id))
        self.assertEqual(resp.data["repository_name"], self.repo.name)
        self.assertIn("architecture_layers", resp.data)
        self.assertIn("circular_dependencies", resp.data)

        # 4. Non-existent repository returns 404
        fake_uuid = "00000000-0000-0000-0000-000000000099"
        resp = api_client.get(
            f"/api/v1/internal/repositories/{fake_uuid}/intelligence/",
            HTTP_X_INTERNAL_SERVICE_KEY="test-secret-service-key-999",
        )
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)

        # 5. Inactive repository returns 404
        self.repo.is_active = False
        self.repo.save(update_fields=["is_active"])
        resp = api_client.get(intel_url, HTTP_X_INTERNAL_SERVICE_KEY="test-secret-service-key-999")
        self.assertEqual(resp.status_code, status.HTTP_404_NOT_FOUND)


def _basis_vec(index: int, weight_other: int | None = None, weight_other_val: float = 0.0) -> list[float]:
    """Build deterministic normalized 1536-dim basis vectors for exact pgvector CosineDistance tests."""
    import math

    vec = [0.0] * 1536
    vec[index] = 1.0
    if weight_other is not None:
        vec[weight_other] = weight_other_val
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


class Step15PgvectorHybridRetrievalTestCase(TestCase):
    """Comprehensive Step 15 PostgreSQL pgvector, FTS, RRF fusion, reuse, and security tests."""

    def setUp(self) -> None:
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="rag-owner@nex.dev",
            firebase_uid="uid-rag-owner-001",
        )
        self.other_user = User.objects.create_user(
            email="rag-other@nex.dev",
            firebase_uid="uid-rag-other-002",
        )
        self.inst = GitHubInstallation.objects.create(
            user=self.user,
            installation_id=998877,
            account_login="nex-rag-org",
            status=GitHubInstallation.Status.ACTIVE,
        )
        self.other_inst = GitHubInstallation.objects.create(
            user=self.other_user,
            installation_id=998878,
            account_login="nex-rag-other",
            status=GitHubInstallation.Status.ACTIVE,
        )
        self.repo = Repository.objects.create(
            installation=self.inst,
            owner=self.user,
            github_repo_id=77001,
            name="rag-core",
            full_name="nex-rag-org/rag-core",
            is_active=True,
        )
        self.other_repo = Repository.objects.create(
            installation=self.other_inst,
            owner=self.other_user,
            github_repo_id=77002,
            name="rag-secret",
            full_name="nex-rag-other/rag-secret",
            is_active=True,
        )

        # Index 3 distinct code chunks with orthogonal pgvector directions:
        # dim 0: semantic authentication token concept (keyword mentions 'session cookie' instead of 'jwt')
        # dim 1: lexical/both match ('verify_jwt_token')
        # dim 2: billing invoices
        self.vec_concept_auth = _basis_vec(0)
        self.vec_hybrid_jwt = _basis_vec(0, weight_other=1, weight_other_val=0.8)
        self.vec_billing = _basis_vec(2)
        self.vec_other_repo = _basis_vec(0)

        save_repository_index_batch(
            self.repo,
            {
                "branch": "main",
                "commit_sha": "a" * 40,
                "total_files": 3,
                "indexed_files": 3,
                "total_symbols": 3,
                "total_chunks": 3,
                "embedding_model": "text-embedding-3-small",
                "embedding_dimensions": 1536,
                "files": [
                    {
                        "path": "apps/security/session_guard.py",
                        "language": "python",
                        "content_hash": "hash-session",
                        "size_bytes": 240,
                        "symbols": [
                            {
                                "name": "validate_bearer_credential",
                                "qualified_name": "apps.security.session_guard.validate_bearer_credential",
                                "kind": "function",
                                "start_line": 1,
                                "end_line": 12,
                                "docstring": "Validates bearer identity claims and expiration timestamps.",
                            }
                        ],
                        "chunks": [
                            {
                                "chunk_type": "symbol",
                                "symbol_name": "apps.security.session_guard.validate_bearer_credential",
                                "start_line": 1,
                                "end_line": 12,
                                "content": "def validate_bearer_credential(header: str) -> dict:\n    return decode_claims(header)\n",
                                "content_hash": "chunk-hash-session",
                                "language": "python",
                                "embedding": self.vec_concept_auth,
                                "embedding_model": "text-embedding-3-small",
                                "embedding_dimensions": 1536,
                            }
                        ],
                    },
                    {
                        "path": "apps/auth/jwt_handler.py",
                        "language": "python",
                        "content_hash": "hash-jwt",
                        "size_bytes": 320,
                        "symbols": [
                            {
                                "name": "verify_jwt_token",
                                "qualified_name": "apps.auth.jwt_handler.verify_jwt_token",
                                "kind": "function",
                                "start_line": 10,
                                "end_line": 30,
                                "docstring": "Verify signed JWT access token and return user principal.",
                            }
                        ],
                        "chunks": [
                            {
                                "chunk_type": "symbol",
                                "symbol_name": "apps.auth.jwt_handler.verify_jwt_token",
                                "start_line": 10,
                                "end_line": 30,
                                "content": "def verify_jwt_token(token: str) -> User:\n    return jwt.decode(token, SECRET_KEY)\n",
                                "content_hash": "chunk-hash-jwt",
                                "language": "python",
                                "embedding": self.vec_hybrid_jwt,
                                "embedding_model": "text-embedding-3-small",
                                "embedding_dimensions": 1536,
                            }
                        ],
                    },
                    {
                        "path": "apps/billing/invoices.py",
                        "language": "python",
                        "content_hash": "hash-billing",
                        "size_bytes": 180,
                        "symbols": [
                            {
                                "name": "generate_monthly_invoice",
                                "qualified_name": "apps.billing.invoices.generate_monthly_invoice",
                                "kind": "function",
                                "start_line": 1,
                                "end_line": 15,
                                "docstring": "Build PDF invoice ledger for customer subscription.",
                            }
                        ],
                        "chunks": [
                            {
                                "chunk_type": "symbol",
                                "symbol_name": "apps.billing.invoices.generate_monthly_invoice",
                                "start_line": 1,
                                "end_line": 15,
                                "content": "def generate_monthly_invoice(account_id: str) -> bytes:\n    return b'%PDF'\n",
                                "content_hash": "chunk-hash-billing",
                                "language": "python",
                                "embedding": self.vec_billing,
                                "embedding_model": "text-embedding-3-small",
                                "embedding_dimensions": 1536,
                            }
                        ],
                    },
                ],
                "resolved_dependencies": [
                    {
                        "source_file": "apps/auth/jwt_handler.py",
                        "target_file": "apps/security/session_guard.py",
                        "dependency_type": "import",
                        "target_module": "apps.security.session_guard",
                        "is_internal": True,
                    }
                ],
            },
        )

        # Populate unrelated tenant repository with identical vector to test cross-repo isolation
        save_repository_index_batch(
            self.other_repo,
            {
                "files": [
                    {
                        "path": "secret/tenant_vault.py",
                        "language": "python",
                        "content_hash": "other-hash",
                        "symbols": [],
                        "chunks": [
                            {
                                "chunk_type": "code_block",
                                "start_line": 1,
                                "end_line": 5,
                                "content": "def verify_jwt_token(): return 'LEAKED_OTHER_TENANT'",
                                "content_hash": "other-chunk-hash",
                                "language": "python",
                                "embedding": self.vec_other_repo,
                            }
                        ],
                    }
                ]
            },
        )

    def test_pgvector_semantic_search_cosine_distance_and_isolation(self) -> None:
        """pgvector CosineDistance ranks closest vector first and excludes other repositories."""
        # Query aligns closely with vec_concept_auth (dim 0)
        hits = semantic_search_repository_chunks(
            repository=self.repo,
            query_vector=self.vec_concept_auth,
            limit=5,
        )
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(hits[0]["file_path"], "apps/security/session_guard.py")
        self.assertGreater(hits[0]["similarity_score"], 0.99)
        self.assertEqual(hits[0]["semantic_rank"], 1)
        # Ensure other_repo secret file NEVER leaks into semantic results
        returned_paths = {h["file_path"] for h in hits}
        self.assertNotIn("secret/tenant_vault.py", returned_paths)

    def test_postgresql_fts_and_rrf_hybrid_fusion(self) -> None:
        """Hybrid RRF fusion combines pgvector semantic ranking and PostgreSQL FTS lexical ranking."""
        # Pure lexical FTS finds exact function verify_jwt_token at rank 1
        lex_hits = lexical_search_repository_intelligence(
            repository=self.repo,
            query="verify_jwt_token",
            limit=5,
        )
        self.assertGreaterEqual(len(lex_hits), 1)
        self.assertEqual(lex_hits[0]["file_path"], "apps/auth/jwt_handler.py")
        self.assertEqual(lex_hits[0]["lexical_rank"], 1)

        # Hybrid search: query="verify_jwt_token" + vector near dim0/dim1 boosts jwt_handler via both channels!
        query_vec = _basis_vec(0, weight_other=1, weight_other_val=0.8)
        payload = hybrid_search_repository_intelligence(
            repository=self.repo,
            query="verify_jwt_token",
            query_vector=query_vec,
            mode="hybrid",
            include_dependencies=True,
            limit=5,
        )
        self.assertFalse(payload["degraded"])
        self.assertEqual(payload["retrieval_mode_used"], "hybrid")
        results = payload["results"]
        self.assertGreaterEqual(len(results), 2)
        top = results[0]
        self.assertEqual(top["file_path"], "apps/auth/jwt_handler.py")
        self.assertEqual(top["retrieval_source"], "hybrid")
        self.assertIn("semantic", top["retrieval_sources"])
        self.assertIn("lexical", top["retrieval_sources"])
        self.assertIn("apps/security/session_guard.py", top["dependencies"]["imports"])

    def test_chunk_embedding_reuse_backfill_and_incomplete_inventory_safety(self) -> None:
        """Reused chunk hashes keep DB vectors; missing embeddings trigger backfill; incomplete inventory never deletes."""
        reusable = get_reusable_chunk_hashes(self.repo)
        self.assertIn("chunk-hash-jwt", reusable)

        # Re-save jwt_handler with reuse_existing_embedding=True (no vector payload sent)
        save_repository_index_batch(
            self.repo,
            {
                "inventory_complete": False,  # Even if deleted_files supplied, incomplete blocks deletion
                "deleted_files": ["apps/billing/invoices.py"],
                "files": [
                    {
                        "path": "apps/auth/jwt_handler.py",
                        "language": "python",
                        "content_hash": "hash-jwt-v2",
                        "symbols": [
                            {
                                "name": "verify_jwt_token",
                                "qualified_name": "apps.auth.jwt_handler.verify_jwt_token",
                                "kind": "function",
                                "start_line": 10,
                                "end_line": 30,
                            }
                        ],
                        "chunks": [
                            {
                                "chunk_type": "symbol",
                                "symbol_name": "apps.auth.jwt_handler.verify_jwt_token",
                                "start_line": 10,
                                "end_line": 30,
                                "content": "def verify_jwt_token(token: str) -> User:\n    return jwt.decode(token, SECRET_KEY)\n",
                                "content_hash": "chunk-hash-jwt",
                                "reuse_existing_embedding": True,
                            },
                            {
                                "chunk_type": "code_block",
                                "start_line": 31,
                                "end_line": 35,
                                "content": "def missing_embed_fn(): return 1",
                                "content_hash": "chunk-hash-missing-vec",
                                "embedding": None,  # Simulate unembedded chunk needing backfill
                            },
                        ],
                    }
                ],
            },
        )

        # Verify incomplete inventory preserved invoices.py!
        self.assertTrue(IndexedFile.objects.filter(repository=self.repo, path="apps/billing/invoices.py").exists())
        # Verify reused chunk kept its 1536 vector!
        reused_chunk = CodeChunk.objects.get(repository=self.repo, content_hash="chunk-hash-jwt")
        self.assertIsNotNone(reused_chunk.embedding)
        self.assertEqual(len(reused_chunk.embedding), 1536)

        # Verify file with missing chunk embedding is omitted from complete existing_hashes for backfill!
        complete_hashes = get_existing_file_hashes_for_indexing(self.repo)
        self.assertNotIn("apps/auth/jwt_handler.py", complete_hashes)
        self.assertIn("apps/billing/invoices.py", complete_hashes)

    def test_failed_batch_and_invalid_dimension_rollback_safety(self) -> None:
        """FAILED status batches preserve indexed files; malformed vector dimensions roll back atomically."""
        before_files = IndexedFile.objects.filter(repository=self.repo).count()
        failed_idx = save_repository_index_batch(
            self.repo,
            {
                "status": "failed",
                "error_message": "OpenAI quota exceeded during embedding step",
                "files": [],
                "deleted_files": ["apps/billing/invoices.py"],
            },
        )
        self.assertEqual(failed_idx.status, RepositoryIndex.Status.FAILED)
        self.assertIn("quota exceeded", failed_idx.error_message)
        self.assertEqual(IndexedFile.objects.filter(repository=self.repo).count(), before_files)

        # Malformed vector (wrong dims) raises ValueError and rolls back atomically
        with self.assertRaises(ValueError):
            save_repository_index_batch(
                self.repo,
                {
                    "files": [
                        {
                            "path": "apps/broken_dim.py",
                            "language": "python",
                            "content_hash": "broken-dim",
                            "symbols": [],
                            "chunks": [
                                {
                                    "chunk_type": "code_block",
                                    "start_line": 1,
                                    "end_line": 3,
                                    "content": "def bad(): pass",
                                    "content_hash": "bad-dim-hash",
                                    "embedding": [0.1, 0.2],  # Invalid length != 1536
                                }
                            ],
                        }
                    ]
                },
            )
        self.assertFalse(IndexedFile.objects.filter(repository=self.repo, path="apps/broken_dim.py").exists())

    def test_public_search_degradation_and_strict_semantic_error_handling(self) -> None:
        """Public search reports explicit degraded state in hybrid mode and HTTP 503 on semantic-only failure."""
        self.client.force_authenticate(user=self.user)
        url = f"/api/v1/repositories/{self.repo.id}/intelligence/search/"

        # 1. Hybrid mode + embed_query failure => 200 with degraded=True (never silent!)
        with patch(
            "apps.repositories.views.runtime_client.embed_query",
            side_effect=AgentRuntimeUnavailableError("Runtime down"),
        ):
            resp = self.client.get(url, {"q": "verify_jwt_token", "mode": "hybrid"})
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertTrue(resp.data["degraded"])
            self.assertEqual(resp.data["retrieval_mode_used"], "lexical")
            self.assertGreaterEqual(len(resp.data["results"]), 1)

            # 2. Semantic mode + embed_query failure => explicit 503 (never silent lexical swap!)
            sem_resp = self.client.get(url, {"q": "verify_jwt_token", "mode": "semantic"})
            self.assertEqual(sem_resp.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

        # 3. Cross-user access blocked (404 IDOR check)
        other_client = APIClient()
        other_client.force_authenticate(user=self.other_user)
        idor_resp = other_client.get(url, {"q": "verify_jwt_token", "mode": "lexical"})
        self.assertEqual(idor_resp.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(INTERNAL_SERVICE_SECRET="step15-internal-secret-001")
    def test_internal_search_endpoint_auth_and_run_isolation(self) -> None:
        """Internal search enforces HasInternalServiceKey and verifies run_id repository association."""
        url = f"/api/v1/internal/repositories/{self.repo.id}/search/"
        run_same_repo = AgentRun.objects.create(
            user=self.user,
            repository=self.repo,
            command=AgentRun.Command.INSPECT,
            title="Same repo inspect",
        )
        run_other_repo = AgentRun.objects.create(
            user=self.other_user,
            repository=self.other_repo,
            command=AgentRun.Command.INSPECT,
            title="Other repo inspect",
        )

        # 1. Missing service key -> 401
        unauth = self.client.post(url, {"query": "verify_jwt_token"}, format="json")
        self.assertEqual(unauth.status_code, status.HTTP_401_UNAUTHORIZED)

        # 2. Matching service key + mismatched run_id -> 403 Forbidden
        mismatch = self.client.post(
            url,
            {"query": "verify_jwt_token", "run_id": str(run_other_repo.id), "mode": "lexical"},
            format="json",
            HTTP_X_INTERNAL_SERVICE_KEY="step15-internal-secret-001",
        )
        self.assertEqual(mismatch.status_code, status.HTTP_403_FORBIDDEN)

        # 3. Matching service key + authorized run_id -> 200 Hybrid Search with pgvector
        ok = self.client.post(
            url,
            {
                "query": "verify_jwt_token",
                "query_vector": self.vec_hybrid_jwt,
                "run_id": str(run_same_repo.id),
                "mode": "hybrid",
            },
            format="json",
            HTTP_X_INTERNAL_SERVICE_KEY="step15-internal-secret-001",
        )
        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        self.assertEqual(ok.data["retrieval_mode_used"], "hybrid")
        self.assertEqual(ok.data["results"][0]["file_path"], "apps/auth/jwt_handler.py")
