# NEX Coding Agent Architecture (Steps 18.1 – 18.4)

## 1. Overview & Trust Boundaries

The **NEX Coding Agent** is an architectural extension inside the existing **FastAPI Agent Runtime** (`apps/agent-runtime/`) and **LangGraph** engine (`NexGraphFactory`, `NexCheckpointerManager`, `ExecutionCoordinator`).

- **Public Gateway**: Django (`apps/backend/`) remains the sole authenticated public API gateway (`AgentRun`, `AgentRunEvent`, `SecurityAuditEvent`, repository ownership). Browser and CLI clients never call FastAPI or `sandbox-controller` directly.
- **Orchestration**: `ExecutionCoordinator` + `LangGraphWorkflow` manage distributed Redis claims, `thread_id = run_id` PostgreSQL checkpoints, cooperative cancellation, and `HumanApprovalGateNode` pause/resume.
- **Code Execution Boundary**: Untrusted repository commands and tests execute strictly inside `sandbox-controller` (`DockerSandboxBoundary` -> `SandboxRuntimeManager`), never inside Django or FastAPI.

---

## 2. Logical Responsibilities

| Responsibility | Current Step 18.1 Module | Future Step 18.2+ Extension |
|---|---|---|
| **Orchestrator** | `CodingAgentWorkflow(LangGraphWorkflow)` | Continues after `approval_gate` |
| **Task Understanding** | `UnderstandTaskNode` + `TaskUnderstandingEngine` | Multi-constraint intent parsing & classification (`TaskUnderstanding`) |
| **Repository Context Retrieval & Analysis** | `RetrieveRepositoryContextNode` + `RepositoryTaskAnalyzer` + `AnalyzeTaskContextNode` | Grounded RAG classification & `evaluate_clarification()` rules |
| **Implementation Planner** | `CreateImplementationPlanNode` + `ImplementationPlanner` + `ValidatePlanNode` | LLM-structured `CodingPlan` synthesis, DAG & path-grounding validation |
| **Approval Gate** | `CodingApprovalGateNode` | Plan & clarification pause/resume gates (`waiting_approval`) |
| **Code Generation & Controlled Editing** | `ControlledCodeEditBoundary` | `CodeGeneration` + `ApplyCodeChanges` in isolated sandbox |
| **Test & Debug Loop** | `DockerSandboxBoundary` | `RunSandboxTests` -> `AnalyzeFailures` -> `SelfCorrection` |
| **Change Review** | `CodingAgentResult` | `FinalReview` & developer diff presentation |

---

## 3. Core Pydantic Contracts (`apps/agent-runtime/app/agents/coding/contracts.py`)

- **`CodingTask`**: Authenticated developer request (`task_id`, `agent_run_id`, UUID `repository_id`, `user_id`, `instruction`, safe relative `target_path`, `task_status`, `max_iterations`, `created_at`, `updated_at`).
- **`CodingPlan` / `CodingPlanStep`**: Structured implementation plan (`plan_id`, `task_id`, `summary`, `objectives`, `implementation_steps`, `affected_files`, `dependencies`, `risks`, `verification_strategy`, `approval_required`).
- **`CodeChange`**: Workspace-confined file modification (`file_path`, `operation`: `create | modify | delete`, `change_summary`, `diff_ref`, `validation_status`: `proposed | validated | rejected | applied`). Rejects path traversal, absolute paths, and sensitive files (`.env*`, `*.pem`, `*.key`, `.git/`).
- **`CodingAgentState`**: Serialized under `AgentState["metadata"]["coding_agent"]` and checked by `validate_state_safety()`.
- **`CodingAgentResult`**: Structured outcome (`task_id`, `agent_run_id`, `repository_id`, `task_status`, `implementation_summary`, `plan`, `changed_files`, `verification_results`, `unresolved_issues`, `approval_status`, `iteration_count`).

---

## 4. Explicit Task Lifecycle (`apps/agent-runtime/app/agents/coding/lifecycle.py`)

```text
submitted -> understanding -> planning -> awaiting_approval -> implementing -> testing -> reviewing -> completed
                                                |                  ^            |            |
                                                v                  └────────────┴────────────┘ (bounded by max_iterations)
                                             rejected         (+ failed / cancelled from non-terminal states)
```

Terminal states (`completed`, `failed`, `cancelled`, `rejected`) allow zero outgoing transitions. `validate_task_ownership()` fails closed on missing/mismatched `user_id` or `repository_id`.

---

## 5. Persistence & API Integration Decision

Step 18.1 and Step 18.2 introduce **no new Django database tables or public endpoints**: `AgentRun` already models ownership (`user`, `repository`), task prompt, status (`queued`, `running`, `waiting_approval`, `completed`, `failed`, `cancelled`), `result`, `error`, and SSE `AgentRunEvent` streams, while `langgraph_checkpoints` persists `CodingAgentState` across pause/resume boundaries.

---

## 6. Step 18.2 Capabilities, Observability & Remaining Scope

- **LangGraph Flow**: `START -> cancellation_check -> understand_task -> retrieve_repository_context -> analyze_task_context -> create_implementation_plan -> validate_plan -> analyze_repository_structure -> select_relevant_files -> analyze_dependencies -> assemble_repository_context -> validate_context_package -> approval_gate -> generate_code -> validate_generated_changes -> build_patches -> validate_patches -> prepare_review_result -> END`.
- **LLM & Grounding Safety**: `invoke_structured_llm` enforces Pydantic validation (`TaskUnderstandingLLMOutput`, `CodingPlanLLMOutput`) with bounded transient retries and fail-closed errors (never fabricating plans on provider outage/malformed output). `ImplementationPlanner` and `validate_coding_plan` separate confirmed repository paths (`affected_files`) from unconfirmed candidates (`uncertain_files`) and verify step `depends_on` ordering.
- **Clarification Rules (`evaluate_clarification`)**: Distinguishes `not_needed`, `assumptions_acceptable`, `clarification_required` (pauses via `coding_clarification_required`), and `rejected_unsupported`.
- **Events**: Emits `coding.understanding.*`, `coding.analysis.*`, `coding.context.degraded`, `coding.clarification.required`, `coding.planning.*`, and `coding.approval.required` without exposing secrets or raw prompt/code bodies.
- **Not Yet Implemented (Step 18.5+)**: Repository file writes, patch application, automated sandbox test-debug-retry loops, Git commits, and PR creation remain deferred to Step 18.5+.

---

## 8. Step 18.4 Code Generation & Controlled Patch Builder

- **`CodeGenerationPromptBuilder` (`prompt_builder.py`)**: Constructs budget-bounded prompts with `<untrusted_developer_instruction>` and `<untrusted_file_content>` delimiting, secret redaction (`scrub_context_text`), and explicit `context_sufficient` gating.
- **`CodeGenerationEngine` & `CodeGenerationValidator` (`generation.py`)**: Invokes `invoke_structured_llm(..., task="code_generation")` with bounded retries, enforces path/plan-step/size/NUL checks, and runs non-executing syntax validation (`ast.parse` / `json.loads`).
- **`PatchBuilder` & `PatchValidator` (`patch_builder.py`)**: Builds isolated unified diffs (`create | modify | delete`) with SHA-256 base snapshot verification (`compute_sha256`, detecting missing or stale base snapshots), duplicate/conflict checks, and 128 KB bounds. Patches remain unapplied inside `GeneratedCodeArtifact` and `CodingAgentResult` (`functional_verification_pending=True`). Step 18.5 will supply verified sandbox base snapshots and controlled patch application.

---

## 7. Step 18.3 Context Intelligence & Intelligent File Selection

- **`RepositoryStructureAnalyzer` (`structure.py`)**: Queries Django `InternalRepositoryIntelligenceView` (`/api/v1/internal/repositories/<id>/intelligence/` with `run_id` + `user_id`) and combines indexed metadata with retrieval evidence to classify backend/frontend modules, manifests, config files, entry points, routes, models, serializers, services, UI components, state management, tests, and docs without assuming a single framework.
- **`RepositoryFileSelector` (`selector.py`)**: Deduplicates, scores (`rag_similarity=0.35`, `keyword_match=0.20`, `symbol_module=0.20`, `plan_step=0.15`, `dependency_or_test=0.10`), categorizes (`primary | dependency | test | configuration | documentation | reference | uncertain`), and filters sensitive/low-signal files into `RepositoryFileSelection`.
- **`RepositoryDependencyAnalyzer` (`dependencies.py`)**: Distinguishes `confirmed` import edges (from Repository Intelligence metadata) from `inferred` structural relationships (`view_to_serializer`, `api_to_model`, `test_covers`), detects circular import cycles via DFS without executing repository code, and builds `ImpactSummary`.
- **`RepositoryContextAssembler` (`assembler.py`)**: Produces a budget-bounded `RepositoryContextPackage` (`validate_context_package()`), deduplicating code spans, scrubbing secrets, escaping `</untrusted_file_content>`, and explicitly recording `truncated`, `omitted_files`, `truncation_reason`, and `context_completeness` (`complete | partial | empty`). Context selection does **not** perform file edits.
