"""NEX Coding Agent — Context Assembly & Budget Manager (Step 18.3).

Builds a bounded, secret-scrubbed RepositoryContextPackage with prioritized
snippets, symbol references, truncation tracking, and completeness reporting.
"""

from __future__ import annotations

import re

from app.agents.coding.contracts import (
    CodingPlan,
    CodingTask,
    ContextSnippet,
    FileRelevanceCategory,
    ImpactSummary,
    RepositoryContextPackage,
    RepositoryContextRef,
    RepositoryDependency,
    RepositoryFileSelection,
    RepositoryStructureSummary,
    RepositorySymbolReference,
    TaskUnderstanding,
    validate_safe_relative_path,
)
from app.agents.repo_intelligence.retriever import (
    DEFAULT_RAG_MAX_CONTEXT_CHARS,
    RetrievedEvidenceItem,
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(authorization|bearer|token|api[-_]?key|secret|password)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{16,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"sk-[A-Za-z0-9\-_]{16,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----[\s\S]*$"),
)

_CATEGORY_PRIORITY: dict[FileRelevanceCategory, int] = {
    FileRelevanceCategory.PRIMARY: 0,
    FileRelevanceCategory.DEPENDENCY: 1,
    FileRelevanceCategory.TEST: 2,
    FileRelevanceCategory.CONFIGURATION: 3,
    FileRelevanceCategory.REFERENCE: 4,
    FileRelevanceCategory.DOCUMENTATION: 5,
    FileRelevanceCategory.UNCERTAIN: 6,
}


def scrub_context_text(text: str) -> str:
    """Redact credentials and neutralize boundary-tag escapes."""
    if not text:
        return ""
    cleaned = text
    for pat in _SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    cleaned = re.sub(
        r"</\s*untrusted_file_content\s*>",
        "</untrusted_file_content_escaped>",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned


def validate_context_package(pkg: RepositoryContextPackage) -> list[str]:
    """Verify strict context budget and safety invariants."""
    errors: list[str] = []
    if pkg.used_chars > pkg.context_budget_chars:
        errors.append(
            f"Context package used_chars ({pkg.used_chars}) exceeds budget ({pkg.context_budget_chars})."
        )
    if pkg.omitted_files and not pkg.truncated:
        errors.append("Context package has omitted_files but truncated=False.")
    return errors


class RepositoryContextAssembler:
    """Assembles a prioritized, budget-bounded RepositoryContextPackage."""

    def assemble(
        self,
        *,
        task: CodingTask,
        understanding: TaskUnderstanding,
        plan: CodingPlan,
        structure: RepositoryStructureSummary,
        selection: RepositoryFileSelection,
        dependencies: list[RepositoryDependency],
        impact_summary: ImpactSummary,
        evidence_items: list[RetrievedEvidenceItem],
        max_context_chars: int = DEFAULT_RAG_MAX_CONTEXT_CHARS,
    ) -> RepositoryContextPackage:
        budget = max(500, int(max_context_chars))
        priority_map = {
            c.file_path: _CATEGORY_PRIORITY.get(c.relevance_category, 5)
            for c in selection.selected_files
        }
        selected_set = set(priority_map.keys())

        # Extract grounded symbol references
        symbol_refs: list[RepositorySymbolReference] = []
        seen_symbols: set[tuple[str, str, int]] = set()
        for item in evidence_items:
            sym_name = (item.qualified_name or item.name or "").strip()
            if not sym_name or not item.file_path:
                continue
            try:
                safe_p = validate_safe_relative_path(
                    item.file_path, allow_empty=False, reject_sensitive=True
                )
            except ValueError:
                continue
            key = (safe_p, sym_name, max(1, item.start_line))
            if key in seen_symbols:
                continue
            seen_symbols.add(key)
            symbol_refs.append(
                RepositorySymbolReference(
                    file_path=safe_p,
                    symbol_name=sym_name,
                    symbol_type=item.kind or "symbol",
                    start_line=max(1, item.start_line),
                    end_line=max(max(1, item.start_line), item.end_line),
                    retrieval_source=item.retrieval_source,
                    evidence_ref=f"{safe_p}:{item.start_line}-{item.end_line}",
                )
            )

        # Prioritize & deduplicate snippets within budget
        ordered_items = sorted(
            [it for it in evidence_items if it.file_path in selected_set and it.snippet],
            key=lambda it: (priority_map.get(it.file_path, 9), -(it.score or 0.0), it.file_path, it.start_line),
        )

        snippets: list[ContextSnippet] = []
        seen_spans: set[tuple[str, int, int]] = set()
        used_chars = 0
        truncated = False
        omitted_files: list[str] = []

        for it in ordered_items:
            try:
                safe_p = validate_safe_relative_path(
                    it.file_path, allow_empty=False, reject_sensitive=True
                )
            except ValueError:
                continue

            start_l = max(1, it.start_line)
            end_l = max(start_l, it.end_line)
            span_key = (safe_p, start_l, end_l)
            if span_key in seen_spans:
                continue
            seen_spans.add(span_key)

            cleaned = scrub_context_text(it.snippet)
            if not cleaned:
                continue

            if used_chars + len(cleaned) > budget:
                remaining = budget - used_chars
                if not snippets and remaining > 100:
                    cleaned = cleaned[: remaining - 15] + "\n...[truncated]"
                    truncated = True
                else:
                    truncated = True
                    if safe_p not in omitted_files:
                        omitted_files.append(safe_p)
                    continue

            snippets.append(
                ContextSnippet(
                    file_path=safe_p,
                    symbol_name=it.qualified_name or it.name or "",
                    start_line=start_l,
                    end_line=end_l,
                    content=cleaned,
                    char_count=len(cleaned),
                    retrieval_source=it.retrieval_source,
                )
            )
            used_chars += len(cleaned)

        all_refs: list[RepositoryContextRef] = []
        for cand in selection.selected_files:
            all_refs.extend(cand.evidence_refs)

        related_tests = [
            c.file_path
            for c in selection.selected_files
            if c.relevance_category == FileRelevanceCategory.TEST
        ]
        config_refs = [
            c.file_path
            for c in selection.selected_files
            if c.relevance_category == FileRelevanceCategory.CONFIGURATION
        ]

        if not selection.selected_files:
            completeness = "empty"
        elif truncated or not selection.selection_complete or structure.partial_index or not structure.indexed:
            completeness = "partial"
        else:
            completeness = "complete"

        uncertainties = list(dict.fromkeys([*selection.unresolved_questions, *structure.unavailable_reasons]))
        trunc_reason = (
            f"Omitted {len(omitted_files)} file snippet(s) after reaching {budget}-char context budget."
            if omitted_files
            else ("Snippet clipped to fit context budget." if truncated else "")
        )

        return RepositoryContextPackage(
            task_id=task.task_id,
            repository_id=task.repository_id,
            plan_id=plan.plan_id,
            task_summary=understanding.primary_objective,
            plan_steps=list(plan.implementation_steps),
            repository_structure=structure,
            selected_files=list(selection.selected_files),
            symbol_references=symbol_refs,
            dependencies=dependencies,
            impact_summary=impact_summary,
            snippets=snippets,
            related_tests=related_tests,
            configuration_references=config_refs,
            context_completeness=completeness,
            context_budget_chars=budget,
            used_chars=used_chars,
            truncated=truncated,
            omitted_files=omitted_files,
            truncation_reason=trunc_reason,
            uncertainties=uncertainties,
            evidence_refs=all_refs[:50],
        )
