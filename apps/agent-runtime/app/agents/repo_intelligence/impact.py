"""
NEX Agent Runtime — Change Impact Analysis Engine (Step 14).

Analyzes the downstream impact of a proposed file or symbol change:
directly dependent modules, transitive blast radius, affected automated tests,
and affected API endpoints with concrete relationship evidence.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.agents.repo_intelligence.schemas import ExtractedDependency, ImpactReport


def analyze_change_impact(
    target_component: str,
    all_dependencies: list[ExtractedDependency],
    file_inventory: list[str] | None = None,
    max_depth: int = 3,
) -> ImpactReport:
    """
    Compute structured impact blast radius for a modified file or symbol.

    Args:
        target_component: File path (e.g. 'apps/repositories/models.py') or symbol name.
        all_dependencies: Extracted dependency relationships across repository.
        file_inventory: Complete repository file list for classification.
        max_depth: Maximum transitive depth traversal.
    """
    target_norm = target_component.replace("\\", "/").strip()
    target_stem = Path(target_norm).stem.lower()

    # Build reverse dependency map: target_file -> set of source_files that import it
    reverse_deps: dict[str, set[str]] = {}
    evidence_map: dict[tuple[str, str], ExtractedDependency] = {}

    for dep in all_dependencies:
        src = dep.source_file
        tgt = dep.target_file

        # Check if dep points to target
        if tgt:
            reverse_deps.setdefault(tgt, set()).add(src)
            evidence_map[(src, tgt)] = dep

        # Also match module name or symbol
        if dep.target_module and (
            target_norm in dep.target_module
            or target_stem in dep.target_module.lower().split(".")
        ):
            reverse_deps.setdefault(target_norm, set()).add(src)
            evidence_map[(src, target_norm)] = dep

    # 1. Directly affected files
    direct_affected = sorted(reverse_deps.get(target_norm, set()))
    if not direct_affected:
        # Check by filename / stem matching in reverse_deps keys
        for k, sources in reverse_deps.items():
            if target_stem and (target_stem == Path(k).stem.lower() or target_norm in k):
                direct_affected = sorted(set(direct_affected) | sources)

    # Remove self from affected if present
    direct_set = {f for f in direct_affected if f != target_norm}

    # 2. Transitive BFS traversal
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

    # 3. Categorize affected tests and API boundaries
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

    # 4. Compile evidence
    evidence: list[dict[str, Any]] = []
    for src in direct_set:
        for tgt in (target_norm,):
            found_dep = evidence_map.get((src, tgt))
            if found_dep:
                evidence.append(
                    {
                        "source": src,
                        "relationship": found_dep.dependency_type,
                        "imported_symbol": found_dep.target_symbol or found_dep.target_module,
                        "confidence": found_dep.confidence,
                    }
                )

    confidence = "high" if direct_set else "low"
    limitations: list[str] = [
        "Dynamic runtime imports and reflection-based references are not statically traceable.",
        "External runtime consumer impact outside this repository workspace is not covered.",
    ]

    return ImpactReport(
        changed_component=target_component,
        directly_affected_files=sorted(direct_set),
        transitively_affected_files=sorted(transitive_set),
        affected_tests=sorted(affected_tests),
        affected_api_boundaries=sorted(affected_apis),
        evidence=evidence[:20],
        confidence=confidence,
        limitations=limitations,
    )
