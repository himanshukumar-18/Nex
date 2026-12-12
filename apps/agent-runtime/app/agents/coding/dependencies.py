"""NEX Coding Agent — Dependency & Impact Analyzer (Step 18.3).

Analyzes confirmed import relationships, inferred architectural links,
circular dependencies, and blast radius without executing repository code.
"""

from __future__ import annotations

from app.agents.coding.contracts import (
    FileRelevanceCategory,
    ImpactSummary,
    RelationshipConfidence,
    RepositoryDependency,
    RepositoryFileSelection,
    validate_safe_relative_path,
)
from app.agents.repo_intelligence.retriever import RetrievedEvidenceItem


def _detect_cycles(edges: list[RepositoryDependency]) -> list[list[str]]:
    """Detect simple cycles over confirmed import edges using bounded DFS."""
    adj: dict[str, list[str]] = {}
    for edge in edges:
        if edge.confidence == RelationshipConfidence.CONFIRMED and edge.relationship_type == "imports":
            adj.setdefault(edge.source_file, []).append(edge.target_file)

    cycles: list[list[str]] = []
    visited: set[str] = set()
    stack: list[str] = []
    on_stack: set[str] = set()

    def _dfs(node: str) -> None:
        visited.add(node)
        stack.append(node)
        on_stack.add(node)
        for nxt in adj.get(node, []):
            if nxt not in visited:
                _dfs(nxt)
            elif nxt in on_stack:
                idx = stack.index(nxt)
                cycle = [*stack[idx:], nxt]
                if cycle not in cycles and len(cycles) < 10:
                    cycles.append(cycle)
        stack.pop()
        on_stack.remove(node)

    for start in sorted(adj):
        if start not in visited:
            _dfs(start)
    return cycles


class RepositoryDependencyAnalyzer:
    """Distinguishes confirmed vs inferred file dependencies and builds ImpactSummary."""

    def analyze(
        self,
        *,
        selection: RepositoryFileSelection,
        evidence_items: list[RetrievedEvidenceItem],
    ) -> tuple[list[RepositoryDependency], ImpactSummary]:
        selected_paths = {c.file_path for c in selection.selected_files}
        dependencies: list[RepositoryDependency] = []
        seen_edges: set[tuple[str, str, str]] = set()

        # 1. Confirmed edges from Repository Intelligence dependency metadata
        for item in evidence_items:
            try:
                src = validate_safe_relative_path(
                    item.file_path, allow_empty=False, reject_sensitive=False
                )
            except ValueError:
                continue

            dep_map = item.dependencies or {}
            for rel_type in ("imports", "imported_by"):
                for target_raw in dep_map.get(rel_type, []) or []:
                    if not isinstance(target_raw, str):
                        continue
                    try:
                        tgt = validate_safe_relative_path(
                            target_raw, allow_empty=False, reject_sensitive=False
                        )
                    except ValueError:
                        continue
                    source_f, target_f = (src, tgt) if rel_type == "imports" else (tgt, src)
                    edge_key = (source_f, target_f, "imports")
                    if edge_key not in seen_edges:
                        seen_edges.add(edge_key)
                        dependencies.append(
                            RepositoryDependency(
                                source_file=source_f,
                                target_file=target_f,
                                relationship_type="imports",
                                confidence=RelationshipConfidence.CONFIRMED,
                                evidence_ref=f"{src}:{item.qualified_name or item.name}",
                            )
                        )

        # 2. Inferred structural edges between selected files (e.g. view -> serializer/model, test -> module)
        views = [p for p in selected_paths if "views.py" in p or "router" in p]
        models_or_ser = [p for p in selected_paths if "models.py" in p or "serializers.py" in p]
        tests = [
            c.file_path
            for c in selection.selected_files
            if c.relevance_category == FileRelevanceCategory.TEST
        ]
        primaries = [
            c.file_path
            for c in selection.selected_files
            if c.relevance_category == FileRelevanceCategory.PRIMARY
        ]

        for v in views:
            v_pkg = "/".join(v.split("/")[:-1])
            for m in models_or_ser:
                if v_pkg and m.startswith(v_pkg):
                    rel = "view_to_serializer" if "serializers" in m else "api_to_model"
                    key = (v, m, rel)
                    if key not in seen_edges:
                        seen_edges.add(key)
                        dependencies.append(
                            RepositoryDependency(
                                source_file=v,
                                target_file=m,
                                relationship_type=rel,
                                confidence=RelationshipConfidence.INFERRED,
                                evidence_ref="package_colocation",
                            )
                        )

        for t in tests:
            for p in primaries:
                p_stem = p.rsplit("/", 1)[-1].split(".")[0]
                if p_stem and p_stem in t:
                    key = (t, p, "test_covers")
                    if key not in seen_edges:
                        seen_edges.add(key)
                        dependencies.append(
                            RepositoryDependency(
                                source_file=t,
                                target_file=p,
                                relationship_type="test_covers",
                                confidence=RelationshipConfidence.INFERRED,
                                evidence_ref="test_naming_match",
                            )
                        )

        dependents = sorted(
            {
                d.source_file
                for d in dependencies
                if d.target_file in primaries and d.source_file not in primaries
            }
        )
        shared_caution = sorted(
            p
            for p in selected_paths
            if any(tok in p.lower() for tok in ("models.py", "contracts.py", "auth", "permissions", "core/"))
        )
        boundaries = sorted(
            {
                "/".join(p.split("/")[:2])
                for p in selected_paths
                if "/" in p
            }
        )
        cycles = _detect_cycles(dependencies)

        impact = ImpactSummary(
            directly_affected=sorted(primaries),
            dependents=dependents,
            related_tests=sorted(tests),
            shared_caution_components=shared_caution,
            integration_boundaries=boundaries,
            regression_areas=sorted({*dependents, *shared_caution}),
            circular_dependencies=cycles,
        )
        return dependencies, impact
