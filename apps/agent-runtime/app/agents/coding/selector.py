"""NEX Coding Agent — Intelligent File Selection Engine (Step 18.3).

Scores, categorizes, deduplicates, and filters candidate repository files
using grounded RAG evidence, plan steps, symbols, and dependency links.
"""

from __future__ import annotations

from typing import Any

from app.agents.coding.contracts import (
    CodingPlan,
    CodingTask,
    FileRelevanceCategory,
    FileSelectionStatus,
    RelationshipConfidence,
    RepositoryAnalysis,
    RepositoryContextRef,
    RepositoryFileCandidate,
    RepositoryFileSelection,
    RepositoryStructureSummary,
    TaskUnderstanding,
    validate_safe_relative_path,
)
from app.agents.repo_intelligence.retriever import (
    RetrievedEvidenceItem,
    retrieve_repository_evidence,
)


def _categorize_file(
    *,
    file_path: str,
    in_plan: bool,
    is_dependency: bool,
    score: float,
    structure: RepositoryStructureSummary,
) -> FileRelevanceCategory:
    lower = file_path.lower()
    if "test" in lower or "spec." in lower or file_path in structure.tests:
        return FileRelevanceCategory.TEST
    if file_path in structure.config_files or file_path in structure.manifests:
        return FileRelevanceCategory.CONFIGURATION
    if file_path in structure.documentation or lower.endswith(".md"):
        return FileRelevanceCategory.DOCUMENTATION
    if in_plan:
        return FileRelevanceCategory.PRIMARY
    if is_dependency:
        return FileRelevanceCategory.DEPENDENCY
    if score >= 0.45:
        return FileRelevanceCategory.PRIMARY
    return FileRelevanceCategory.REFERENCE


def score_file_candidate(
    *,
    file_path: str,
    rag_score: float,
    keywords: list[str],
    symbols: list[str],
    plan_files: set[str],
    dependency_files: set[str],
    target_path: str,
) -> tuple[float, dict[str, float]]:
    """Transparent weighted relevance scoring (0.0..1.0):

    - rag_similarity: 0.35
    - keyword_match:  0.20
    - symbol_module:  0.20
    - plan_step:      0.15
    - dep_test_link:  0.10
    """
    lower = file_path.lower()
    rag_component = round(min(1.0, max(0.0, rag_score)) * 0.35, 4)

    kw_hits = sum(1 for kw in keywords if kw and kw.lower() in lower)
    kw_component = round(min(1.0, kw_hits / 2.0) * 0.20, 4) if keywords else 0.0

    sym_match = 1.0 if (symbols or (target_path and file_path.startswith(target_path))) else 0.0
    sym_component = round(sym_match * 0.20, 4)

    plan_component = 0.15 if file_path in plan_files else 0.0
    dep_component = 0.10 if (file_path in dependency_files or "test" in lower) else 0.0

    total = round(min(1.0, rag_component + kw_component + sym_component + plan_component + dep_component), 4)
    breakdown = {
        "rag_similarity": rag_component,
        "keyword_match": kw_component,
        "symbol_module": sym_component,
        "plan_step": plan_component,
        "dependency_or_test": dep_component,
    }
    return total, breakdown


class RepositoryFileSelector:
    """Produces an evidence-backed RepositoryFileSelection for a CodingTask."""

    async def select_files(
        self,
        *,
        task: CodingTask,
        understanding: TaskUnderstanding,
        plan: CodingPlan,
        analysis: RepositoryAnalysis,
        structure: RepositoryStructureSummary,
        evidence_items: list[RetrievedEvidenceItem] | None = None,
        allow_secondary_rag: bool = True,
    ) -> tuple[RepositoryFileSelection, list[RetrievedEvidenceItem]]:
        items: list[RetrievedEvidenceItem] = list(evidence_items or [])

        # Avoid duplicate RAG calls if valid evidence already covers plan affected_files.
        existing_paths = {it.file_path for it in items if it.file_path}
        uncovered = [f for f in plan.affected_files if f not in existing_paths]
        if allow_secondary_rag and (not items or uncovered) and understanding.relevant_keywords:
            query = " ".join(uncovered[:3] + understanding.relevant_keywords[:5])[:300]
            if query.strip():
                try:
                    extra_bundle = await retrieve_repository_evidence(
                        repository_id=task.repository_id,
                        query=query,
                        run_id=task.agent_run_id,
                        limit=6,
                    )
                    items.extend(extra_bundle.items)
                except Exception:
                    pass

        plan_files = set(plan.affected_files)
        step_file_map: dict[str, list[str]] = {}
        for step in plan.implementation_steps:
            for tf in step.target_files:
                step_file_map.setdefault(tf, []).append(step.step_id)

        # Group items by normalized safe relative file_path (deduplicating hits)
        grouped: dict[str, dict[str, Any]] = {}
        dependency_files: set[str] = set()

        for it in items:
            try:
                safe_path = validate_safe_relative_path(
                    it.file_path, allow_empty=False, reject_sensitive=True
                )
            except ValueError:
                continue

            deps = it.dependencies or {}
            for dep_key in ("imports", "imported_by"):
                for dep_target in deps.get(dep_key, []) or []:
                    if isinstance(dep_target, str) and "/" in dep_target:
                        dependency_files.add(dep_target.strip())

            bucket = grouped.setdefault(
                safe_path,
                {"max_score": 0.0, "refs": [], "symbols": []},
            )
            bucket["max_score"] = max(bucket["max_score"], float(it.score or 0.0))
            sym = it.qualified_name or it.name
            if sym and sym not in bucket["symbols"]:
                bucket["symbols"].append(sym)
            bucket["refs"].append(
                RepositoryContextRef(
                    repository_id=task.repository_id,
                    file_path=safe_path,
                    symbol_name=sym,
                    start_line=max(1, it.start_line),
                    end_line=max(1, it.end_line),
                    retrieval_source=it.retrieval_source,
                    score=float(it.score or 0.0),
                )
            )

        # Fallback refs from analysis.evidence_refs if raw items were not retained
        for ref in analysis.evidence_refs:
            try:
                safe_path = validate_safe_relative_path(
                    ref.file_path, allow_empty=False, reject_sensitive=True
                )
            except ValueError:
                continue
            bucket = grouped.setdefault(
                safe_path,
                {"max_score": ref.score, "refs": [ref], "symbols": [ref.symbol_name] if ref.symbol_name else []},
            )
            if ref not in bucket["refs"]:
                bucket["refs"].append(ref)
            bucket["max_score"] = max(bucket["max_score"], float(ref.score or 0.0))

        selected: list[RepositoryFileCandidate] = []
        excluded: list[RepositoryFileCandidate] = []

        for fpath, data in grouped.items():
            score, breakdown = score_file_candidate(
                file_path=fpath,
                rag_score=data["max_score"],
                keywords=understanding.relevant_keywords,
                symbols=data["symbols"],
                plan_files=plan_files,
                dependency_files=dependency_files,
                target_path=task.target_path,
            )
            in_plan = fpath in plan_files
            is_dep = fpath in dependency_files
            category = _categorize_file(
                file_path=fpath,
                in_plan=in_plan,
                is_dependency=is_dep,
                score=score,
                structure=structure,
            )

            is_relevant = in_plan or is_dep or score >= 0.15 or category == FileRelevanceCategory.TEST
            candidate = RepositoryFileCandidate(
                file_path=fpath,
                relevance_category=category,
                relevance_score=score,
                selection_reason=(
                    f"Matched plan step(s) {step_file_map.get(fpath, [])} and RAG evidence (score={score:.2f})."
                    if in_plan
                    else f"Selected via {category.value} evidence (score={score:.2f})."
                ),
                evidence_refs=data["refs"][:5],
                associated_plan_steps=step_file_map.get(fpath, []),
                confidence=RelationshipConfidence.CONFIRMED,
                selection_status=(
                    FileSelectionStatus.SELECTED if is_relevant else FileSelectionStatus.EXCLUDED
                ),
                score_breakdown=breakdown,
            )
            if is_relevant:
                selected.append(candidate)
            else:
                excluded.append(candidate)

        # Include unconfirmed uncertain_files explicitly as UNCERTAIN candidates (never marked primary/confirmed)
        for u_path in plan.uncertain_files:
            if u_path in grouped:
                continue
            try:
                safe_u = validate_safe_relative_path(u_path, allow_empty=False, reject_sensitive=True)
            except ValueError:
                continue
            selected.append(
                RepositoryFileCandidate(
                    file_path=safe_u,
                    relevance_category=FileRelevanceCategory.UNCERTAIN,
                    relevance_score=0.1,
                    selection_reason="Mentioned in task/plan without confirming RAG evidence.",
                    evidence_refs=[],
                    associated_plan_steps=step_file_map.get(safe_u, []),
                    confidence=RelationshipConfidence.INFERRED,
                    selection_status=FileSelectionStatus.UNCERTAIN,
                    score_breakdown={"rag_similarity": 0.0},
                )
            )

        selected.sort(key=lambda c: (-c.relevance_score, c.file_path))
        selection_complete = not analysis.degraded and len(selected) > 0

        unresolved: list[str] = list(plan.unresolved_questions)
        if not grouped:
            unresolved.append("No confirmed repository files were matched by retrieval evidence.")

        selection = RepositoryFileSelection(
            repository_id=task.repository_id,
            agent_run_id=task.agent_run_id,
            selected_files=selected,
            excluded_files=excluded,
            selection_summary=(
                f"Selected {len(selected)} candidate file(s) "
                f"({sum(1 for s in selected if s.relevance_category == FileRelevanceCategory.PRIMARY)} primary, "
                f"{sum(1 for s in selected if s.relevance_category == FileRelevanceCategory.TEST)} test, "
                f"{sum(1 for s in selected if s.selection_status == FileSelectionStatus.UNCERTAIN)} uncertain); "
                f"excluded {len(excluded)} low-signal file(s)."
            ),
            unresolved_questions=unresolved,
            selection_complete=selection_complete,
        )
        return selection, items
