"""
NEX Agent Runtime — Deterministic Technology Detection (Phase 4).

Extracts languages, frameworks, databases, and tools from repository
manifests and file inventories with high confidence and version extraction.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.agents.inspect_schemas import TechnologyItem


def _clean_version(ver_str: str) -> str:
    """Clean semantic version string by stripping operators like ^, ~, >=, ==."""
    cleaned = re.sub(r"^[=~><^!\s]+", "", ver_str).strip()
    return cleaned.split(",")[0].strip()


def detect_technologies_from_context(
    manifests: dict[str, str],
    file_inventory: list[str],
    stats: dict[str, Any] | None = None,
) -> list[TechnologyItem]:
    """
    Detect languages, frameworks, databases, and tools deterministically.

    Args:
        manifests: Mapping of manifest filename/path to file text content.
        file_inventory: List of relative file paths in repository.
        stats: Optional stats dict from context collector.

    Returns:
        Deduplicated list of TechnologyItem instances.
    """
    detected: dict[tuple[str, str], TechnologyItem] = {}

    def _add_tech(
        name: str,
        category: str,
        version: str | None = None,
        confidence: float = 1.0,
        source: str = "",
    ) -> None:
        key = (name.lower(), category.lower())
        if key not in detected or (version and not detected[key].version):
            detected[key] = TechnologyItem(
                name=name,
                category=category,
                version=version,
                confidence=confidence,
                source=source,
            )

    # 1. Languages from extensions
    ext_lang_map = {
        ".py": "Python",
        ".ts": "TypeScript",
        ".tsx": "TypeScript",
        ".js": "JavaScript",
        ".jsx": "JavaScript",
        ".go": "Go",
        ".rs": "Rust",
        ".java": "Java",
        ".rb": "Ruby",
        ".php": "PHP",
        ".sh": "Shell",
        ".sql": "SQL",
        ".html": "HTML",
        ".css": "CSS",
    }
    for path in file_inventory:
        dot_idx = path.rfind(".")
        if dot_idx != -1:
            ext = path[dot_idx:].lower()
            if ext in ext_lang_map:
                lang = ext_lang_map[ext]
                _add_tech(lang, "language", confidence=1.0, source="file_inventory")

    # If stats provided language hints
    if stats and "languages" in stats:
        for lang in stats["languages"]:
            _add_tech(lang, "language", confidence=1.0, source="context_stats")

    # 2. Inspect manifests
    for manifest_path, content in manifests.items():
        base_name = manifest_path.split("/")[-1].lower()

        # Python manifests: pyproject.toml, requirements.txt, Pipfile, setup.py
        if base_name in {"pyproject.toml", "requirements.txt", "pipfile", "setup.py"}:
            _add_tech("Python", "language", confidence=1.0, source=f"manifest:{base_name}")

            patterns = [
                ("Django", "framework", r"(?:^|\n|[\"'\s,])django(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("FastAPI", "framework", r"(?:^|\n|[\"'\s,])fastapi(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("Flask", "framework", r"(?:^|\n|[\"'\s,])flask(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("LangGraph", "framework", r"(?:^|\n|[\"'\s,])langgraph(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("LangChain", "framework", r"(?:^|\n|[\"'\s,])langchain(?:-core)?(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("Celery", "tool", r"(?:^|\n|[\"'\s,])celery(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("SQLAlchemy", "framework", r"(?:^|\n|[\"'\s,])sqlalchemy(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("Pydantic", "framework", r"(?:^|\n|[\"'\s,])pydantic(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("Pytest", "tool", r"(?:^|\n|[\"'\s,])pytest(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("Ruff", "tool", r"(?:^|\n|[\"'\s,])ruff(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("MyPy", "tool", r"(?:^|\n|[\"'\s,])mypy(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("PostgreSQL", "database", r"(?:^|\n|[\"'\s,])psycopg[0-9]*(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
                ("Redis", "database", r"(?:^|\n|[\"'\s,])redis(?:[=><~!\s]+([0-9a-zA-Z\.\-]+))?"),
            ]
            for tech_name, category, pattern in patterns:
                match = re.search(pattern, content, re.IGNORECASE)
                if match:
                    raw_ver = match.group(1) if match.groups() else None
                    version = _clean_version(raw_ver) if raw_ver else None
                    _add_tech(tech_name, category, version=version, confidence=1.0, source=f"manifest:{base_name}")

        # Node / JS manifests: package.json
        elif base_name == "package.json":
            _add_tech("JavaScript", "language", confidence=1.0, source="manifest:package.json")
            try:
                pkg_data = json.loads(content)
                deps = {}
                if isinstance(pkg_data, dict):
                    deps.update(pkg_data.get("dependencies", {}))
                    deps.update(pkg_data.get("devDependencies", {}))

                known_pkg_map = {
                    "react": ("React", "framework"),
                    "react-dom": ("React", "framework"),
                    "next": ("Next.js", "framework"),
                    "vue": ("Vue", "framework"),
                    "@angular/core": ("Angular", "framework"),
                    "svelte": ("Svelte", "framework"),
                    "express": ("Express", "framework"),
                    "@nestjs/core": ("NestJS", "framework"),
                    "vite": ("Vite", "tool"),
                    "tailwindcss": ("TailwindCSS", "tool"),
                    "typescript": ("TypeScript", "language"),
                    "jest": ("Jest", "tool"),
                    "vitest": ("Vitest", "tool"),
                    "axios": ("Axios", "tool"),
                    "zustand": ("Zustand", "tool"),
                    "redux": ("Redux", "tool"),
                }
                for pkg_key, (tech_name, category) in known_pkg_map.items():
                    if pkg_key in deps:
                        ver = _clean_version(str(deps[pkg_key]))
                        _add_tech(tech_name, category, version=ver, confidence=1.0, source="manifest:package.json")
            except (json.JSONDecodeError, TypeError):
                pass

        # Rust manifest: Cargo.toml
        elif base_name == "cargo.toml":
            _add_tech("Rust", "language", confidence=1.0, source="manifest:Cargo.toml")
            rust_crates = [
                ("Tokio", "framework", r'tokio\s*='),
                ("Actix-web", "framework", r'actix-web\s*='),
                ("Axum", "framework", r'axum\s*='),
                ("Serde", "framework", r'serde\s*='),
            ]
            for crate, cat, pat in rust_crates:
                if re.search(pat, content, re.IGNORECASE):
                    _add_tech(crate, cat, confidence=1.0, source="manifest:Cargo.toml")

        # Go manifest: go.mod
        elif base_name == "go.mod":
            _add_tech("Go", "language", confidence=1.0, source="manifest:go.mod")
            go_mods = [
                ("Gin", "framework", r'github\.com/gin-gonic/gin'),
                ("Fiber", "framework", r'github\.com/gofiber/fiber'),
                ("Echo", "framework", r'github\.com/labstack/echo'),
            ]
            for gname, cat, pat in go_mods:
                if re.search(pat, content, re.IGNORECASE):
                    _add_tech(gname, cat, confidence=1.0, source="manifest:go.mod")

        # Docker manifests
        elif "docker" in base_name:
            _add_tech("Docker", "infra", confidence=1.0, source=f"manifest:{base_name}")
            db_docker_map = [
                ("PostgreSQL", "database", r'postgres(?:ql)?:'),
                ("Redis", "database", r'redis:'),
                ("MySQL", "database", r'mysql:'),
                ("MongoDB", "database", r'mongo(?:db)?:'),
                ("Nginx", "infra", r'nginx:'),
                ("RabbitMQ", "infra", r'rabbitmq:'),
            ]
            for dname, cat, pat in db_docker_map:
                if re.search(pat, content, re.IGNORECASE):
                    _add_tech(dname, cat, confidence=0.95, source=f"manifest:{base_name}")

    # Return sorted by category, then name
    return sorted(detected.values(), key=lambda t: (t.category, t.name))
