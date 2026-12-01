"""
NEX Agent Runtime — Repository Intelligence Data Schemas (Step 14).

Defines structured Pydantic models for discovered repository structure,
extracted code symbols, dependencies, semantic code chunks, architectural
layers, and change impact reports.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class DiscoveredRepoStructure(BaseModel):
    """Normalized structural metadata discovered from repository workspace."""

    name: str = ""
    languages: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    package_managers: list[str] = Field(default_factory=list)
    manifests: list[str] = Field(default_factory=list)
    entry_points: list[str] = Field(default_factory=list)
    source_dirs: list[str] = Field(default_factory=list)
    test_dirs: list[str] = Field(default_factory=list)
    monorepo: bool = False
    workspaces: list[str] = Field(default_factory=list)
    total_files: int = 0
    total_bytes: int = 0


class ExtractedSymbol(BaseModel):
    """AST-extracted symbol representing class, method, function, or declaration."""

    name: str
    qualified_name: str
    kind: str  # 'class', 'function', 'method', 'variable', 'interface', 'type'
    start_line: int
    end_line: int
    docstring: str = ""
    content_hash: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExtractedDependency(BaseModel):
    """Import or module reference between components."""

    source_file: str
    target_module: str
    target_symbol: str = ""
    source_symbol: str = ""
    dependency_type: str = "import"  # 'import', 'package', 'call', 'config'
    is_internal: bool = True
    confidence: str = "confirmed"  # 'confirmed', 'inferred', 'unresolved'
    target_file: str | None = None


class ExtractedChunk(BaseModel):
    """Bounded code chunk with line numbers, content, hash, and optional embedding."""

    chunk_type: str = "code_block"  # 'symbol', 'module_header', 'code_block', 'manifest'
    start_line: int
    end_line: int
    content: str
    content_hash: str
    language: str = ""
    symbol_name: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    embedding: list[float] | None = None
    embedding_model: str = ""
    embedding_dimensions: int | None = None
    reuse_existing_embedding: bool = False


class FileParseResult(BaseModel):
    """Aggregate static intelligence parsed from a single repository file."""

    path: str
    language: str = ""
    file_type: str = "code"
    size_bytes: int = 0
    content_hash: str = ""
    symbols: list[ExtractedSymbol] = Field(default_factory=list)
    dependencies: list[ExtractedDependency] = Field(default_factory=list)
    chunks: list[ExtractedChunk] = Field(default_factory=list)
    is_binary: bool = False
    is_excluded: bool = False
    exclusion_reason: str = ""
    parsing_status: str = "success"  # 'success', 'partial', 'unsupported_language'


class ArchitectureLayerFinding(BaseModel):
    """Architectural classification finding backed by repository file evidence."""

    layer_name: str  # 'api', 'domain', 'data', 'jobs', 'config', 'tests'
    title: str
    description: str
    components: list[str] = Field(default_factory=list)
    evidence_files: list[str] = Field(default_factory=list)


class CircularDependency(BaseModel):
    """Circular dependency chain detected between modules."""

    cycle: list[str] = Field(default_factory=list)
    length: int = 0


class ImpactReport(BaseModel):
    """Structured impact analysis report for a changed file or symbol."""

    changed_component: str
    directly_affected_files: list[str] = Field(default_factory=list)
    transitively_affected_files: list[str] = Field(default_factory=list)
    affected_tests: list[str] = Field(default_factory=list)
    affected_api_boundaries: list[str] = Field(default_factory=list)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    confidence: str = "high"  # 'high', 'medium', 'low'
    limitations: list[str] = Field(default_factory=list)
