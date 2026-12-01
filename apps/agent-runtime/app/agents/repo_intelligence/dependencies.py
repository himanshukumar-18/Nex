"""
NEX Agent Runtime — Dependency Intelligence & Cycle Detection (Step 14).

Builds repository component dependency graphs, resolves internal imports
to concrete files, tracks package dependencies, and detects circular dependencies.
"""

from __future__ import annotations

import os
from pathlib import Path

from app.agents.repo_intelligence.schemas import (
    CircularDependency,
    ExtractedDependency,
)


def resolve_dependency_target_file(
    source_file: str,
    target_module: str,
    all_files: set[str],
) -> tuple[str | None, bool, str]:
    """
    Attempt to map an import target module to an internal repository file.

    Returns:
        tuple of (target_file_or_none, is_internal, confidence)
    """
    if not target_module:
        return None, False, "unresolved"

    src_dir = str(Path(source_file).parent)

    # 1. Relative import (JS/TS or Python relative)
    if target_module.startswith("."):
        # Normalize relative path
        try:
            rel_candidate = os.path.normpath(os.path.join(src_dir, target_module))
            # Try extensions
            for ext in ("", ".js", ".jsx", ".ts", ".tsx", ".py", "/index.js", "/index.ts", "/__init__.py"):
                candidate = rel_candidate + ext
                if candidate in all_files:
                    return candidate, True, "confirmed"
        except Exception:
            pass
        return None, True, "inferred"

    # 2. Python dotted module resolution (e.g. apps.agent_runs.services)
    dotted_path = target_module.replace(".", "/")
    for ext in (".py", "/__init__.py"):
        candidate = dotted_path + ext
        # Check direct or suffix match in all_files
        if candidate in all_files:
            return candidate, True, "confirmed"
        # Check if any file ends with candidate
        for f in all_files:
            if f.endswith(candidate):
                return f, True, "confirmed"

    # 3. Path alias resolution (e.g. '@/components/ui/Button' -> 'src/components/ui/Button.jsx')
    if target_module.startswith("@/"):
        stripped = target_module[2:]
        for prefix in ("src/", "frontend/src/", ""):
            base = prefix + stripped
            for ext in ("", ".jsx", ".js", ".tsx", ".ts", "/index.js", "/index.jsx"):
                candidate = base + ext
                if candidate in all_files:
                    return candidate, True, "confirmed"

    # 4. If target_module is in all_files directly
    if target_module in all_files:
        return target_module, True, "confirmed"

    # External package or third-party dependency
    return None, False, "unresolved"


def build_dependency_graph(
    dependencies: list[ExtractedDependency],
    all_files: set[str],
) -> tuple[list[ExtractedDependency], list[CircularDependency]]:
    """
    Resolve dependency target files and detect circular import cycles.
    """
    resolved_deps: list[ExtractedDependency] = []
    adj_list: dict[str, set[str]] = {}

    for dep in dependencies:
        target_f, is_int, conf = resolve_dependency_target_file(
            source_file=dep.source_file,
            target_module=dep.target_module,
            all_files=all_files,
        )

        updated_dep = ExtractedDependency(
            source_file=dep.source_file,
            target_module=dep.target_module,
            target_symbol=dep.target_symbol,
            source_symbol=dep.source_symbol,
            dependency_type=dep.dependency_type,
            is_internal=is_int,
            confidence=conf,
            target_file=target_f,
        )
        resolved_deps.append(updated_dep)

        if is_int and target_f and target_f != dep.source_file:
            adj_list.setdefault(dep.source_file, set()).add(target_f)

    # Detect cycles via DFS
    cycles = find_circular_dependencies(adj_list)
    return resolved_deps, cycles


def find_circular_dependencies(adj_list: dict[str, set[str]]) -> list[CircularDependency]:
    """
    Identify simple circular dependency cycles using DFS back-edge detection.
    """
    visited: set[str] = set()
    rec_stack: list[str] = []
    rec_set: set[str] = set()
    detected_cycles: list[CircularDependency] = []
    seen_cycle_fingerprints: set[str] = set()

    def dfs(node: str) -> None:
        visited.add(node)
        rec_stack.append(node)
        rec_set.add(node)

        for neighbor in adj_list.get(node, set()):
            if neighbor not in visited:
                dfs(neighbor)
            elif neighbor in rec_set:
                # Cycle detected from neighbor to current node
                idx = rec_stack.index(neighbor)
                cycle_path = rec_stack[idx:] + [neighbor]
                # Canonical fingerprint so cycle A->B->A is same as B->A->B
                normalized = sorted(cycle_path[:-1])
                fp = "->".join(normalized)
                if fp not in seen_cycle_fingerprints:
                    seen_cycle_fingerprints.add(fp)
                    detected_cycles.append(
                        CircularDependency(cycle=cycle_path, length=len(cycle_path) - 1)
                    )

        rec_set.remove(node)
        rec_stack.pop()

    for n in sorted(adj_list.keys()):
        if n not in visited:
            dfs(n)

    return detected_cycles
