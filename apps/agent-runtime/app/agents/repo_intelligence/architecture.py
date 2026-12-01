"""
NEX Agent Runtime — Architecture Intelligence & Layer Classifier (Step 14).

Identifies application layers, bounded contexts, API boundaries, data access,
and execution flows with concrete repository evidence.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.agents.repo_intelligence.schemas import ArchitectureLayerFinding


def classify_architecture_layers(
    file_inventory: list[str],
) -> list[ArchitectureLayerFinding]:
    """
    Classify repository files into functional architectural layers with evidence.
    """
    layers: dict[str, dict[str, Any]] = {
        "api": {
            "title": "API & Interface Boundary",
            "description": "Public and internal HTTP/REST endpoints, routers, serializers, and controllers.",
            "components": set(),
            "evidence": [],
        },
        "domain": {
            "title": "Domain & Application Logic",
            "description": "Core business logic, workflows, agent executors, and service orchestrators.",
            "components": set(),
            "evidence": [],
        },
        "data": {
            "title": "Data Persistence & Schemas",
            "description": "Database models, ORM entities, migrations, and Pydantic validation schemas.",
            "components": set(),
            "evidence": [],
        },
        "jobs": {
            "title": "Background Execution & Claims",
            "description": "Distributed task coordination, claim renewals, queues, and async workers.",
            "components": set(),
            "evidence": [],
        },
        "config": {
            "title": "Configuration & Infrastructure",
            "description": "Environment settings, Dockerfiles, reverse proxies, and build configurations.",
            "components": set(),
            "evidence": [],
        },
        "tests": {
            "title": "Verification & Test Harness",
            "description": "Automated unit, integration, and security regression test suites.",
            "components": set(),
            "evidence": [],
        },
    }

    for path in file_inventory:
        p_lower = path.lower()
        parts = Path(path).parts

        # Tests
        if any(part in {"tests", "test", "__tests__"} for part in parts) or "test_" in p_lower or ".test." in p_lower:
            layers["tests"]["evidence"].append(path)
            layers["tests"]["components"].add(Path(path).stem)
            continue

        # API Layer
        if (
            "urls.py" in p_lower
            or "views.py" in p_lower
            or "router" in p_lower
            or "endpoint" in p_lower
            or "controller" in p_lower
            or "serializers" in p_lower
            or "/api/" in p_lower
        ):
            layers["api"]["evidence"].append(path)
            layers["api"]["components"].add(Path(path).stem)

        # Data Layer
        if (
            "models.py" in p_lower
            or "schemas.py" in p_lower
            or "entities" in p_lower
            or "migrations/" in p_lower
            or ".sql" in p_lower
        ):
            layers["data"]["evidence"].append(path)
            layers["data"]["components"].add(Path(path).stem)

        # Jobs & Execution
        if (
            "coordinator" in p_lower
            or "claims" in p_lower
            or "tasks.py" in p_lower
            or "worker" in p_lower
            or "celery" in p_lower
            or "lifecycle" in p_lower
        ):
            layers["jobs"]["evidence"].append(path)
            layers["jobs"]["components"].add(Path(path).stem)

        # Config & Infra
        if (
            "config" in p_lower
            or "settings" in p_lower
            or "dockerfile" in p_lower
            or "docker-compose" in p_lower
            or "nginx" in p_lower
            or p_lower.endswith((".env", ".toml", ".yaml", ".yml"))
        ):
            layers["config"]["evidence"].append(path)
            layers["config"]["components"].add(Path(path).stem)

        # Domain Logic
        if (
            "services" in p_lower
            or "agents" in p_lower
            or "workflows" in p_lower
            or "core" in p_lower
            or "utils" in p_lower
        ):
            layers["domain"]["evidence"].append(path)
            layers["domain"]["components"].add(Path(path).stem)

    findings: list[ArchitectureLayerFinding] = []
    for layer_id, data in layers.items():
        if data["evidence"]:
            findings.append(
                ArchitectureLayerFinding(
                    layer_name=layer_id,
                    title=data["title"],
                    description=data["description"],
                    components=sorted(data["components"])[:20],
                    evidence_files=sorted(data["evidence"])[:30],
                )
            )

    return findings
