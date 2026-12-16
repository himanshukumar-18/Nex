# NEX Coding Agent Architecture (Steps 18.1 – 18.7)

## 1. Overview & Trust Boundaries

The **NEX Coding Agent** is an architectural extension inside the existing **FastAPI Agent Runtime** (`apps/agent-runtime/`) and **LangGraph** engine (`NexGraphFactory`, `NexCheckpointerManager`, `ExecutionCoordinator`).

- **Public Gateway**: Django (`apps/backend/`) remains the sole authenticated public API gateway (`AgentRun`, `AgentRunEvent`, `SecurityAuditEvent`, repository ownership). Browser and CLI clients never call FastAPI or `sandbox-controller` directly.
- **Orchestration**: `ExecutionCoordinator` + `LangGraphWorkflow` manage distributed Redis claims, `thread_id = run_id` PostgreSQL checkpoints, cooperative cancellation, and two separate human approval pause/resume gates (`coding_plan_approval` and `coding_patch_approval`).
- **Workspace Isolation & Write Boundary (Step 18.5 Architecture Decision)**:
  - Canonical repository checkouts under `NEX_WORKSPACE_ROOT` (`/workspaces/<repository_uuid>`) stay strictly **read-only (`:ro`)** for Step 16 MCP inspection and Step 17 clean-room sandbox staging.
  - Disposable Docker Sandbox containers (`sandbox-controller`) remain ephemeral test/command runners and are NOT used for host repository mutations.
  - Controlled repository file modifications execute exclusively inside an isolated per-repository and per-AgentRun writable working directory under **`NEX_CODING_WORKSPACE_ROOT`** (`/coding-workspaces/<repository_uuid>/<agent_run_id>`), materialized from canonical `:ro` sources (stripping `.git/`, `.env*`, keys, symlinks) inside `RepositoryWorkspaceManager`.
- **Code Execution Boundary**: Untrusted repository commands and tests execute strictly inside `sandbox-controller` (`DockerSandboxBoundary` -> `SandboxRuntimeManager`), never inside Django or FastAPI.

---

## 2. Logical Responsibilities

| Responsibility | Module | Current Capability |
|---|---|---|
| **Orchestrator** | `CodingAgentWorkflow(LangGraphWorkflow)` | Full 22-node dual-approval graph ending at controlled workspace verification |
| **Task Understanding** | `UnderstandTaskNode` + `TaskUnderstandingEngine` | Multi-constraint intent parsing & classification (`TaskUnderstanding`) |
| **Repository Context & File Selection** | `RetrieveRepositoryContextNode`, `RepositoryTaskAnalyzer`, `RepositoryStructureAnalyzer`, `RepositoryFileSelector`, `RepositoryDependencyAnalyzer`, `RepositoryContextAssembler` | Hybrid RAG analysis, DAG dependency mapping & bounded context packaging |
| **Implementation Planner** | `CreateImplementationPlanNode` + `ImplementationPlanner` + `ValidatePlanNode` | LLM-structured `CodingPlan` synthesis, DAG & path-grounding validation |
| **Plan & Patch Approval Gates** | `CodingApprovalGateNode` + `PatchApprovalGateNode` + `PatchApprovalValidator` | Distinct plan vs patch approval with cryptographic patch-hash binding, TTL, risk/deletion acknowledgement |
| **Controlled Workspace & File Operations** | `RepositoryWorkspaceManager`, `ControlledFileOperationsEngine`, `WorkspaceVerifier`, `ControlledCodeEditBoundary` | Authorized, lock-protected per-run writable workspace staging, unified diff application, atomic temp replacement, guarded rollback & non-executing hash verification |
| **MCP Controlled Tool Boundary** | `apps/agent-runtime/app/mcp/servers/coding_workspace_adapter.py` | Restricted internal MCP adapter (`coding_workspace`) delegating directly to `ControlledFileOperationsEngine` |
| **Test & Debug Loop (Step 18.6)** | `FunctionalVerificationEngine`, `FailureAnalysisEngine`, `CodeGenerationEngine.generate_repair` | Isolated sandbox test execution on `:ro` coding workspace, failure classification, fresh-approval repair loop (max 2 retries) |

---

## 3. Core Pydantic Contracts (`apps/agent-runtime/app/agents/coding/contracts.py`)

- **`CodingTask`**: Authenticated developer request (`task_id`, `agent_run_id`, UUID `repository_id`, `user_id`, `instruction`, safe relative `target_path`, `commit_sha`, `task_status`, `max_iterations`).
- **`CodingPlan` / `CodingPlanStep`**: Structured implementation plan (`plan_id`, `task_id`, `summary`, `implementation_steps`, `affected_files`, `uncertain_files`, `dependencies`, `risks`, `verification_strategy`).
- **`GeneratedCodeChange` / `GeneratedCodeArtifact` / `PatchValidationResult`**: Isolated unified diffs (`128 KB` limit), SHA-256 base snapshot hashes, and non-executing syntax validation.
- **Step 18.5 Contracts**:
  - **`PatchApprovalRecord`**: Distinguishes `ApprovalScope.PATCH` from `PLAN`, binding `approval_id`, `artifact_id`, `approved_change_hashes`, `approved_base_hashes`, `risk_sensitive_categories`, `explicit_risk_acknowledged`, `allow_deletions`, and `expires_at`.
  - **`FileOperationRequest` / `FileOperationResult`**: Typed per-file `create | modify | delete` request (`patch_ref`, `patch_hash`, `expected_base_hash`, `approval_ref`, `idempotency_key`) and accurate result (`previous_hash`, `resulting_hash`, `bytes_written`, `rolled_back`, `reused_idempotent_result`, `error_code`).
  - **`WorkspaceOperationBatch`**: Bounded batch (`<= 50` operations) with `batch_status` (`succeeded | partial_failure | failed | cancelled | rolled_back`), `rollback_attempted`, and `rollback_succeeded`.
  - **`WorkspaceOperationAudit`**: Sanitized, secret-scrubbed operation log excluding raw file contents.
  - **`WorkspaceVerificationReport`**: Non-executing post-write presence, absence, hash, confinement, and unexpected-path verification (`functional_verification_pending=True`).
- **`CodingAgentState` / `CodingAgentResult`**: Persisted under `AgentState["metadata"]["coding_agent"]` and validated by `validate_state_safety()`.

---

## 4. Explicit Task Lifecycle (`apps/agent-runtime/app/agents/coding/lifecycle.py`)

```text
submitted -> understanding -> planning -> awaiting_approval -> implementing -> reviewing -> (patch_approval_gate) -> implementing -> testing -> completed
                                                |                  ^            |                                                        |
                                                v                  └────────────┴────────────────────────────────────────────────────────┘
                                             rejected / cancelled / failed (terminal; bounded by max_iterations)
```

Terminal states (`completed`, `failed`, `cancelled`, `rejected`) allow zero outgoing transitions. Step 18.5 finishes workspace verification cleanly at `CodingTaskStatus.TESTING` (`patches_applied=True`, `functional_verification_pending=True`) without claiming functional test success prior to Step 18.6.

---

## 5. Approval Model, Patch Application, Atomicity & Audit (Step 18.5)

- **Separate Plan vs Patch Approval**: `CodingApprovalGateNode` consumes `approval_decision` and records `plan_approval_ref`. `PatchApprovalGateNode` emits a unique `coding_patch_approval` request (`resume_as_node="prepare_review_result"`) and refuses plan-scoped, already-consumed, cross-user, cross-repository, expired, revoked, or hash-mismatched approvals.
- **Risk-Sensitive & Deletion Gating**: `classify_risk_sensitive_changes()` flags file deletions, migrations, dependency manifests, lockfiles, CI/CD workflows, auth/RBAC code, and infrastructure configs. Risk-sensitive batches require `explicit_risk_acknowledged=True`, and deletions require `allow_deletions=True` (forwarded safely via Django `AgentRunApproveView` / `AgentRunApprovalSerializer`).
- **Pure-Python Patch Application & Hash Checks**: `ControlledFileOperationsEngine` re-validates safe relative paths, checks every prefix and leaf with `O_NOFOLLOW`, verifies `previous_hash == expected_base_hash` against disk content, applies unified diff hunks (`apply_unified_diff`) without shell commands, stages writes via workspace-local temp files + `fsync` + hash check + `os.replace`, and blocks `.git/`, `.env*`, `*.pem`, `*.key`, keystores, `credentials.json`, and service-account files.
- **Batch Semantics & Guarded Recovery**:
  - Pre-validation rejects duplicate paths, parent/child hierarchy collisions, missing approvals, and oversized batches before touching any file.
  - Mid-batch failures support guarded rollback (`rollback_on_failure=True`), which restores/unlinks earlier operations **only** when the on-disk SHA-256 still equals `entry.resulting_hash` (refusing to overwrite subsequent developer edits).
  - Deterministic `idempotency_key` skips already-applied operations on checkpoint resume if disk hashes already match.
- **Authorization & Audit Persistence**:
  - Django exposes `POST /api/v1/internal/repositories/workspace/authorize/` (`InternalCodingWorkspaceAuthorizeView`) and `POST /api/v1/internal/repositories/workspace/operations/audit/` (`InternalCodingOperationAuditView`) exclusively behind `HasInternalServiceKey`, persisting deduplicated `SecurityAuditEvent` rows.
- **MCP Integration**: Built-in `coding_workspace` adapter (`coding_workspace_adapter.py`) exposes only `apply_validated_file_change` and `verify_workspace_file_hash` scoped by `MCPBuiltinExecutionScope` and routed through `MCPPolicyEngine` + `ControlledFileOperationsEngine`. Existing `filesystem` adapter remains read-only.

---

## 6. LangGraph Topology (Steps 18.1 – 18.6)

`START -> cancellation_check -> understand_task -> retrieve_repository_context -> analyze_task_context -> create_implementation_plan -> validate_plan -> analyze_repository_structure -> select_relevant_files -> analyze_dependencies -> assemble_repository_context -> validate_context_package -> approval_gate -> generate_code -> validate_generated_changes -> build_patches -> validate_patches -> prepare_review_result -> patch_approval_gate -> validate_workspace -> apply_file_operations -> verify_applied_changes -> record_operation_results -> prepare_verification -> execute_verification -> analyze_verification_failures -> (generate_repair_proposal -> validate_repair_patch -> repair_approval_gate -> apply_repair_patch -> verify_repair_application -> execute_verification)* -> finalize_verification -> END`

---

## 7. Functional Verification & Autonomous Repair Loop (Step 18.6)

- **Workspace-to-Sandbox Bridge**: `sandbox-controller` mounts `coding_workspaces` / `coding_workspaces_prod` strictly **read-only (`:ro`)** at `SANDBOX_CODING_WORKSPACE_ROOT=/coding-workspaces`. Requests using `WorkspaceSource.CODING_WORKSPACE` require `workspace_mode="read_only"`, `coding_run_id == run_id`, backend `InternalSandboxAuthorizeView` verification (`AgentRun.command == "coding"`, matching user & repository), and `.meta/<repo_uuid>/<run_id>.json` validation before copying a clean-room snapshot (excluding `.git`, `.env*`, keys, `.nex*`, `.meta`, `.locks`, symlinks) into `/sandbox-staging/<execution_id>`.
- **Verification & Failure Analysis**: `FunctionalVerificationEngine` detects approved sandbox test profiles (`pytest`, `python_unittest`, `vitest`, `node_test`, `ruff_check`), verifies pre/post workspace hashes remain unchanged, preserves `None` test counts when reports are missing/malformed, and marks missing/empty suites `verification_unavailable` rather than `passed`. `FailureAnalysisEngine` fails closed on non-repairable infra, environment, dependency, and timeout failures.
- **Bounded Fresh-Approval Repair Loop**: Defaults to `max_repair_attempts=2` and `max_sandbox_executions=6`, stops on repeated identical failure signatures or duplicate repair patch hashes, and requires a fresh `PatchApprovalRecord` (`ApprovalScope.PATCH` via `coding_repair_approval`) before applying each repair patch.

---

## 8. Developer Review & Controlled Git Delivery (Step 18.7)

- **Developer Review Engine (`review.py`)**: Builds an immutable, revision-numbered `DeveloperReviewPackage` directly from verified `/coding-workspaces/<repo_uuid>/<run_id>` vs read-only `/workspaces/<repo_uuid>`, computing bounded secret-scrubbed unified diffs, binary detection, `review_digest` (SHA-256), and attaching verification/repair history.
- **Feedback & Revisions**: `request_changes` preserves prior `ReviewRevisionRecord` entries, wraps developer feedback in `<untrusted_developer_review_feedback>`, and re-enters `generate_code` -> fresh `PATCH` approval -> Step 18.6 verification -> new review revision.
- **Delivery Approval & Token Isolation (`git_delivery.py`)**: Enforces `ApprovalScope.DELIVERY` (`DeliveryApprovalValidator`) bound to user, repo, run, `review_revision`, `review_digest`, `expected_base_sha`, TTL, and allowed actions. Git operations execute inside Django (`GitHubDeliveryService` + `PullRequestService`) via GitHub Git Data REST API with short-lived installation tokens that never leave Django; protected branches and `force=true` pushes are strictly forbidden, and `commit`, `push`, and `create_pull_request` are tracked as distinct idempotent stages.
- **Known Limitations**: Multi-host remote Docker workspace staging (`HIGH-03`) remains deferred; automatic PR merging is out of scope for Step 18.7.
