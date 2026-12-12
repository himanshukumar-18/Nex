"""NEX Coding Agent — Repository Structure Analyzer (Step 18.3).

Derives a framework-agnostic structural overview from existing Django
Repository Intelligence metadata (`/api/v1/internal/repositories/<id>/intelligence/`)
and grounded retrieval paths, without duplicating indexing or scanning host files.
"""

from __future__ import annotations

import logging
from typing import Any

from app.agents.coding.contracts import (
    CodingTask,
    RepositoryAnalysis,
    RepositoryStructureSummary,
    validate_safe_relative_path,
)
from app.core.http_client import get_http_client_instance

logger = logging.getLogger("agent_runtime.agents.coding.structure")

_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "package.json",
        "package-lock.json",
        "poetry.lock",
        "requirements.txt",
        "go.mod",
        "cargo.toml",
        "pom.xml",
        "build.gradle",
    }
)
_ENTRY_NAMES = frozenset(
    {"main.py", "manage.py", "wsgi.py", "asgi.py", "app.py", "index.js", "index.jsx", "main.jsx"}
)


def _uniq(items: list[str]) -> list[str]:
    return list(dict.fromkeys(i for i in items if i))


def _top_boundary(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 2 and parts[0] in {"apps", "packages", "services", "src"}:
        return "/".join(parts[:2])
    return parts[0] if parts else ""


class RepositoryStructureAnalyzer:
    """Understands repository layout from existing indexed metadata & evidence paths."""

    async def fetch_overview_metadata(self, *, task: CodingTask) -> tuple[dict[str, Any], list[str]]:
        """Query Django InternalRepositoryIntelligenceView with strict run/user scope."""
        reasons: list[str] = []
        try:
            client = await get_http_client_instance()
            resp = await client.get(
                f"/api/v1/internal/repositories/{task.repository_id}/intelligence/",
                params={"run_id": task.agent_run_id, "user_id": task.user_id},
                timeout=5.0,
            )
            if resp.status_code == 200 and isinstance(resp.json(), dict):
                return resp.json(), reasons
            reasons.append(f"Repository intelligence overview returned HTTP {resp.status_code}.")
        except Exception as exc:
            logger.debug("Repository intelligence overview unavailable: %s", type(exc).__name__)
            reasons.append(f"Repository intelligence overview unavailable ({type(exc).__name__}).")
        return {}, reasons

    async def analyze(
        self,
        *,
        task: CodingTask,
        analysis: RepositoryAnalysis,
        overview_data: dict[str, Any] | None = None,
    ) -> RepositoryStructureSummary:
        """Build a framework-agnostic RepositoryStructureSummary from indexed data."""
        unavailable_reasons: list[str] = []
        if overview_data is None:
            overview_data, fetch_reasons = await self.fetch_overview_metadata(task=task)
            unavailable_reasons.extend(fetch_reasons)

        raw_index = overview_data.get("index")
        index_meta: dict[str, Any] = raw_index if isinstance(raw_index, dict) else {}
        indexed_files_count = int(
            index_meta.get("indexed_files_count")
            or overview_data.get("indexed_files_count")
            or 0
        )
        index_status = str(index_meta.get("status") or overview_data.get("status") or "").lower()
        indexed = bool(overview_data) and (indexed_files_count > 0 or index_status in {"ready", "completed", "partial"})
        partial_index = index_status == "partial" or (analysis.degraded and indexed)

        if not overview_data and not analysis.confirmed_files:
            unavailable_reasons.append("No indexed metadata or retrieval evidence available for repository.")

        languages = [str(x) for x in (overview_data.get("languages") or []) if str(x).strip()]
        frameworks = [str(x) for x in (overview_data.get("frameworks") or []) if str(x).strip()]

        # Collect safe repository-relative paths from overview sample_files/architecture + retrieval
        raw_paths: list[str] = list(analysis.confirmed_files)
        for key in ("sample_files", "files", "entry_points"):
            val = overview_data.get(key)
            if isinstance(val, list):
                for entry in val:
                    if isinstance(entry, str):
                        raw_paths.append(entry)
                    elif isinstance(entry, dict) and isinstance(entry.get("path"), str):
                        raw_paths.append(entry["path"])

        arch_layers = overview_data.get("architecture_layers")
        if isinstance(arch_layers, dict):
            for layer_files in arch_layers.values():
                if isinstance(layer_files, list):
                    for entry in layer_files:
                        if isinstance(entry, str):
                            raw_paths.append(entry)

        directories: list[str] = []
        app_boundaries: list[str] = []
        backend_modules: list[str] = []
        frontend_modules: list[str] = []
        config_files: list[str] = []
        entry_points: list[str] = []
        api_routes: list[str] = []
        models: list[str] = []
        serializers_and_schemas: list[str] = []
        services: list[str] = []
        ui_components: list[str] = []
        state_management: list[str] = []
        tests: list[str] = []
        manifests: list[str] = []
        documentation: list[str] = []

        for raw in _uniq(raw_paths):
            try:
                path = validate_safe_relative_path(raw, allow_empty=False, reject_sensitive=False)
            except ValueError:
                continue

            parts = path.split("/")
            if len(parts) > 1:
                directories.append("/".join(parts[:-1]))
            boundary = _top_boundary(path)
            if boundary:
                app_boundaries.append(boundary)

            lower = path.lower()
            basename = parts[-1].lower()

            if basename in _MANIFEST_NAMES or basename.startswith("requirements"):
                manifests.append(path)
            if any(tok in lower for tok in ("config", "settings", "docker-compose", "dockerfile", "vite.config")):
                config_files.append(path)
            if basename in _ENTRY_NAMES:
                entry_points.append(path)
            if any(tok in lower for tok in ("urls.py", "router.py", "views.py", "routes/")):
                api_routes.append(path)
            if "models.py" in lower or "/models/" in lower:
                models.append(path)
            if any(tok in lower for tok in ("serializers.py", "schemas.py", "contracts.py")):
                serializers_and_schemas.append(path)
            if "/services/" in lower or "service.py" in lower or "manager.py" in lower:
                services.append(path)
            if any(tok in lower for tok in ("components/", "pages/", ".jsx", ".tsx", ".vue")):
                ui_components.append(path)
            if any(tok in lower for tok in ("store/", "slices/", "redux", "state.py")):
                state_management.append(path)
            if "test" in lower or "spec." in lower:
                tests.append(path)
            if lower.endswith(".md") or lower.startswith("docs/"):
                documentation.append(path)

            if any(tok in lower for tok in ("backend", "server", "api", ".py")) and "test" not in lower:
                if boundary:
                    backend_modules.append(boundary)
            if any(tok in lower for tok in ("frontend", "web", "client", ".jsx", ".js", ".tsx", ".ts")) and "test" not in lower:
                if boundary:
                    frontend_modules.append(boundary)

        return RepositoryStructureSummary(
            repository_id=task.repository_id,
            indexed=indexed,
            partial_index=partial_index,
            languages=_uniq(languages),
            frameworks=_uniq(frameworks),
            directories=_uniq(directories)[:40],
            app_boundaries=_uniq(app_boundaries)[:20],
            backend_modules=_uniq(backend_modules)[:15],
            frontend_modules=_uniq(frontend_modules)[:15],
            config_files=_uniq(config_files)[:20],
            entry_points=_uniq(entry_points)[:15],
            api_routes=_uniq(api_routes)[:20],
            models=_uniq(models)[:20],
            serializers_and_schemas=_uniq(serializers_and_schemas)[:20],
            services=_uniq(services)[:20],
            ui_components=_uniq(ui_components)[:20],
            state_management=_uniq(state_management)[:15],
            tests=_uniq(tests)[:25],
            manifests=_uniq(manifests)[:15],
            documentation=_uniq(documentation)[:15],
            unavailable_reasons=_uniq(unavailable_reasons),
        )
