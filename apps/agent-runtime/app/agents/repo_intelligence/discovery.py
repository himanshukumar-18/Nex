"""
NEX Agent Runtime — Repository Structure & Technology Discovery (Step 14).

Performs progressive discovery of repository workspace characteristics:
programming languages, frameworks, package managers, application entry points,
source/test directories, and monorepo structure.
Distinguishes confirmed factual evidence from inferred data.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.agents.repo_intelligence.schemas import DiscoveredRepoStructure

KEY_MANIFEST_FILES: set[str] = {
    "pyproject.toml",
    "requirements.txt",
    "package.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
}

ENTRY_POINT_CANDIDATES: set[str] = {
    "main.py",
    "app.py",
    "manage.py",
    "wsgi.py",
    "asgi.py",
    "index.js",
    "index.ts",
    "main.jsx",
    "main.tsx",
    "server.js",
    "server.ts",
    "main.go",
    "main.rs",
}


def discover_repository_structure(
    file_inventory: list[str],
    manifests: dict[str, str],
    workspace_name: str = "",
    total_bytes: int = 0,
) -> DiscoveredRepoStructure:
    """
    Analyze file inventory and manifest contents to produce normalized structural facts.
    """
    discovered_languages: set[str] = set()
    discovered_frameworks: set[str] = set()
    discovered_package_managers: set[str] = set()
    discovered_manifests: set[str] = set()
    discovered_entry_points: set[str] = set()
    discovered_source_dirs: set[str] = set()
    discovered_test_dirs: set[str] = set()
    workspaces: set[str] = set()

    extension_map = {
        ".py": "Python",
        ".js": "JavaScript",
        ".jsx": "React/JSX",
        ".ts": "TypeScript",
        ".tsx": "React/TSX",
        ".go": "Go",
        ".rs": "Rust",
        ".java": "Java",
        ".rb": "Ruby",
        ".php": "PHP",
        ".sh": "Shell",
        ".html": "HTML",
        ".css": "CSS",
    }

    common_source_roots = {"src", "app", "apps", "lib", "packages", "pkg", "cmd", "frontend", "backend"}
    common_test_roots = {"tests", "test", "__tests__", "spec", "specs"}

    # 1. Scan file inventory
    for rel_path in file_inventory:
        p = Path(rel_path)
        name = p.name
        ext = p.suffix.lower()

        # Language
        if ext in extension_map:
            discovered_languages.add(extension_map[ext])

        # Manifests
        if name in KEY_MANIFEST_FILES or rel_path in KEY_MANIFEST_FILES:
            discovered_manifests.add(rel_path)

        # Entry points
        if name in ENTRY_POINT_CANDIDATES or (len(p.parts) <= 3 and name in ENTRY_POINT_CANDIDATES):
            discovered_entry_points.add(rel_path)

        # Source / test directories
        parts = p.parts
        if parts:
            first_dir = parts[0]
            if first_dir in common_source_roots:
                discovered_source_dirs.add(first_dir)
            if first_dir in common_test_roots:
                discovered_test_dirs.add(first_dir)
            if len(parts) >= 2 and parts[1] in common_test_roots:
                discovered_test_dirs.add(f"{parts[0]}/{parts[1]}")

        # Monorepo workspaces
        if name == "package.json" and len(parts) > 1:
            workspaces.add(str(p.parent))
        elif name == "Cargo.toml" and len(parts) > 1:
            workspaces.add(str(p.parent))

    # 2. Analyze manifests for frameworks & package managers
    for m_path, m_content in manifests.items():
        m_name = Path(m_path).name.lower()

        # Python manifests
        if m_name in ("pyproject.toml", "requirements.txt", "pipfile"):
            discovered_package_managers.add("pip")
            if "poetry" in m_content:
                discovered_package_managers.add("poetry")
            content_lower = m_content.lower()
            if "django" in content_lower:
                discovered_frameworks.add("Django")
            if "fastapi" in content_lower:
                discovered_frameworks.add("FastAPI")
            if "flask" in content_lower:
                discovered_frameworks.add("Flask")
            if "langgraph" in content_lower:
                discovered_frameworks.add("LangGraph")
            if "langchain" in content_lower:
                discovered_frameworks.add("LangChain")
            if "celery" in content_lower:
                discovered_frameworks.add("Celery")
            if "pytest" in content_lower:
                discovered_frameworks.add("pytest")

        # JS/TS manifests
        elif m_name == "package.json":
            discovered_package_managers.add("npm")
            try:
                data = json.loads(m_content)
                deps = {
                    **data.get("dependencies", {}),
                    **data.get("devDependencies", {}),
                }
                deps_keys = {k.lower() for k in deps.keys()}
                if "react" in deps_keys:
                    discovered_frameworks.add("React")
                if "next" in deps_keys:
                    discovered_frameworks.add("Next.js")
                if "vite" in deps_keys:
                    discovered_frameworks.add("Vite")
                if "express" in deps_keys:
                    discovered_frameworks.add("Express")
                if "tailwindcss" in deps_keys:
                    discovered_frameworks.add("Tailwind CSS")
                if "@reduxjs/toolkit" in deps_keys:
                    discovered_frameworks.add("Redux Toolkit")
                if "vue" in deps_keys:
                    discovered_frameworks.add("Vue")
            except Exception:
                pass

        elif m_name == "cargo.toml":
            discovered_package_managers.add("cargo")
            if "tokio" in m_content:
                discovered_frameworks.add("Tokio")
            if "actix" in m_content:
                discovered_frameworks.add("Actix")
            if "axum" in m_content:
                discovered_frameworks.add("Axum")

        elif m_name == "go.mod":
            discovered_package_managers.add("go modules")
            if "gin-gonic" in m_content:
                discovered_frameworks.add("Gin")
            if "labstack/echo" in m_content:
                discovered_frameworks.add("Echo")

    is_monorepo = len(workspaces) > 1 or ("apps" in discovered_source_dirs and "packages" in discovered_source_dirs)

    return DiscoveredRepoStructure(
        name=workspace_name,
        languages=sorted(discovered_languages),
        frameworks=sorted(discovered_frameworks),
        package_managers=sorted(discovered_package_managers),
        manifests=sorted(discovered_manifests),
        entry_points=sorted(discovered_entry_points),
        source_dirs=sorted(discovered_source_dirs),
        test_dirs=sorted(discovered_test_dirs),
        monorepo=is_monorepo,
        workspaces=sorted(workspaces),
        total_files=len(file_inventory),
        total_bytes=total_bytes,
    )
