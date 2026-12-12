"""NEX Coding Agent — Repository-Aware Task Analyzer (Step 18.2).

Reuses Step 15 Hybrid RAG (`retrieve_repository_evidence`) and Step 18.1
`RepositoryIntelligenceBoundary` without duplicating indexing or bypassing
repository/AgentRun ownership boundaries.
"""

from __future__ import annotations

from typing import Any

from app.agents.coding.contracts import (
    CodingTask,
    RepositoryAnalysis,
    RepositoryContextRef,
    TaskUnderstanding,
    validate_safe_relative_path,
)
from app.agents.repo_intelligence.retriever import (
    DEFAULT_RAG_MAX_CONTEXT_CHARS,
    RetrievalBundle,
    format_untrusted_evidence_context,
    retrieve_repository_evidence,
)


def _unique_ordered(items: list[str]) -> list[str]:
    return list(dict.fromkeys(i for i in items if i))


def _derive_module(file_path: str) -> str:
    parts = [p for p in file_path.split("/") if p]
    if len(parts) >= 3 and parts[0] == "apps":
        return "/".join(parts[:3])
    if len(parts) >= 2:
        return "/".join(parts[:2])
    return parts[0] if parts else ""


class RepositoryTaskAnalyzer:
    """Retrieves and analyzes repository context strictly within authorized scope."""

    async def retrieve_and_analyze_with_items(
        self,
        *,
        task: CodingTask,
        understanding: TaskUnderstanding,
        limit: int = 8,
        max_context_chars: int = DEFAULT_RAG_MAX_CONTEXT_CHARS,
    ) -> tuple[RepositoryAnalysis, str, list[Any]]:
        """Query Hybrid RAG safely and return analysis, formatted context, and raw items."""
        query_parts = [understanding.primary_objective]
        if understanding.relevant_keywords:
            query_parts.append(" ".join(understanding.relevant_keywords[:8]))
        if task.target_path:
            query_parts.append(task.target_path)
        query = " ".join(part for part in query_parts if part).strip()[:500]

        bundle: RetrievalBundle = await retrieve_repository_evidence(
            repository_id=task.repository_id,
            query=query,
            run_id=task.agent_run_id,
            limit=limit,
            max_context_chars=max_context_chars,
        )

        # Ensure untrusted formatting & char budget are respected even if mocked.
        formatted_context = bundle.formatted_context
        if not formatted_context and bundle.items:
            formatted_context, _ = format_untrusted_evidence_context(
                bundle.items,
                max_chars=max_context_chars,
            )

        evidence_refs: list[RepositoryContextRef] = []
        confirmed_files: list[str] = []
        relevant_modules: list[str] = []
        relevant_symbols: list[str] = []
        api_endpoints: list[str] = []
        models_and_serializers: list[str] = []
        frontend_components: list[str] = []
        test_conventions: list[str] = []
        dependencies: list[str] = []
        patterns: list[str] = []

        for item in bundle.items:
            raw_path = str(item.file_path or "").strip()
            if not raw_path:
                continue
            try:
                safe_path = validate_safe_relative_path(
                    raw_path, allow_empty=False, reject_sensitive=False
                )
            except ValueError:
                continue

            confirmed_files.append(safe_path)
            evidence_refs.append(
                RepositoryContextRef(
                    repository_id=task.repository_id,
                    file_path=safe_path,
                    symbol_name=item.qualified_name or item.name,
                    start_line=max(1, item.start_line),
                    end_line=max(1, item.end_line),
                    retrieval_source=item.retrieval_source,
                    score=float(item.score or 0.0),
                )
            )
            mod = _derive_module(safe_path)
            if mod:
                relevant_modules.append(mod)
            sym = item.qualified_name or item.name
            if sym:
                relevant_symbols.append(f"{safe_path}:{sym}")

            lower = safe_path.lower()
            if any(tok in lower for tok in ("views.py", "urls.py", "router.py", "internal_views.py")):
                api_endpoints.append(safe_path)
            if any(tok in lower for tok in ("models.py", "serializers.py", "schemas.py", "contracts.py")):
                models_and_serializers.append(safe_path)
            if lower.startswith("frontend/") or lower.endswith((".jsx", ".js")):
                frontend_components.append(safe_path)
            if "test" in lower:
                test_conventions.append(safe_path)

            dep_map: dict[str, Any] = item.dependencies or {}
            for dep_key in ("imports", "imported_by"):
                for dep in dep_map.get(dep_key, []) or []:
                    if isinstance(dep, str) and dep.strip():
                        dependencies.append(dep.strip())

        if any(f.startswith("apps/backend/") for f in confirmed_files):
            patterns.append("Django API Gateway + DRF views/serializers/services")
        if any(f.startswith("apps/agent-runtime/") for f in confirmed_files):
            patterns.append("FastAPI Agent Runtime + LangGraph StateGraph workflows")
        if any(f.startswith("frontend/") for f in confirmed_files):
            patterns.append("React JavaScript/JSX (no TypeScript)")

        uncertain_files: list[str] = []
        if task.target_path and task.target_path not in confirmed_files:
            uncertain_files.append(task.target_path)

        constraints = [
            "Django remains the sole public API gateway; FastAPI and sandbox-controller are internal only.",
            "Do not bypass repository/AgentRun ownership or read host paths outside authorized workspace.",
        ]
        if bundle.degraded or bundle.error:
            constraints.append("Repository context retrieval was degraded; verify target files before editing.")

        analysis = RepositoryAnalysis(
            repository_id=task.repository_id,
            relevant_modules=_unique_ordered(relevant_modules),
            existing_implementations=_unique_ordered(confirmed_files),
            architectural_patterns=_unique_ordered(patterns),
            relevant_symbols=_unique_ordered(relevant_symbols),
            api_endpoints=_unique_ordered(api_endpoints),
            models_and_serializers=_unique_ordered(models_and_serializers),
            frontend_components=_unique_ordered(frontend_components),
            test_conventions=_unique_ordered(test_conventions),
            dependencies=_unique_ordered(dependencies)[:30],
            confirmed_files=_unique_ordered(confirmed_files),
            uncertain_files=_unique_ordered(uncertain_files),
            architectural_constraints=constraints,
            evidence_refs=evidence_refs,
            degraded=bool(bundle.degraded or bundle.error),
            degraded_reason=bundle.degraded_reason or bundle.error,
        )
        return analysis, formatted_context, list(bundle.items)

    async def retrieve_and_analyze(
        self,
        *,
        task: CodingTask,
        understanding: TaskUnderstanding,
        limit: int = 8,
        max_context_chars: int = DEFAULT_RAG_MAX_CONTEXT_CHARS,
    ) -> tuple[RepositoryAnalysis, str]:
        """Query Hybrid RAG safely and classify grounded repository structure."""
        analysis, formatted_context, _ = await self.retrieve_and_analyze_with_items(
            task=task,
            understanding=understanding,
            limit=limit,
            max_context_chars=max_context_chars,
        )
        return analysis, formatted_context
