"""
NEX Agent Runtime — Repository Intelligence Package (Step 14).
"""

from app.agents.repo_intelligence.architecture import classify_architecture_layers
from app.agents.repo_intelligence.chunker import chunk_source_file
from app.agents.repo_intelligence.dependencies import (
    build_dependency_graph,
    find_circular_dependencies,
    resolve_dependency_target_file,
)
from app.agents.repo_intelligence.discovery import discover_repository_structure
from app.agents.repo_intelligence.impact import analyze_change_impact
from app.agents.repo_intelligence.indexer import RepositoryIndexer, repository_indexer
from app.agents.repo_intelligence.parser import (
    compute_sha256,
    detect_file_language_and_type,
    parse_code_file,
    parse_python_code,
)
from app.agents.repo_intelligence.schemas import (
    ArchitectureLayerFinding,
    CircularDependency,
    DiscoveredRepoStructure,
    ExtractedChunk,
    ExtractedDependency,
    ExtractedSymbol,
    FileParseResult,
    ImpactReport,
)

__all__ = [
    "ArchitectureLayerFinding",
    "CircularDependency",
    "DiscoveredRepoStructure",
    "ExtractedChunk",
    "ExtractedDependency",
    "ExtractedSymbol",
    "FileParseResult",
    "ImpactReport",
    "RepositoryIndexer",
    "analyze_change_impact",
    "build_dependency_graph",
    "chunk_source_file",
    "classify_architecture_layers",
    "compute_sha256",
    "detect_file_language_and_type",
    "discover_repository_structure",
    "find_circular_dependencies",
    "parse_code_file",
    "parse_python_code",
    "repository_indexer",
    "resolve_dependency_target_file",
]
