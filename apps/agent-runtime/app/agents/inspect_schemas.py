"""
NEX Agent Runtime — Inspection Schemas (Phase 4).

Defines the structured, evidence-based output schema for 'nex inspect'
analysis reports. Schema version: 1.0.0.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class FindingEvidence(BaseModel):
    """Specific line/file evidence backing an inspection finding."""

    path: str
    line_start: int | None = None
    line_end: int | None = None
    snippet: str = ""
    explanation: str = ""


class Finding(BaseModel):
    """An individual engineering finding or observation."""

    id: str
    category: str = "architecture"  # architecture, security, maintainability, dependencies, quality
    severity: str = "info"  # critical, high, medium, low, info
    title: str
    description: str
    evidence: list[FindingEvidence] = Field(default_factory=list)
    recommendation: str = ""


class TechnologyItem(BaseModel):
    """A detected language, framework, database, or infrastructure component."""

    name: str
    category: str = "framework"  # language, framework, database, tool, infra
    version: str | None = None
    confidence: float = Field(ge=0.0, le=1.0, default=1.0)
    source: str = ""


class EngineeringAssessment(BaseModel):
    """High-level engineering evaluation and readiness rating."""

    strengths: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    maintainability_score: int = Field(ge=0, le=100, default=75)
    readiness_for_automation: int = Field(ge=0, le=100, default=70)
    next_recommended_actions: list[str] = Field(default_factory=list)


class InspectionReport(BaseModel):
    """
    Complete structured repository inspection report.

    Conforms to schema version 1.0.0.
    """

    schema_version: str = "1.0.0"
    command: str = "inspect"
    target_path: str = ""
    summary: str = ""
    technologies: list[TechnologyItem] = Field(default_factory=list)
    architecture_type: str = "monolith"  # monolith, modular_monolith, microservices, spa_with_api, library, cli
    architecture_description: str = ""
    key_components: list[dict[str, Any]] = Field(default_factory=list)
    data_flows: list[dict[str, Any]] = Field(default_factory=list)
    dependencies: list[dict[str, Any]] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    assessment: EngineeringAssessment = Field(default_factory=EngineeringAssessment)
    stats: dict[str, Any] = Field(default_factory=dict)
    retrieval_summary: dict[str, Any] = Field(default_factory=dict)
