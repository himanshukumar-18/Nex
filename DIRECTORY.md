# NEX — Repository Directory

> **Status: Step 17 Isolated Docker Code Sandbox Integrated** — NEX implements an isolated, disposable Docker Code Sandbox (`apps/sandbox-controller/`, hardened runtime images, Django `apps.sandbox`, FastAPI `TestWorkflow`, CLI `nex test --dispatch`, React Sandbox tab) alongside Step 16's MCP Host & Client platform and NEX's Repository Intelligence & pgvector Hybrid RAG foundation. Follows the platform philosophy: **Understand → Plan → Build → Verify → Ship**.
> - **Isolated Docker Code Sandbox (Step 17 — see [docs/DOCKER_SANDBOX.md](docs/DOCKER_SANDBOX.md))**:
>   - **Controller Boundary (`apps/sandbox-controller/`)**: Independent internal FastAPI service exclusively managing Docker containers (`X-Internal-Service-Key` auth, strict `extra="forbid"` schemas, no host ports, no Nginx route; zero `/var/run/docker.sock` in Django or FastAPI).
>   - **Hardened Disposable Runtime (`sandbox-python`, `sandbox-node`) & Reliability (Step 17.3)**: Non-root `10001:10001`, `cap_drop=ALL`, `no-new-privileges`, custom `seccomp.json` (denying `clone3`/`unshare`/`setns` and bitmask-filtering `clone` against all `CLONE_NEW*` flags), `read_only` rootfs, `noexec` tmpfs, `network_mode=none`, `PidsLimit`, memory/CPU/ulimits, immutable `@sha256:` image pinning & complete mTLS validation in production, O(1) bounded multiplexed log streaming (`IncrementalDockerLogDemuxer`), atomic per-user/global concurrency quotas (`SandboxQuotaCoordinator` Redis Lua + controller locks), durable restart recovery (`ExecutionStateStore` + lease-checked `reconcile_orphans`), monotonic state transitions, clean-room `volume-subpath` staging stripping `.git`/`.env*`/`*.pem`/`*.key`/symlinks, empty-by-default `SANDBOX_ENV_ALLOWLIST`, fail-closed host capability probing.
>   - **Full-Stack Integration & Structured Test Intelligence (Step 17.4)**: `sandbox-controller` isolated `/nex-report` JUnit XML parsing (`pytest`, `vitest`, `node_test` + `python_unittest` fallback, `O_NOFOLLOW`/DTD-blocked/byte-capped/secret-scrubbed) producing `StructuredTestReport` (`parsed | missing | malformed | oversized | unavailable` without fabricated counts), Django `SandboxExecution.test_report` (`0002_sandboxexecution_test_report`) + `SecurityAuditEvent` records (`/api/v1/sandbox/*`, `/api/v1/agent-runs/<id>/sandbox/`, `/api/v1/internal/sandbox/*`), FastAPI `SandboxRuntimeManager` + LangGraph `TestWorkflow`, CLI `nex test --repo <UUID> --dispatch`, React `RunDetailPage` Code Sandbox tab (counts, duration, expandable tracebacks) & `sandbox.*` SSE streaming.
> - **MCP Tool System (Step 16 — see [docs/MCP_TOOL_SYSTEM.md](docs/MCP_TOOL_SYSTEM.md))**:
>   - **Official Protocol & Transports**: Uses `mcp==1.30.0` + `jsonschema==4.23.0` (`NexMCPClient`, `MCPConnectionManager`) supporting Streamable HTTP, admin-restricted STDIO (`mcp_allow_stdio=false` default), and in-memory `internal_adapter` streams with dedicated single-task `AsyncExitStack` lifecycle cleanup.
>   - **Dynamic Tool Registry & Prompt-Injection Defense**: `MCPToolRegistry` namespaces tools (`mcp.<slug>.<tool>`), validates JSON Schemas, wraps external descriptions/outputs inside `<untrusted_mcp_content>` tags with secret redaction, and invalidates pending/approved approvals upon `schema_fingerprint` mutations.
>   - **Centralized Security, Credentials & Approvals**: Django `apps.mcp` + FastAPI `MCPPolicyEngine` enforce non-plaintext credential references (`secret_file`, short-lived auto-refreshing `github_app`, Fernet `encrypted_token`, plus admin-only allowlisted `MCP_ALLOWED_ENV_VARS=[]` with platform-secret blocklists), SSRF/IP blocking, per-`(user, repository, run)` isolation, UUID-scoped read-only workspaces (`/workspaces:ro`), call budgets, infinite-loop guards, and single-use hash-bound `MCPApprovalRequest` workflows with atomic `SELECT FOR UPDATE` transitions.
>   - **LangGraph Bridge & Initial Integrations**: `apps/agent-runtime/app/tools/mcp_bridge.py` + `FakeChatModel.bind_tools` + checkpoint approval resume (`WorkflowContext.resume`); built-in NEX adapters (`github`, bounded `filesystem`, read-only `database`, proxy-only `docker`, domain-allowlisted `browser`).
>   - **Public REST API, CLI & UI**: Django `/api/v1/mcp/*`, CLI `nex mcp`, and React `McpPage.jsx`, `ApprovalsPage.jsx`, & `RunDetailPage.jsx`.
> - **Repository Intelligence & Hybrid RAG Retrieval (Step 14 & Step 15)**:
>   - **pgvector & PostgreSQL FTS Schema**: Persistent `RepositoryIndex`, `IndexedFile`, `CodeSymbol`, `CodeDependency`, and `CodeChunk` (`VectorField(dimensions=1536)` with `HnswIndex vector_cosine_ops`, `embedding_model`, `embedding_dimensions`, and `GinIndex` on `SearchVector("content", config="english")`).
>   - **Hybrid Retrieval & Reciprocal Rank Fusion**: `semantic_search_repository_chunks` (`pgvector.django.CosineDistance`) + `lexical_search_repository_intelligence` (PostgreSQL `SearchVector`/`SearchQuery`/`SearchRank` + exact identifier/symbol/path boost) fused by `hybrid_search_repository_intelligence` (`RRF k=60`) with span deduplication, optional dependency enrichment, bounded context budgets, and explicit degradation reporting (`degraded`, `method_status`) — never silent fallback when `mode="semantic"` fails.
>   - **Hardened OpenAI Embeddings & Reuse**: Centralized `LLMProvider` (`embed_chunks`, `embed_documents`, `embed_query`) validates non-empty queries/dimensions/finiteness, skips blank chunks cleanly, retries only transient errors (`RateLimitError`, `Timeout`, `Unavailable`) with bounded exponential backoff, fails fast on auth/config errors, reuses unchanged DB chunk embeddings by `content_hash`, backfills missing embeddings, and protects partial inventories with `inventory_complete`.
>   - **Internal Service & Run Isolation**: Nginx blocks `/api/v1/internal/` publicly with HTTP 403; FastAPI `/api/v1/internal/repositories/embed-query/` and Django `/api/v1/internal/repositories/<id>/search/` require `X-Internal-Service-Key`; internal search/overview endpoints validate optional `run_id` ownership against `AgentRun.repository`.
>   - **LangGraph RAG Integration**: Reusable `app/agents/repo_intelligence/retriever.py` + `InspectWorkflow` (`CollectContextNode`, `AnalyzeArchitectureNode`, `VerifyEvidenceNode`, `GenerateReportNode`) retrieve bounded evidence wrapped inside `<untrusted_file_content>` tags with closing-tag escaping, verify real file paths, emit `RAG-001`, and attach `retrieval_summary`.
>   - **CLI & React UI**: `nex repo index`, `status`, `search --mode hybrid|semantic|lexical --symbol-type ... --dependencies`, `symbols`, `deps --internal-only`, `impact`; React `ProjectsPage.jsx` Intelligence tab normalizes backend overview responses, adds mode selection, renders line ranges/source badges, and surfaces degraded/error alerts accessibly.
> - **Unified Identity & Authorization Separation**: Firebase Authentication provides identity provider capabilities (Google, GitHub, Email/Password login). GitHub repository authorization is handled via a dedicated GitHub App flow, completely decoupled from Firebase user identity.
> - **Production-Grade LangGraph Foundation (Step 13)**:
>   - **Centralized OpenAI & LLM Provider**: Connection pooling/client caching, `SecretStr` credential protection, task-specific model resolution (`repository_understanding`, `planning`, `code_generation`, `debugging`, `verification`), configurable temperature/tokens/timeout/retries, structured output via Pydantic schemas, streaming support, error normalization into domain exceptions (`LLMAuthenticationError`, `LLMRateLimitError`, `LLMTimeoutError`, etc.), and accurate per-token cost estimation catalog (`estimate_cost_usd`) tracking prompt/completion tokens. Explicit fallback model policy with NO silent fallbacks. Deterministic mock provider and opt-in real OpenAI integration tests.
>   - **Engine Hardening & State Safety**: Strict state safety scanner (`validate_state_safety`) detecting credential prefixes (`sk-`, `ghp_`, `gho_`, RSA private keys) and sensitive dictionary keys (`api_key`, `secret`, `password`, `token`), state size limit enforcement (512 KB), configurable recursion limits (default 50), and verified thread-isolated PostgreSQL checkpoint persistence (`NexCheckpointerManager` with `get_checkpoint_tuple` retrieval).
>   - **Human-in-the-Loop Interruption & Resumption**: `HumanApprovalGateNode` interrupting graph execution on sensitive actions (e.g., publishing PRs), Django approval resolution endpoint (`POST /api/v1/agent-runs/<id>/approve/`) enforcing strict IDOR defense and atomic state transitions, and FastAPI execution resumption endpoint (`POST /api/v1/internal/agent-runs/{id}/resume/`) updating LangGraph checkpoint state via `workflow.graph.aupdate_state` and resuming the execution worker lifecycle.
> - **Agent Run Management System (Phase 1 & 2)**: Authoritative lifecycle engine in Django (`apps.agent_runs`) connected to the FastAPI Agent Execution Coordinator (`apps.agent-runtime`). Persistent `AgentRun`, `AgentRunEvent`, and `AgentRunContext` models, strict lifecycle state transitions (`queued`, `running`, `waiting_approval`, `completed`, `failed`, `cancelled`), concurrency safety with `select_for_update()`, single-point mutation service `AgentRunLifecycleService`, strict IDOR isolation, path traversal defense, and security audit event logging (`AGENT_RUN_CREATED`, `AGENT_RUN_CANCELLED`).
> - **FastAPI Execution Coordinator & Distributed Claims (Phase 2)**: Authenticated internal dispatch (`POST /api/v1/internal/agent-runs/{id}/execute/`), cooperative cancellation (`POST /api/v1/internal/agent-runs/{id}/cancel/`), and active status inspection (`GET /api/v1/internal/agent-runs/{id}/status/`). Distributed execution claims in Redis DB 1 via atomic Lua scripts (`acquire_claim.lua`, `renew_claim.lua`, `release_claim.lua`), owner token fencing, active background lease renewals (15s), bounded timeouts (30s default), cooperative cancellation events, and fail-closed availability policy.
> - **LangGraph Workflow Engine (Phase 3)**: Core AI orchestration engine inside FastAPI (`apps.agent-runtime/app/agents/`). Shared typed `AgentState` (`TypedDict` with `add_messages` reducer), `NexGraphFactory` for building and compiling `StateGraph` pipelines, `BaseNode` abstraction with cooperative cancellation checks (`check_cancelled`), async PostgreSQL checkpoint persistence (`NexCheckpointerManager` using `AsyncPostgresSaver` with table prefix `langgraph_`), provider-independent `LLMProvider` boundary with `SecretStr` credentials, and `LangGraphWorkflow` adapter executing graphs while maintaining cooperative cancellation and reporting results to the coordinator.
> - **`nex inspect` Codebase Intelligence Workflow (Phase 4)**: 12-node inspection graph (`InspectWorkflow`) executing repository discovery, context retrieval, deterministic technology detection, analysis planning, structural analysis, architecture classification, dependency analysis, data flow mapping, evidence verification, engineering quality assessment, report generation, and schema v1.0.0 validation. Untrusted file samples are sanitized within `<untrusted_file_content>` boundary tags to prevent prompt injection.
> - **Events, Streaming & Observability (Phase 5)**: Monotonic sequence event persistence in PostgreSQL (`next_sequence` via `select_for_update()`), Redis Pub/Sub notification mechanism with transaction commit (`on_commit`) and graceful polling fallback, single-use 60s stream tickets (`POST /api/v1/agent-runs/{id}/events/ticket/`), authenticated SSE endpoint (`GET /api/v1/agent-runs/{id}/events/stream/`) with `Last-Event-ID` resumption, unbuffered Nginx proxy configuration, `RuntimeEventPublisher` and `NexLLMObservabilityCallbackHandler` capturing LLM usage, prompt/completion tokens, and workflow node/stage events, CLI live monitoring with `nex runs events` and live stepper during `nex inspect`, and React Runs Dashboard live monitoring with 12-stage visual stepper, telemetry bar, and structured log viewer.
> - **CLI & Frontend Agent Execution Integration (Phase 6)**: Production-ready execution integration across CLI and Web. Developer can run repository inspections via `nex inspect`, monitor live execution steps via SSE, and manage runs via `nex runs list [--status/--command]`, `nex runs show <id>` (rich detail with telemetry, events, and report summary), and `nex runs cancel <id>`. Web dashboard provides dedicated `/runs/:runId` detail page with `RunObservabilityPanel` and `InspectionReportViewer` (cyber-brutalist tables for technologies, components, findings, and score bars for maintainability/readiness).
> - **React Runs Dashboard (Phase 7)**: Complete, production-ready Agent Runs Dashboard in React. Aggregate summary metrics (`total`, `running`, `completed`, `failed`, `cancelled`, `queued`), interactive filter counters, URL search parameters synchronization (`useSearchParams`), multi-column run table with target scope and repository context, dedicated 4-tab `/runs/:runId` detail page (Execution, Report, Telemetry, Diagnostics), verified GitHub commit blob links (`/blob/<sha>/<path>#L<start>-L<end>`) with fallback to local relative paths and copy action, text-only XSS defense, JSON report export/download, and cooperative cancellation controls.
> - **Production Hardening & Verification (Phase 8)**: Complete production-readiness hardening, security audit, scale and context limit bounding, and end-to-end integration verification. Key hardening enhancements:
>   - **Security Audit & IDOR Elimination**: Added object-level ownership checks and permission tests on telemetry, stream tickets, run details, and events. Added filesystem symlink escape defense in `cli/nex/core/repository.py` resolving all file paths against repository root (`path.resolve().relative_to(root)`). Hardened LLM system prompts against prompt injection with explicit `<untrusted_file_content>` demarcation.
>   - **Scale & Large Repository Bounds**: Tested on repositories up to 350 files, deeply nested directory hierarchies (15+ levels), 500 KB file truncations (capped at 64 KB per sample), and total context byte budget enforcement (50 KB boundary).
>   - **Static Quality & Type Safety**: Clean MyPy verification on CLI (54 files, 0 errors) and Agent Runtime (35 files, 0 errors). Clean Ruff checks across Python codebase. Zero-warning React production build.
>   - **Docker Infrastructure Parity**: Added LangGraph checkpoint and LLM provider configuration to `docker-compose.prod.yml`.
> - **Django Run Dispatch & Internal Lifecycle Callback (Phase 2 & 4)**: User-facing run dispatch endpoint (`POST /api/v1/agent-runs/{id}/dispatch/`), context upload endpoint (`POST /api/v1/agent-runs/{id}/context/`), internal context retrieval endpoint (`GET /api/v1/internal/agent-runs/{id}/context/`), and internal lifecycle callback endpoint (`POST /api/v1/internal/agent-runs/{id}/lifecycle/`).
> - **Local Git Foundation (Step 11 Phase 1)**: Safe subprocess argument execution (`subprocess.run(["git", ...])`, `shell=False`), robust working tree status, branch tracking, commit history, sensitive file/token redaction in diffs, detached HEAD / shallow clone / merge / rebase state detection (`nex git *`).
> - **GitHub App Authorization & Token Security (Step 11 Phase 2)**: Cryptographic state token generation with atomic single-use burn (anti-replay/CSRF), RS256 GitHub App JWT generation, short-lived installation access tokens cached in Redis, object-level cross-user isolation, and constant-time HMAC-SHA256 webhook signature verification.
> - **GitHub Repository Integration (Step 11 Phase 3)**: Safe paginated repository discovery, idempotent database upserts into PostgreSQL `Repository` model, non-destructive tombstoning (`is_active=False, sync_status="removed"`), webhook lifecycle ingestion (`installation_repositories`, `repository`), versioned REST API (`/api/v1/repositories/`), full-featured React dashboard with metrics/filters/detail drawer, and CLI command suite (`nex repos list`, `nex repos sync`, `nex repos show`).
> - **Safe Git Operations & Pull Requests (Step 11 Phase 4 & 5)**: Explicit file staging, commit author attribution, push authentication via ephemeral short-lived GitHub App tokens, preview fingerprint validation, pre-PR automated checks, and full PR publish workflow (`nex pr`).
> - **End-to-End React Frontend Integration**: All primary application pages (`DashboardPage`, `ProjectsPage`, `ApprovalsPage`, `HistoryPage`, `SettingsPage`, `RunsPage`, `RunDetailPage`) wired to live Django API endpoints, featuring Cyber Brutalist design, status metrics strip, dispatch button for queued runs, modal auto-dispatch toggle, cancellation confirmation dialog, dedicated detail view, normalized Repository Intelligence & hybrid RAG search panel, and zero TypeScript files.
> - **Automated Test Coverage**: **995 verified passing checks** (380 Django backend + 228 FastAPI agent-runtime [2 opt-in external OpenAI tests skipped] + 24 Sandbox Controller unit tests + 3 Live Docker Sandbox containment probes + 192 Python CLI + 168 React frontend across 31 test files). All 7 Docker services operational and healthy.

---

## 1. Project Overview

NEX is a proprietary, full-stack AI software engineering platform designed to help developers understand, modify, test, review, and ship code through intelligent automation. The platform is built around an agentic core: an AI runtime that can reason over codebases, execute multi-step engineering workflows, and surface results through a web interface and a command-line tool.

---

## 2. Repository Directory Tree

```
nex - ai software engineer/
├── .dockerignore                        # Docker build exclusion rules
├── .env.example                         # Environment variable template (no secrets)
├── .gitignore                           # Git exclusion rules
├── LICENSE                              # Proprietary licence (Himanshu Kumar, 2026)
├── Makefile                             # Developer quality-check commands
├── README.md                            # Project overview and quick-start reference
├── DIRECTORY.md                         # This file — detailed repository documentation
├── pyproject.toml                       # Root Python project config (Ruff, mypy, pytest)
├── docker-compose.yml                   # Development Docker Compose (all services healthy)
├── docker-compose.prod.yml              # Production Docker Compose (hardened)
│
├── apps/
│   ├── backend/                         # Django REST API service
│   │   ├── manage.py                    # Django management entry-point
│   │   ├── config/
│   │   │   ├── __init__.py              # Config package marker
│   │   │   ├── health.py                # Liveness (/health/) & Readiness (/health/ready/) probes
│   │   │   ├── urls.py                  # URL routing
│   │   │   ├── wsgi.py                  # WSGI entry-point for Gunicorn
│   │   │   └── settings/
│   │   │       ├── __init__.py          # Settings package marker
│   │   │       ├── base.py              # Shared settings, DB pooling, secret log redaction & MCP JSON/CSV list parser
│   │   │       ├── development.py       # Development overrides (DEBUG=True)
│   │   │       └── production.py        # Production overrides + strict startup & Fernet key validation
│   │   ├── requirements/
│   │   │   ├── base.txt                 # Pinned shared Python dependencies
│   │   │   ├── development.txt          # Dev-only dependencies (pytest-django, httpx)
│   │   │   └── production.txt           # Production dependencies (extends base)
│   │   └── apps/
│   │       ├── __init__.py              # Applications package marker
│   │       ├── core/                    # Core foundation application
│   │       │   ├── __init__.py          # Core package marker
│   │       │   ├── apps.py              # AppConfig (apps.core)
│   │       │   ├── models.py            # Abstract BaseModel & TimeStampedModel (UUIDv4 PK, timestamps)
│   │       │   ├── tests.py             # Database connectivity, vector math, and health tests
│   │       │   └── migrations/
│   │       │       ├── __init__.py      # Migrations package marker
│   │       │       └── 0001_enable_pgvector.py  # Idempotent CreateExtension("vector") migration
│   │       ├── api/                     # Shared REST API foundation & infrastructure
│   │       │   ├── __init__.py          # API package marker
│   │       │   ├── apps.py              # AppConfig (apps.api)
│   │       │   ├── exceptions.py        # Centralized DRF exception handler (normalized envelopes)
│   │       │   ├── middleware.py        # CorrelationIdMiddleware & structured logging filter
│   │       │   ├── pagination.py        # NexPageNumberPagination & NexCursorPagination
│   │       │   ├── permissions.py       # IsAuthenticatedUser & IsReadOnly base permissions
│   │       │   ├── runtime_client.py    # Dedicated thread-safe AgentRuntimeClient (timeouts, retries, SSRF defense)
│   │       │   ├── runtime_contracts.py # Typed inter-service communication dataclass contracts
│   │       │   ├── throttling.py        # Distributed Redis sliding-window limiter (Lua scripts)
│   │       │   ├── urls.py              # /api/v1/ versioned URL routing
│   │       │   └── tests/               # API architecture test suite (96 tests)
│   │       │       ├── __init__.py
│   │       │       ├── test_exceptions.py
│   │       │       ├── test_middleware.py
│   │       │       ├── test_pagination.py
│   │       │       ├── test_runtime_client.py # Inter-service communication & reliability test suite (11 tests)
│   │       │       └── test_throttling.py
│   │       ├── accounts/                # User identity, roles, and CLI PKCE authentication
│   │       │   ├── __init__.py
│   │       │   ├── apps.py              # AppConfig (apps.accounts)
│   │       │   ├── authentication.py    # FirebaseAuthentication and CliTokenAuthentication
│   │       │   ├── models.py            # User (AbstractBaseUser), CliAuthorizationCode, CliSession
│   │       │   ├── permissions.py       # IsDeveloperOrAdmin, IsAdminRole, IsEmailVerified
│   │       │   ├── serializers.py       # Serializers for UserProfile, CliAuthorize, CliTokenExchange
│   │       │   ├── urls.py              # /api/v1/auth/ routing (me, sync, logout, cli/*)
│   │       │   ├── views.py             # MeView, SyncProfileView, CliAuthorizeView, CliTokenExchangeView, etc.
│   │       │   ├── services/
│   │       │   │   ├── __init__.py
│   │       │   │   └── firebase.py      # FirebaseAdminService (verify_id_token, revoke_refresh_tokens)
│   │       │   ├── migrations/
│   │       │   │   └── 0001_initial.py  # User, CliAuthorizationCode, CliSession database migrations
│   │       │   └── tests/               # Accounts and CLI flow test suite (28 tests)
│   │       ├── agent_runs/              # Agent Run Management foundation (Phase 1, 2, 4 & 5)
│   │       │   ├── __init__.py          # Package marker
│   │       │   ├── apps.py              # AppConfig (apps.agent_runs)
│   │       │   ├── events.py            # Event catalog constants, schema version 1.0, 64KB payload bounds, token masking
│   │       │   ├── models.py            # AgentRun (with next_sequence), AgentRunEvent (monotonic sequence), AgentRunContext
│   │       │   ├── serializers.py       # Serializers for runs, events, telemetry, cancel, context, stream tickets
│   │       │   ├── urls.py              # /api/v1/agent-runs/ routing (runs, detail, cancel, dispatch, context, events, telemetry, stream, ticket)
│   │       │   ├── views.py             # AgentRunListCreateView, DetailView, CancelView, DispatchView, EventsListView, TelemetryView, StreamTicketView, EventsStreamView
│   │       │   ├── internal_urls.py     # /api/v1/internal/agent-runs/ routing (<id>/lifecycle/, <id>/context/, <id>/events/)
│   │       │   ├── internal_views.py    # AgentRunInternalLifecycleView, ContextView, EventsView (HasInternalServiceKey protected)
│   │       │   ├── services/
│   │       │   │   ├── __init__.py      # AgentRunLifecycleService (create_run, cancel_run, dispatch_run, transition_to, context purging)
│   │       │   │   └── events.py        # EventPublishingService (monotonic sequence, batch record, Redis Pub/Sub, stream tickets, telemetry)
│   │       │   ├── migrations/
│   │       │   │   ├── __init__.py      # Migrations marker
│   │       │   │   ├── 0001_initial.py  # AgentRun & AgentRunEvent initial migration with 7 performance indexes
│   │       │   │   ├── 0002_alter_agentrun_error_and_more.py # AgentRunContext model migration
│   │       │   │   ├── 0003_agent_runs_events_observability.py # Next sequence, schema version, source, workflow, stage, node, severity, unique constraint
│   │       │   │   └── 0004_alter_agentrun_command.py   # Step 18.5 'coding' command choice migration
│   │       │   └── tests/               # Comprehensive agent run test suite (124 tests)
│   │       │       ├── __init__.py
│   │       │       ├── test_agent_runs.py               # Core CRUD, state machine, transitions, IDOR, filters (81 tests)
│   │       │       ├── test_context_api.py              # Context upload, permissions, size bounds, traversal checks (10 tests)
│   │       │       ├── test_dispatch_api.py             # Run dispatch, auto-dispatch, status checks (6 tests)
│   │       │       ├── test_internal_lifecycle_api.py   # Internal service key auth, callbacks, error persistence (7 tests)
│   │       │       ├── test_cancellation_propagation.py # Runtime cancellation signaling & resilience (2 tests)
│   │       │       ├── test_event_publishing.py         # Monotonic sequence allocation, Redis Pub/Sub, tickets, batching (7 tests)
│   │       │       └── test_sse_streaming.py            # Public SSE streaming, tickets, replay, heartbeats, auth (11 tests)
│   │       ├── audit_logs/              # Security and activity audit trail
│   │       │   ├── __init__.py
│   │       │   ├── apps.py              # AppConfig (apps.audit_logs)
│   │       │   ├── models.py            # SecurityAuditEvent immutable event model & factory
│   │       │   └── migrations/
│   │       │       ├── 0001_initial.py  # SecurityAuditEvent initial migration
│   │       │       ├── 0002_alter_securityauditevent_event_type.py # Added GITHUB_REPOSITORIES_SYNCED
│   │       │       ├── 0003_alter_securityauditevent_event_type.py # Added GITHUB_PULL_REQUEST_CREATED & SYNCED
│   │       │       ├── 0004_alter_securityauditevent_add_agent_run_events.py # Added AGENT_RUN_CREATED & AGENT_RUN_CANCELLED
│   │       │       ├── 0005_alter_securityauditevent_event_type.py # Step 16 MCP SecurityAuditEvent choices
│   │       │       ├── 0006_alter_securityauditevent_event_type.py # Step 17 Sandbox SecurityAuditEvent choices
│   │       │       └── 0007_alter_securityauditevent_event_type.py # Step 18.5 Coding workspace/operation SecurityAuditEvent choices
│   │       ├── mcp/                     # Model Context Protocol (MCP) Governance, Credentials & Approvals (Step 16)
│   │       │   ├── __init__.py
│   │       │   ├── apps.py              # AppConfig (apps.mcp)
│   │       │   ├── models.py            # MCPServer, MCPServerCredentialReference, MCPTool, MCPPermission, MCPApprovalRequest, MCPExecutionRecord
│   │       │   ├── serializers.py       # Public serializers (strictly omits raw secrets)
│   │       │   ├── urls.py              # /api/v1/mcp/ public endpoints
│   │       │   ├── views.py             # MCP CRUD, connect/disconnect/refresh/test/health, tool/permission/approval/execution views
│   │       │   ├── internal_urls.py     # /api/v1/internal/mcp/ routing (authorize, runtime-config, sync-tools, executions)
│   │       │   ├── internal_views.py    # Internal service-authenticated policy & audit endpoints
│   │       │   ├── services/
│   │       │   │   ├── approvals.py     # Atomic MCPApprovalService (ownership, expiration, AgentRun resumption)
│   │       │   │   ├── credentials.py   # Credential isolation (env, secret_file, github_app, Fernet)
│   │       │   │   ├── policy.py        # MCPPolicyService (RBAC, repo/run isolation, schema/args hashes)
│   │       │   │   └── registry.py      # MCPRegistryService (SSRF/STDIO validation, schema-mutation invalidation)
│   │       │   ├── migrations/
│   │       │   │   └── 0001_initial.py  # Initial MCP governance schema migration
│   │       │   └── tests/               # MCP security, RBAC, isolation, approval, config hardening, internal & public API tests
│   │       │       ├── test_config_hardening.py
│   │       │       ├── test_policy_and_approvals.py
│   │       │       └── test_public_api.py
│   │       ├── projects/                # Project management (empty placeholder)
│   │       └── repositories/            # Git, GitHub App & Repository Intelligence / Hybrid RAG (Step 11, 14 & 15)
│   │           ├── __init__.py
│   │           ├── apps.py              # AppConfig (apps.repositories)
│   │           ├── internal_urls.py     # /api/v1/internal/repositories/ routing (<id>/index-batch/, <id>/intelligence/, <id>/search/, workspace/authorize/, workspace/operations/audit/)
│   │           ├── models.py            # GitHubInstallation, GitHubWebhookEvent, Repository, GitOperation, PullRequest, RepositoryIndex, IndexedFile, CodeSymbol, CodeDependency, CodeChunk (HNSW + FTS GIN)
│   │           ├── serializers.py       # Serializers for GitHub sync, operations, PRs, intelligence overview, hybrid RAG search & internal search
│   │           ├── urls.py              # /api/v1/repositories/ routing (repos, sync, status, install, callback, webhook, operations, pulls, index, intelligence, search, symbols, deps, impact)
│   │           ├── views.py             # Public & internal repository views (trigger, status, overview, hybrid search, symbols, deps, impact, batch ingestion, internal search, workspace auth & audit)
│   │           ├── services/
│   │           │   ├── __init__.py
│   │           │   ├── github_app.py    # GitHubAppService (JWT RS256, token cache, webhook HMAC)
│   │           │   ├── intelligence.py  # pgvector CosineDistance semantic search, PostgreSQL FTS lexical search, RRF hybrid fusion, chunk reuse/backfill & blast radius
│   │           │   ├── pull_request.py  # PullRequestService (preview fingerprinting, PR creation, live status sync)
│   │           │   └── sync.py          # RepositorySyncService (paginated discovery, upserts, tombstoning)
│   │           ├── migrations/
│   │           │   ├── 0001_initial.py  # GitHubInstallation & GitHubWebhookEvent initial migration
│   │           │   ├── 0002_repository.py # Repository model migration
│   │           │   ├── 0003_gitoperation.py # GitOperation model migration (Phase 4)
│   │           │   ├── 0004_pullrequest.py # PullRequest model migration (Phase 5)
│   │           │   ├── 0005_indexedfile_codesymbol_codedependency_codechunk_and_more.py # Step 14 Repository Intelligence + HNSW vector index
│   │           │   └── 0006_codechunk_embedding_metadata_and_fts.py # Step 15 CodeChunk embedding_model, embedding_dimensions & PostgreSQL FTS GinIndex
│   │           └── tests/               # Repository, GitHub App, PR, Sync & pgvector Hybrid RAG test suites
│   │               ├── test_coding_workspace_api.py
│   │               ├── test_git_operations.py
│   │               ├── test_github_app.py
│   │               ├── test_pull_requests.py
│   │               ├── test_repository_intelligence.py
│   │               └── test_repository_sync.py
│   │       └── sandbox/                   # Isolated Docker Code Sandbox governance & audit (Step 17)
│   │           ├── __init__.py
│   │           ├── apps.py              # AppConfig (apps.sandbox)
│   │           ├── models.py            # SandboxExecution model (status, cleanup_status, redacted excerpts, test_report, security_profile)
│   │           ├── serializers.py       # SandboxExecutionSerializer
│   │           ├── views.py             # Public /api/v1/sandbox/* & /api/v1/agent-runs/<id>/sandbox/ views (IDOR-isolated)
│   │           ├── internal_views.py    # Internal /api/v1/internal/sandbox/{authorize,executions}/ views
│   │           ├── urls.py
│   │           ├── internal_urls.py
│   │           ├── migrations/
│   │           │   ├── 0001_initial.py  # SandboxExecution schema migration
│   │           │   └── 0002_sandboxexecution_test_report.py  # Step 17.4 structured test_report JSONField migration
│   │           └── tests/
│   │               └── test_sandbox_api_and_security.py
│   │
│   └── agent-runtime/                   # FastAPI AI agent execution service
│       ├── requirements.txt             # Pinned Python dependencies (FastAPI, Redis, Uvicorn, httpx, pytest)
│       ├── pytest.ini                   # Asyncio test configuration
│       ├── app/
│       │   ├── main.py                  # ASGI factory create_app() & lifespan context manager
│       │   ├── core/
│       │   │   ├── __init__.py          # Settings export marker
│       │   │   ├── auth.py              # Constant-time internal service authentication middleware (rotation support)
│       │   │   ├── claims.py            # Redis DB 1 distributed execution claims, atomic Lua scripts, fencing & lease renewal
│       │   │   ├── config.py            # Pydantic Settings & strict validation (coordinator timeouts & lease settings)
│       │   │   ├── exceptions.py        # Centralized error handlers & normalized JSON envelopes
│       │   │   ├── http_client.py       # Async httpx client pool with correlation header propagation
│       │   │   ├── logging.py           # Single-line JSON logger with ContextVar correlation & scrubbing
│       │   │   ├── middleware.py        # CorrelationIdMiddleware & streaming RequestBodyLimitMiddleware
│       │   │   └── redis.py             # redis.asyncio connection pool lifecycle & health checks
│       │   ├── api/
│       │   │   ├── __init__.py          # API routers export
│       │   │   ├── health.py            # Decoupled /health (liveness) and /health/ready (readiness)
│       │   │   └── v1/
│       │   │       ├── __init__.py      # V1 API package marker
│       │   │       ├── router.py        # Versioned router prefix /api/v1 & includes internal_router
│       │   │       ├── internal_router.py # Internal execution endpoints (/execute/, /status/, /cancel/, /resume/)
│       │   │       ├── internal_repo_router.py # Internal repo indexing, impact analysis & /embed-query/ endpoints
│       │   │       ├── internal_mcp_router.py # Internal MCP control plane (/servers/connect, disconnect, refresh, test, health, status)
│       │       │       └── schemas.py       # Strict Pydantic communication contracts (execution, indexing, embed-query)
│       │   ├── mcp/                     # Model Context Protocol (MCP) Client, Manager, Registry, Policy & Adapters (Step 16)
│       │   │   ├── __init__.py
│       │   │   ├── client.py            # NexMCPClient (official mcp SDK, Streamable HTTP, STDIO, memory streams)
│       │   │   ├── contracts.py         # Pydantic v2 MCP transport, capability, policy, and result contracts
│       │   │   ├── exceptions.py        # Normalized domain MCPError hierarchy
│       │   │   ├── manager.py           # MCPConnectionManager (bounded lifecycle, health probes, shutdown)
│       │   │   ├── policy.py            # MCPPolicyEngine (schema validation, budgets, loop guard, Django auth, events)
│       │   │   ├── registry.py          # MCPToolRegistry (namespacing, fingerprint tamper checks, untrusted formatting)
│       │   │   ├── security.py          # SSRF defense, STDIO sandbox isolation, secret redaction, schema validators
│       │   │   ├── servers/             # Built-in NEX MCP adapters (github, filesystem, coding_workspace, database, docker, browser)
│       │   │   └── workspace.py         # UUID-scoped read-only repository workspace resolver (/workspaces)
│       │   ├── tools/
│       │   │   ├── __init__.py
│       │   │   └── mcp_bridge.py        # LangChain StructuredTool converter, MCPToolExecutionNode & approval pause/resume routing
│       │   ├── workflows/               # Provider-independent workflow execution interface
│       │   │   ├── __init__.py          # Workflow package exports
│   │       │   ├── base.py              # BaseWorkflow ABC & WorkflowResult contract
│   │       │   ├── context.py           # WorkflowContext dataclass with cooperative cancellation events
│   │       │   └── registry.py          # WorkflowRegistry singleton (real inspect workflow, stubs for others)
│       │   ├── agents/                  # LangGraph workflow engine, Repository Intelligence & RAG (Phase 3, 4, 5, Step 13, 14, 15)
│       │   │   ├── __init__.py          # Public exports (AgentState, NexGraphFactory, InspectWorkflow, schemas, etc.)
│       │   │   ├── checkpointer.py      # Async PostgreSQL checkpointer manager (AsyncPostgresSaver + MemorySaver fallback)
│       │   │   ├── events.py            # RuntimeEventPublisher & NexLLMObservabilityCallbackHandler (tokens, models, durations)
│       │   │   ├── exceptions.py        # Graph & LLM domain exceptions (GraphBuildError, CheckpointerNotReadyError, LLMProviderError, etc.)
│       │   │   ├── execution.py         # LangGraphWorkflow adapter + stub workflows
│       │   │   ├── graph_factory.py     # NexGraphFactory builder and compiler
│       │   │   ├── inspect_detection.py # Deterministic manifest-based technology detector
│       │   │   ├── inspect_nodes.py     # 12 inspection graph nodes with RAG retrieval context enrichment & RAG-001 evidence verification
│       │   │   ├── inspect_schemas.py   # Pydantic schemas (InspectionReport v1.0.0 including retrieval_summary, Finding, FindingEvidence, etc.)
│       │   │   ├── inspect_workflow.py  # InspectWorkflow(LangGraphWorkflow) 12-node pipeline
│       │   │   ├── llm_provider.py      # Centralized LLM & Embeddings provider (Mock / OpenAI / Anthropic, batching, dimension check, retry)
│       │   │   ├── nodes.py             # BaseNode interface and CancellationCheckNode
│       │   │   ├── repo_intelligence/   # Repository Intelligence & RAG Evidence package (Step 14 & Step 15)
│       │   │   │   ├── __init__.py
│       │   │   │   ├── architecture.py  # Architecture layer classifier
│       │   │   │   ├── chunker.py       # Symbol-aware bounded code chunker with SHA-256 hashes
│       │   │   │   ├── dependencies.py  # Import dependency graph & Tarjan circular dependency detection
│       │   │   │   ├── discovery.py     # Structure, language, framework & entry-point discovery
│       │   │   │   ├── impact.py        # Blast radius impact simulator
│       │   │   │   ├── indexer.py       # Incremental indexer with chunk-hash embedding reuse, sensitive path defense & failure safety
│       │   │   │   ├── parser.py        # AST/lexical parsers across Python, JS/TS, and Go
│       │   │   │   ├── retriever.py     # Reusable hybrid RAG evidence retriever (<untrusted_file_content> escaping & budget)
│       │   │   │   └── schemas.py       # Parsed symbols, chunks, dependencies & impact schemas
│       │   │   ├── state.py             # AgentState TypedDict and make_initial_state
│       │   │   ├── coding/              # Steps 18.1–18.7 Coding Agent (contracts, lifecycle, boundaries, understanding, analyzer, planner, structure, selector, dependencies, assembler, prompt_builder, generation, patch_builder, workspace, file_ops, verification, failure_analysis, review, git_delivery, nodes, CodingAgentWorkflow)
│       │   │   └── test_workflow.py     # Step 17 Sandboxed verification LangGraph workflow (TestWorkflow)
│       │   ├── sandbox/                 # Step 17 / 17.3 Sandbox Controller client, Lua concurrency quotas & orchestration
│       │   │   ├── __init__.py
│       │   │   ├── client.py            # Async HTTP client to sandbox-controller (X-Internal-Service-Key)
│       │   │   ├── contracts.py         # Strict Pydantic SandboxRunSpec & SandboxOutcome schemas
│       │   │   ├── exceptions.py        # Domain exceptions
│       │   │   ├── manager.py           # Pre-flight Django auth, atomic quota leases, restart poll resilience & SSE events
│       │   │   └── quota.py             # Redis DB 1 Lua scripts for per-user/global concurrency & fenced leases
│       │   └── services/                # Business-logic services
│       │       ├── __init__.py          # Services export
│       │       └── coordinator.py       # ExecutionCoordinator (claims, background tasks, timeouts, reporting)
│       └── tests/                       # Comprehensive FastAPI test suite (224 passed, 2 opt-in external OpenAI skipped)
│           ├── __init__.py
│           ├── conftest.py              # Test settings, async client fixtures & singleton llm_provider test isolation
│           ├── test_api_v1.py           # V1 router tests
│           ├── test_body_limit.py       # Request body size limit tests
│           ├── test_checkpointing.py    # PostgreSQL and memory checkpointer lifecycle tests
│           ├── test_claims.py           # Redis DB 1 atomic claim acquisition, fencing, renewal, release tests
│           ├── test_config.py           # Settings validation tests
│           ├── test_coordinator.py      # Execution coordinator lifecycle, timeout, cancellation, reporting tests
│           ├── test_exceptions.py       # Error normalization tests
│           ├── test_graph_foundation.py # AgentState, NexGraphFactory, BaseNode, CancellationCheckNode tests
│           ├── test_health.py           # Health endpoints tests
│           ├── test_human_approval.py   # HumanApprovalGate interrupt & resumption tests
│           ├── test_inspect_workflow.py # Technology detection, schemas, RAG retriever, InspectWorkflow e2e tests
│           ├── test_llm_provider.py     # Provider selection, embeddings batching, validation, retry & SecretStr tests
│           ├── test_middleware.py       # Middleware stack tests
│           ├── test_openai_live.py      # Opt-in live OpenAI chat & embeddings tests (skipped unless RUN_REAL_OPENAI_TESTS=true)
│           ├── test_redis.py            # Redis connection pool tests
│           ├── test_reliability.py      # Worker reliability, cancellation & state replay tests
│           ├── test_repo_intelligence.py# AST parser, chunker, indexer reuse/failure, /embed-query/ & impact endpoint tests
│           ├── test_runtime_events.py   # Runtime event publisher & LLM observability handler tests
│           ├── test_service_auth.py     # Internal service key authentication & rotation tests
│           ├── test_coding_agent_context_intelligence.py # Step 18.3 structure, file selection, dependency & context assembly tests
│           ├── test_coding_agent_file_operations.py # Step 18.5 workspace, controlled file operations, approval, batch, recovery & MCP adapter tests
│           ├── test_coding_agent_foundation.py # Step 18.1 Coding Agent contracts, lifecycle & approval graph tests
│           ├── test_coding_agent_generation.py # Step 18.4 code generation, prompt builder, patch builder & validator tests
│           ├── test_coding_agent_planning.py   # Step 18.2 TaskUnderstanding, RepositoryAnalysis, Planner & clarification tests
│           ├── test_coding_agent_review_and_delivery.py # Step 18.7 DeveloperReviewEngine, DeliveryApprovalValidator, GitDeliveryBoundary & E2E delivery tests
│           ├── test_coding_agent_verification_loop.py # Step 18.6 FunctionalVerificationEngine, FailureAnalysisEngine & bounded repair loop tests
│           ├── test_sandbox_runtime.py  # Step 17 SandboxRuntimeManager & TestWorkflow unit tests
│           ├── test_state_safety.py     # Secret redaction & state safety boundary tests
│           └── test_workflow_integration.py # LangGraphWorkflow adapter & registry integration tests
│
│   └── sandbox-controller/              # Step 17 Isolated Docker Code Sandbox Controller
│       ├── Dockerfile                   # Multi-stage sandbox controller image
│       ├── requirements.txt             # FastAPI, uvicorn, pydantic-settings, httpx
│       ├── app/
│       │   ├── main.py                  # Lifespan, Docker capability probe & startup orphan reconciliation
│       │   ├── core/                    # Config, InternalServiceAuthMiddleware, secret-scrubbing logger
│       │   ├── engine/                  # Contracts, custom seccomp.json, policy engine, clean-room staging, streaming Docker client, structured test report parser, durable state store, manager
│       │   └── api/                     # /health, /health/ready, /api/v1/sandbox/{capabilities,executions,reconcile}
│       └── tests/                       # Controller unit, structured test report & live Docker containment suites
│
├── cli/
│   ├── nex/                             # NEX CLI application package
│   │   ├── __init__.py                  # Package metadata & version (0.1.0)
│   │   ├── main.py                      # NexTyper application & argument hoisting entry point
│   │   ├── client/                      # Backend API communication
│   │   │   ├── __init__.py
│   │   │   ├── contracts.py             # Pydantic models for backend contracts
│   │   │   ├── django.py                # Synchronous httpx client for Django API gateway (runs, context upload, dispatch, polling)
│   │   │   └── exceptions.py            # Typed client transport exceptions
│   │   ├── commands/                    # Command implementations
│   │   │   ├── __init__.py              # Command exports
│   │   │   ├── auth.py                  # nex auth (login, logout, whoami, github status/connect)
│   │   │   ├── config.py                # nex config (show, path, get, set with secret masking)
│   │   │   ├── fix.py                   # nex fix (issue fix plan & HIGH-risk approval)
│   │   │   ├── git.py                   # nex git (status, branches, log, diff, remotes, inspect, branch create/switch, stage, unstage, staged, commit, push)
│   │   │   ├── init.py                  # nex init (.nex/config.toml scaffolding)
│   │   │   ├── inspect.py               # nex inspect (AI codebase intelligence, --path, --dry-run, --json, --summary)
│   │   │   ├── mcp.py                   # nex mcp (list, add, remove, inspect, connect, disconnect, refresh, test, tools)
│   │   │   ├── pr.py                    # nex pr (CRITICAL-risk approval, PR comparison preview, publish, list, view)
│   │   │   ├── repo.py                  # nex repo (index, status, search --mode, symbols, deps --internal-only, impact)
│   │   │   ├── repos.py                 # nex repos (list, sync, show synchronized repositories)
│   │   │   ├── review.py                # nex review (--staged diff inspection)
│   │   │   ├── runs.py                  # nex runs (list with status/command filters, show with telemetry/events/report, cancel, get, events -f)
│   │   │   ├── security.py              # nex security (sensitive file & credential scan)
│   │   │   └── test.py                  # nex test (hybrid sandbox policy verification)
│   │   ├── config/                      # Configuration management
│   │   │   ├── __init__.py
│   │   │   ├── loader.py                # Layered config loader & TOML serialization
│   │   │   ├── paths.py                 # User & project config path resolution
│   │   │   └── schema.py                # Pydantic configuration schema
│   │   ├── core/                        # Core execution & safety boundaries
│   │   │   ├── __init__.py
│   │   │   ├── approvals.py             # ApprovalPolicy & RiskLevel (LOW, MEDIUM, HIGH, CRITICAL)
│   │   │   ├── context.py               # CLIContext aggregate
│   │   │   ├── credentials.py           # OS Keyring & encrypted fallback vault
│   │   │   ├── exceptions.py            # Domain exceptions with exit code mappings
│   │   │   ├── execution_policy.py      # ExecutionPolicy (LOCAL vs REMOTE_SANDBOX)
│   │   │   ├── exit_codes.py            # POSIX ExitCode constants (0 to 8)
│   │   │   ├── git.py                   # Local Git service (safe subprocess, diff redaction, state parsing, branch management, staging, commit, push)
│   │   │   └── repository.py            # GitStatus, collect_safe_context, inventory_complete tracking, path traversal & sensitive file scan
│   │   └── output/                      # Terminal & JSON presentation
│   │       ├── __init__.py
│   │       ├── json.py                  # Machine-readable JSON output on stdout
│   │       └── terminal.py              # Rich Cyber Brutalist formatting with design tokens
│   └── tests/                           # CLI automated test suite (191 tests across 20 files)
│       ├── __init__.py
│       ├── test_approvals_and_policy.py # ApprovalPolicy, RiskLevel, and ExecutionPolicy tests
│       ├── test_auth.py                 # CLI PKCE and credentials vault tests
│       ├── test_auth_github.py          # GitHub CLI authentication tests
│       ├── test_cli_commands.py         # Typer argument hoisting and command execution tests
│       ├── test_client.py               # Django API client tests
│       ├── test_config.py               # Layered config & TOML serialization tests
│       ├── test_context_collector.py    # Context collection, limits, gitignore, and sensitivity tests
│       ├── test_exit_codes_and_exceptions.py # POSIX exit code mapping tests
│       ├── test_git.py                  # Local Git inspection test suite
│       ├── test_git_operations.py       # Safe Git operations (branch, stage, commit, push, plan) tests
│       ├── test_inspect_command.py      # nex inspect e2e, dry-run, json, scoped path, error tests
│       ├── test_live_monitoring.py      # nex runs events [-f] SSE stream and live stepper tests
│       ├── test_mcp.py                  # Step 16 nex mcp CLI subcommands & JSON mode tests
│       ├── test_output.py               # Cyber Brutalist terminal output tests
│       ├── test_pr.py                   # Pull Request integration test suite
│       ├── test_repo_commands.py        # nex repo index, status, search (--mode/--symbol-type/degraded), impact tests
│       ├── test_repos.py                # GitHub repository discovery CLI tests
│       ├── test_repository.py           # Repository path validation tests
│       ├── test_runs_commands.py        # nex runs list, show, cancel, filters, and JSON tests
│       └── test_scale_and_hardening.py  # Large repo inventory bounds, symlink defense & scale tests
│
├── frontend/                            # React web application (Step 8 Foundation)
│   ├── index.html                       # HTML entry point with Cyber Brutalist fonts
│   ├── package.json                     # Frontend dependencies & scripts (pure JS)
│   ├── vite.config.js                   # Vite config, dev server proxy (/api, /health) & Vitest setup
│   ├── tailwind.config.js               # Cyber Brutalist tokens, colors, & typography
│   ├── postcss.config.js                # PostCSS Tailwind & Autoprefixer plugin config
│   ├── public/                          # Static assets and icons
│   ├── src/                             # Application source code (strict JS/JSX)
│   │   ├── main.jsx                     # React DOM entry point & Providers mount
│   │   ├── app/
│   │   │   ├── store.js                 # Centralized Redux Toolkit store
│   │   │   ├── hooks.js                 # Typed React-Redux hook wrappers
│   │   │   ├── router.jsx               # React Router DOM route definitions
│   │   │   └── providers.jsx            # Provider composition (Redux + ErrorBoundary)
│   │   ├── components/
│   │   │   ├── auth/                    # Authentication guards & dialogs
│   │   │   │   ├── AccountLinkingModal.jsx # Multi-provider identity conflict & credential linking modal
│   │   │   │   └── ProtectedRoute.jsx   # Route guard with auth & role check
│   │   │   ├── github/                  # GitHub App Integration components
│   │   │   │   └── GitHubIntegrationCard.jsx # GitHub App authorization, connection status & disconnect modal
│   │   │   ├── runs/                    # Agent run observability components (Phase 5, 6 & 7)
│   │   │   │   ├── RunObservabilityPanel.jsx # 12-stage stepper, telemetry bar (tokens/models/duration), live log viewer & SSE stream
│   │   │   │   └── InspectionReportViewer.jsx # Structured report viewer with verified GitHub commit blob links, fallback relative paths, collapsible findings, XSS-safe code blocks, and JSON export/download
│   │   │   ├── ui/                      # Cyber Brutalist UI Kit
│   │   │   │   ├── Button.jsx           # Variants (primary, secondary, outline, danger, cyan)
│   │   │   │   ├── Input.jsx            # Form input with icon, error, and monospace styling
│   │   │   │   ├── Textarea.jsx         # Multiline cyber brutalist input
│   │   │   │   ├── Select.jsx           # Form select with custom chevron indicator
│   │   │   │   ├── Checkbox.jsx         # Custom square high-contrast checkbox
│   │   │   │   ├── Badge.jsx            # Status & tag badges with optional pulse dot
│   │   │   │   ├── Modal.jsx            # Native HTML5 <dialog> with overscroll containment
│   │   │   │   ├── ConfirmDialog.jsx    # Destructive action confirmation modal
│   │   │   │   ├── Tooltip.jsx          # Cyber hover/focus tooltip
│   │   │   │   ├── Dropdown.jsx         # Accessible popover menu with click-outside dismiss
│   │   │   │   ├── Tabs.jsx             # Cyber brutalist active underline tab strip
│   │   │   │   ├── Table.jsx            # Monospace data table with hover row states
│   │   │   │   └── Skeleton.jsx         # Cyber brutalist pulse skeleton loader
│   │   │   └── feedback/                # Feedback & boundary components
│   │   │       ├── ErrorBoundary.jsx    # React error boundary with crash report & retry
│   │   │       ├── LoadingSpinner.jsx   # Activity spinner with message slot
│   │   │       ├── EmptyState.jsx       # Terminal-style dashed empty slate
│   │   │       ├── ErrorState.jsx       # API error slate with retry action
│   │   │       ├── Toast.jsx            # Toast container & auto-dismiss item alerts
│   │   │       └── Alert.jsx            # Inline status alert banners
│   │   ├── config/
│   │   │   └── env.js                   # Validated Vite environment configuration & safe diagnostics
│   │   ├── features/
│   │   │   ├── auth/
│   │   │   │   └── authSlice.js         # Redux auth state slice (user, token, role, emailVerified)
│   │   │   └── ui/
│   │   │       └── uiSlice.js           # UI state slice (sidebar, drawer, notice, toasts)
│   │   ├── layouts/
│   │   │   ├── AppLayout.jsx            # Dashboard shell (Sidebar, TopNav, Mobile Drawer)
│   │   │   ├── PublicLayout.jsx         # Public shell with header and footer
│   │   │   ├── AuthLayout.jsx           # Centered authentication shell
│   │   │   ├── Breadcrumb.jsx           # Monospace breadcrumb navigation trail
│   │   │   └── PageHeader.jsx           # Standard header with title, badge, and actions
│   │   ├── lib/
│   │   │   └── utils.js                 # cn (clsx + twMerge) and UUID generator
│   │   ├── pages/
│   │   │   ├── auth/
│   │   │   │   ├── LoginPage.jsx        # Email/password and OAuth (Google, GitHub) login
│   │   │   │   ├── RegisterPage.jsx     # Registration with email verification flow
│   │   │   │   ├── ForgotPasswordPage.jsx # Password reset email request
│   │   │   │   └── CliAuthConsentPage.jsx # CLI OAuth PKCE approval & callback consent
│   │   │   ├── DashboardPage.jsx        # Live system control dashboard (telemetry, repositories, Git activity, shortcuts)
│   │   │   ├── ProjectsPage.jsx         # Projects & Repositories dashboard (metrics, filters, sync, tabs, PR preview & creation)
│   │   │   ├── RunsPage.jsx             # Production Agent Runs dashboard featuring aggregate metrics banner, URL filter sync, search input, target scope column, and cursor pagination
│   │   │   ├── RunDetailPage.jsx        # Dedicated 5-tab agent run detail & live monitoring page (/runs/:runId) featuring Execution Timeline, Inspection Report, Telemetry, MCP Tools, and Failure Diagnostics + Approval Banner
│   │   │   ├── McpPage.jsx              # Step 16 MCP Governance Console (/mcp: servers, tools, permissions, approvals, audit executions)
│   │   │   ├── ApprovalsPage.jsx        # Human-in-the-loop approvals (MCP tool approvals, Git ops, 4-tier policy matrix, audit trail)
│   │   │   ├── HistoryPage.jsx          # Immutable audit log (searchable, filterable, paginated Git operations)
│   │   │   ├── SettingsPage.jsx         # Identity credentials, password reset, GitHub App, CLI sessions, API architecture
│   │   │   └── NotFoundPage.jsx         # 404 terminal-style error page
│   │   ├── services/
│   │   │   ├── index.js                 # Centralized services export
│   │   │   ├── api.js                   # Axios client with correlation ID & token refresh
│   │   │   ├── authApi.js               # Dedicated authentication and CLI API endpoints
│   │   │   ├── githubApi.js             # Dedicated GitHub App authorization & disconnect API
│   │   │   ├── repositoryApi.js         # Repository listing, detail, sync, Git operations, and PR API
│   │   │   ├── runsApi.js               # Agent execution runs, events, telemetry, metrics, approveRun, stream tickets & SSE API
│   │   │   ├── mcpApi.js                # Step 16 MCP governance, tools, permissions, approvals & executions API
│   │   │   ├── systemApi.js             # Liveness and readiness system health probes
│   │   │   ├── firebase.js              # Firebase SDK singleton and auth helper methods
│   │   │   └── errorHandler.js          # Django error envelope normalization (DRF + status)
│   │   └── styles/
│   │       └── index.css                # CSS variables, modern <dialog> & brutal scrollbars
│   └── tests/                           # Vitest component & unit tests (167 tests across 30 test suites)
│       ├── vitest.setup.js              # JSDOM polyfills & setup
│       ├── test-utils.jsx               # Custom render with Redux and MemoryRouter
│       ├── AccountLinkingModal.test.jsx # Account linking & credential merge flow tests
│       ├── api.test.js                  # Axios configuration, interceptor & retry tests
│       ├── AppLayout.test.jsx           # App layout navigation & shell tests
│       ├── ApprovalsPage.test.jsx       # Approvals page tabs, policy matrix & pending badges
│       ├── authApi.test.js              # Dedicated authApi endpoint & sync tests
│       ├── authSlice.test.js            # Redux auth slice reducers & actions
│       ├── Button.test.jsx              # Button variants & state tests
│       ├── CliAuthConsentPage.test.jsx  # CLI PKCE authorization consent tests
│       ├── DashboardPage.test.jsx       # Live telemetry, metrics, activity & refresh tests
│       ├── env.test.js                  # Environment configuration validation
│       ├── ErrorBoundary.test.jsx       # Crash capture & fallback rendering
│       ├── errorHandler.test.js         # DRF error envelope normalization
│       ├── firebase.test.js             # Firebase auth provider & token tests
│       ├── GitHubIntegrationCard.test.jsx # GitHub App connect & disconnect flow tests
│       ├── HistoryPage.test.jsx         # Immutable audit log search, filter & copy tests
│       ├── InspectionReportViewer.test.jsx # Report rendering, verified GitHub commit links & findings
│       ├── Modal.test.jsx               # HTML5 native dialog modal tests
│       ├── NotFoundPage.test.jsx        # 404 page rendering & navigation
│       ├── ProjectsPage.test.jsx        # Repository dashboard, filters, sync, tabs & PR tests
│       ├── ProjectsPageIntelligence.test.jsx # Intelligence tab normalization, hybrid RAG search & degraded notice tests
│       ├── ProtectedRoute.test.jsx      # Auth route guard & redirect tests
│       ├── RunDetailPage.test.jsx       # Run detail page, 4-tab navigation, telemetry & SSE tests
│       ├── RunObservabilityPanel.test.jsx # 12-stage stepper, telemetry, SSE stream & log tests
│       ├── RunsPage.test.jsx            # Aggregate metrics banner, URL sync, scope & filtering tests
│       ├── SettingsPage.test.jsx        # Profile, CLI sessions, revoke & API gateway tests
│       ├── systemApi.test.js            # System health probe tests
│       └── uiSlice.test.js              # Redux UI state slice tests
│
├── packages/
│   └── shared/                          # Shared code across services (empty)
│
├── infrastructure/
│   ├── docker/
│   │   ├── backend/
│   │   │   └── Dockerfile               # Multi-stage Django backend image
│   │   ├── agent-runtime/
│   │   │   └── Dockerfile               # Multi-stage FastAPI agent-runtime image
│   │   ├── sandbox-python/
│   │   │   └── Dockerfile               # Hardened UID 10001 Python/pytest/ruff sandbox image (Step 17)
│   │   ├── sandbox-node/
│   │   │   └── Dockerfile               # Hardened UID 10001 Node/vitest sandbox image (Step 17)
│   │   ├── cli/                         # CLI Dockerfile (not yet needed)
│   │   └── frontend/
│   │       ├── Dockerfile               # Multi-stage React frontend image (deps, dev, build, prod)
│   │       └── nginx.conf               # Hardened SPA Nginx configuration for production runtime
│   ├── nginx/
│   │   ├── nginx.conf                   # Nginx reverse-proxy configuration
│   │   └── README.md                    # Production TLS deployment checklist
│   └── redis/
│       └── redis.conf.template          # Redis config template (password via file, not CLI args)

├── docs/
│   ├── MCP_TOOL_SYSTEM.md               # Step 16 MCP architecture & security manual
│   └── DOCKER_SANDBOX.md                # Step 17 Isolated Docker Code Sandbox architecture & operations guide
│
├── scripts/                             # Development and automation scripts (empty)
├── tests/                               # Cross-service integration tests (empty)
└── workspaces/                          # Read-only repository workspace checkouts (<repo_uuid>/, gitignored contents + .gitkeep)
```

---

## 3. Technology Stack

| Layer | Technology | Pinned Version | Status |
|---|---|---|---|
| **Primary Database** | PostgreSQL + pgvector | pg17 (vector 0.8.7) | **Operational & Verified** |
| **Backend API** | Django | 5.2.3 | **Operational & Verified** |
| **Backend Framework** | Django REST Framework | 3.16.0 | **Operational & Verified** |
| **Database Driver** | psycopg (v3 binary) | 3.2.9 | **Operational & Verified** |
| **Redis Cache / Driver** | django-redis | 5.4.0 (redis 8.1.0) | **Operational & Verified** |
| **Settings Management**| django-environ | 0.12.0 | **Operational & Verified** |
| **Static Files** | whitenoise | 6.9.0 | Configured |
| **WSGI Server** | gunicorn | 23.0.0 | **Operational & Verified** |
| **AI Agent Runtime** | FastAPI | 0.115.14 | **Operational & Verified** |
| **ASGI Server** | uvicorn[standard] | 0.34.3 | **Operational & Verified** |
| **Agent Settings** | pydantic-settings | 2.10.1 | Configured |
| **Cache / Queue** | Redis | 7.4.4-alpine | **Operational & Verified** |
| **Reverse Proxy** | Nginx | 1.28.0-alpine | **Operational & Verified** |
| **Frontend UI Library**| React | 18.3.1 | **Operational & Verified** |
| **Frontend Language** | JavaScript (ES Modules)| ES2022+ (No TS) | **Operational & Verified** |
| **Frontend Bundler** | Vite | 6.2.0 | **Operational & Verified** |
| **Frontend Styling** | Tailwind CSS | 3.4.17 | **Operational & Verified** |
| **Frontend State** | Redux Toolkit | 2.6.0 | **Operational & Verified** |
| **Frontend Routing** | React Router DOM | 6.29.0 | **Operational & Verified** |
| **Frontend HTTP Client**| Axios | 1.8.1 | **Operational & Verified** |
| **Frontend Test Runner**| Vitest + RTL | 3.0.6 / 16.2.0 | **167/167 Tests Passed (30 files)** |
| **Python Base Image** | python:3.12.11-slim-bookworm | 3.12.11 | Pinned in both Dockerfiles |
| **Linter/Formatter** | Ruff | ≥ 0.11, < 1.0 | Configured in pyproject.toml |
| **Type Checker** | mypy | ≥ 1.15, < 2.0 | Configured in pyproject.toml |
| **Test Runner** | pytest / Django test runner | ≥ 8.3 / Django 5.2 | **957 Tests Passed, 2 Skipped Across Stack** |

---

## 4. Database Architecture & Standards

### 4.1 Database Engine & Extension

- **Engine:** PostgreSQL 17 via official `pgvector/pgvector:pg17` image.
- **Vector Extension:** `vector` v0.8.7 enabled via Django migration `apps/backend/apps/core/migrations/0001_enable_pgvector.py`.
- **Driver:** `psycopg[binary]==3.2.9` (psycopg 3 native C-wheel bundle).
- **Driver Integration:** Django's `django.db.backends.postgresql` natively utilizes psycopg 3.

### 4.2 Connection Management & Session Timeouts

Configured in `apps/backend/config/settings/base.py`:

```python
# Persistent connections avoid per-request handshake overhead
CONN_MAX_AGE = env.int("DB_CONN_MAX_AGE", default=60)
CONN_HEALTH_CHECKS = env.bool("DB_CONN_HEALTH_CHECKS", default=True)

# Connection parameters & safety limits
OPTIONS = {
    "connect_timeout": env.int("DB_CONNECT_TIMEOUT", default=10),
    "options": (
        "-c statement_timeout=30000 "                     # 30s query timeout (anti-DoS)
        "-c lock_timeout=10000 "                          # 10s lock timeout (prevents deadlocks)
        "-c idle_in_transaction_session_timeout=60000"    # 60s idle transaction cleanup
    ),
}
```

### 4.3 Model Architecture Conventions

All persistent application models must inherit from `apps.core.models.BaseModel` or `TimeStampedModel`:

| Standard | Rule | Implementation in `BaseModel` |
|---|---|---|
| **Primary Key** | Non-sequential UUIDv4 | `id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)` |
| **Created Timestamp**| Immutable ISO UTC timestamp | `created_at = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)` |
| **Updated Timestamp**| Automatic update on save | `updated_at = models.DateTimeField(auto_now=True, editable=False, db_index=True)` |
| **Default Ordering** | Reverse chronological | `ordering = ["-created_at"]` |
| **Foreign Keys** | Always explicit `on_delete` | Prefer `models.PROTECT` or `models.CASCADE` strictly based on lifecycle ownership. |
| **Indexes** | Explicit `db_index` or `indexes` | Composite indexes on frequently queried pairs; avoid redundant single-column indexes. |
| **Nullability** | Avoid `null=True` on CharField/TextField | Use `blank=True, default=""` for string fields to avoid dual-null states. |

---

## 5. Django Core Backend Architecture & Standards (Step 5A)

### 5.1 Shared API Foundation (`apps.api`)

`apps.api` provides shared infrastructure for all future REST API modules:

| Component | Module | Responsibility |
|---|---|---|
| **Exception Handling** | `exceptions.py` | Centralized DRF `EXCEPTION_HANDLER` normalizing all errors into `{"error": "...", "message": "...", "detail": ...}`. Conceals stack traces and returns correlation IDs on HTTP 500. |
| **Correlation Tracking**| `middleware.py` | `CorrelationIdMiddleware` assigns or validates UUID4 `X-Correlation-Id` on requests and injects into structured logs and response headers. |
| **Rate Limiting** | `throttling.py` | Distributed Redis sliding-window counter via atomic Lua script. O(1) memory, HMAC-masked client keys, 10 distinct policies with endpoint-specific fail-closed/fail-open resilience. |
| **Pagination** | `pagination.py` | `NexPageNumberPagination` (default, offset-based) & `NexCursorPagination` (keyset cursor for high-volume collections). Max page size 100. |
| **Permissions** | `permissions.py` | `IsAuthenticatedUser` (verifies authentication & `is_active`) and `IsReadOnly` (allows safe methods). |
| **API Versioning** | `urls.py` | Versioned route mounting under `/api/v1/` with namespace `api_v1`. |

### 5.2 Distributed Sliding-Window Rate Limiter Architecture

```
Client Request  ──►  CorrelationIdMiddleware (attaches UUID4)
                            │
                     SlidingWindowThrottle
                            │
               Resolve Client ID: user:{id} or ip:{resolved_ip}
                            │
               HMAC-SHA256 Mask: rate:<policy>:<masked_16_hex>:<bucket>
                            │
                     Redis Lua Script (Atomic)
               - Fetch previous & current window counts
               - effective = previous * overlap + current
               - If effective >= limit: return {0, count, retry_after}
               - If effective < limit: INCR current, EXPIRE (2*window), return {1, count, 0}
                            │
               ┌────────────┴────────────┐
             Allowed                  Exceeded
               │                         │
          Continue View          HTTP 429 Too Many Requests
                                 Retry-After: <seconds>
                                 {"error": "rate_limit_exceeded"}
```

### 5.2 Distributed Sliding-Window Rate Limiter Architecture

```
Client Request  ──►  CorrelationIdMiddleware (attaches UUID4)
                            │
                     SlidingWindowThrottle
                            │
               Resolve Client ID: user:{id} or ip:{resolved_ip}
               (canonicalizes IPv4/IPv6, strips proxy ports, takes XFF[-num_proxies])
                            │
               HMAC-SHA256 Mask: rate:<policy>:<masked_16_hex>:<bucket>
                            │
                     Redis Lua Script (Atomic)
               - Fetch previous & current window counts
               - effective = previous * overlap + current
               - If effective >= limit: return {0, count, retry_after}
               - If effective < limit: INCR current, EXPIRE (2*window), return {1, count, 0}
                            │
               ┌────────────┴────────────┐
             Allowed                  Exceeded
               │                         │
          Continue View          HTTP 429 Too Many Requests
                                 Retry-After: <seconds>
                                 {"error": "rate_limit_exceeded"}
```

#### 5.2.1 Algorithm Justification: Sliding Window Counter vs. Log

NEX explicitly implements an **atomic Sliding Window Counter** approximation (using two bucket keys and overlap fraction interpolation) rather than an exact **Sliding Window Log**:

- **Memory Efficiency:** A sliding window log requires a Redis sorted set (`ZADD`) storing individual millisecond timestamps for every request. Under high traffic or DDoS attacks, memory consumption scales linearly with request volume ($O(N)$ memory). The sliding window counter uses exactly 2 scalar integer keys per client ($O(1)$ constant memory), completely preventing memory exhaustion.
- **Atomicity & Latency:** The check-and-increment runs inside a single atomic Redis Lua script in sub-millisecond execution time, avoiding multiple round-trips.
- **Accuracy:** The counter provides ~99% accuracy compared to an exact log, eliminating the $2\times$ burst-at-boundary vulnerability of fixed-window counters while maintaining constant memory overhead.

#### 5.2.2 Explicit Failure-Policy Matrix (All 10 Categories)

NEX separates policies into availability-first (fail-open) and security-first (fail-closed) categories when Redis is unreachable:

| Policy Scope | Limit / Window | Failure Mode | Trade-off & Engineering Rationale |
|---|:---:|:---:|---|
| `anonymous` | 60 / 60s | **FAIL-OPEN** | Availability-first. Preserves public browsing and API health checks during transient Redis outages. |
| `authenticated` | 300 / 60s | **FAIL-OPEN** | Availability-first. Prevents Redis hiccups from breaking active, authenticated developer sessions. |
| `agent_run` | 20 / 60s | **FAIL-OPEN** | Availability-first. Allows ongoing AI agent execution requests; downstream API limits handle provider quota. |
| `admin_operations` | 30 / 60s | **FAIL-CLOSED** | Security-first. Prevents abuse of sensitive administrative and configuration operations during outages. |
| `login` | 10 / 60s | **FAIL-CLOSED** | Security-first. Prevents brute-force credential stuffing and password guessing during Redis downtime. |
| `registration` | 5 / 60s | **FAIL-CLOSED** | Security-first. Blocks automated bot account creation and registration spam during outages. |
| `otp_verify` | 5 / 300s | **FAIL-CLOSED** | Security-first. Prevents brute-forcing short-lived OTP codes during outages. |
| `otp_resend` | 3 / 300s | **FAIL-CLOSED** | Security-first. Blocks SMS/email flooding and cost-exhaustion attacks during outages. |
| `password_reset` | 5 / 300s | **FAIL-CLOSED** | Security-first. Prevents account enumeration and email inbox spamming during outages. |
| `account_sensitive` | 10 / 300s | **FAIL-CLOSED** | Security-first. Protects email changes, 2FA modifications, and security-critical account updates. |

*Global Override:* Operators can set `RATE_LIMIT_FAIL_OPEN=False` in environment settings to enforce universal fail-closed behavior across all endpoints during security incidents.

#### 5.2.3 HMAC Secret Rotation Operational Procedure

Rate-limit keys are derived using `HMAC-SHA256(client_id, RATE_LIMIT_HMAC_SECRET)[:16]`. Raw user IDs and IP addresses are never written to Redis.

**Operational Rotation Steps:**
1. Generate a new cryptographically random 32+ character secret:
   ```bash
   python -c "import secrets; print(secrets.token_hex(32))"
   ```
2. Update `RATE_LIMIT_HMAC_SECRET` in production configuration / secret store.
3. Deploy update via zero-downtime rolling restart of backend workers.
4. **Security & System Impact during Rotation:**
   - Existing Redis keys use the old HMAC hash and naturally expire within $2 \times \text{window}$ (maximum 10 minutes).
   - Requests arriving immediately after rotation compute the new HMAC hash, giving clients a fresh counter starting at 0 for at most one window cycle.
   - No data corruption occurs and zero client identities are leaked.
   - If an immediate reset of all counters is desired, run: `redis-cli --scan --pattern "rate:*" | xargs redis-cli del`.

#### 5.2.4 Trusted Proxy Topology & Anti-Spoofing Architecture

NEX assumes the standard production topology:
`Client -> Proxy_1 (e.g. Cloudflare) -> ... -> Proxy_N (Nginx) -> Django`

- Nginx appends `$remote_addr` to `X-Forwarded-For`.
- The real client IP is strictly extracted from `addresses[-num_proxies]`.
- Any values injected by the client to the left of `-num_proxies` are completely discarded, preventing IP spoofing.
- The resolved IP is canonicalized using `ipaddress` (standardizing IPv4, bracketed IPv6, and compressed/uncompressed IPv6) before HMAC hashing.

---

## 6. Health Checks & Reliability

### 6.1 Endpoint Classification

| Endpoint | Type | Target | Query Executed | Failure Code |
|---|---|---|---|---|
| `GET /health/` | **Liveness** | Django Worker | None (process alive) | 500 |
| `GET /health/live/`| **Liveness** | Django Worker | None (process alive) | 500 |
| `GET /health/ready/`| **Readiness** | Database | `SELECT 1;` | 503 Service Unavailable |
| `GET /nginx-health`| **Liveness** | Nginx Proxy | None (Nginx alive) | 502/503 |
| `docker healthcheck`| **Container** | Postgres/Redis | `pg_isready` / `redis-cli ping` | Container Unhealthy |

### 6.2 Failure Isolation

- When the database is offline, `/health/` continues to return HTTP 200 (process alive).
- When the database is offline, `/health/ready/` returns HTTP 503 `{"error": "service_unavailable", ...}` without leaking passwords, IP addresses, or stack traces.

---

## 7. Migration Management & Operational Procedures

### 6.1 Principles

1. Migrations are strictly version-controlled inside each app (`migrations/` directory).
2. Migrations must be idempotent and non-destructive.
3. Destructive database commands (`migrate --fake`, `flush`, `reset_db`) must **never** be run automatically during container startup.

### 6.2 Development Migration Workflow

```bash
# 1. Create migrations after modifying models
docker compose exec backend python manage.py makemigrations

# 2. Inspect generated SQL before applying
docker compose exec backend python manage.py sqlmigrate <app_name> <migration_number>

# 3. Apply migrations explicitly
docker compose exec backend python manage.py migrate

# 4. Check migration status
docker compose exec backend python manage.py showmigrations
```

### 6.3 Production Migration Workflow

1. Perform database backup prior to migration deployment:
   ```bash
   docker compose -f docker-compose.prod.yml exec postgres \
     pg_dump -U nex -d nex -Fc > "backup_$(date +%Y%m%d_%H%M%S).dump"
   ```
2. Run migration task as a dedicated one-shot job:
   ```bash
   docker compose -f docker-compose.prod.yml run --rm --no-deps backend python manage.py migrate
   ```
3. Verify readiness endpoint:
   ```bash
   curl -f http://localhost:80/health/ready/
   ```

---

## 7. Backup and Restoration Strategy

### 7.1 Logical Backups (`pg_dump`)

- **Format:** Custom compressed format (`-Fc`) allows selective table restore and parallel restoration.
- **Command:**
  ```bash
  pg_dump -U nex -d nex -Fc -f /backups/nex_backup.dump
  ```
- **Restoration:**
  ```bash
  pg_restore -U nex -d nex --clean --if-exists /backups/nex_backup.dump
  ```

### 7.2 Storage Persistence

- Data directory `/var/lib/postgresql/data` is mounted to named volume `postgres_data`.
- Persistent across container teardowns (`docker compose down`).
- Only deleted if explicitly instructed with `-v` (`docker compose down -v`).

---

## 8. Database Security Controls

| Security Control | Implementation | Verification Status |
|---|---|---|
| **No Public Port Exposure** | `5432/tcp: null` in container port bindings. Accessible only on internal Docker network. | **PASSED** |
| **Network Segmentation** | Postgres is on `internal` bridge network (`internal: true`). No outbound internet access. | **PASSED** (`Network is unreachable`) |
| **Credential Isolation** | Passwords injected exclusively via environment variables; never hardcoded or committed. | **PASSED** |
| **Non-Superuser Capability** | Application queries and vector distance calculations verified working under non-superuser role `nex_app`. | **PASSED** |
| **Query Timeout Protection** | `statement_timeout=30s` prevents rogue queries from exhausting connection pools. | **PASSED** |
| **Transaction Leak Protection** | `idle_in_transaction_session_timeout=60s` drops orphaned locks automatically. | **PASSED** |
| **Sanitized Logging** | Nginx access logs `$uri` (no query strings); Django health endpoints log warnings without connection details. | **PASSED** |
| **Startup Secret Validation** | `production.py` aborts startup if `SECRET_KEY`, `ALLOWED_HOSTS`, or `DATABASE_URL` are missing or insecure. | **PASSED** |

---

## 9. FastAPI Agent Runtime Core Architecture (Step 6A)

### 9.1 Architectural Boundaries & Responsibility Separation

NEX enforces a strict architectural boundary between the Django web backend and the FastAPI agent runtime:

| Dimension | Django Core Backend (`apps/backend`) | FastAPI Agent Runtime (`apps/agent-runtime`) |
|---|---|---|
| **Primary Domain** | User accounts, auth/authz, project ownership, billing, audit trail | AI execution runtime, LangGraph workflows, tool orchestration, code analysis |
| **External Reachability** | Accessible via Nginx reverse proxy on port 8080 (public network) | Strictly internal service; not mapped to host ports; not proxied by Nginx |
| **Docker Networks** | `internal` (Postgres, Redis) | `internal` (Backend, Redis) + `egress` (Outbound AI provider APIs) |
| **Redis Database** | DB 0 (`redis://redis:6379/0`) for rate-limiting and cache | DB 1 (`redis://redis:6379/1`) for agent state and execution coordination |
| **Authentication Authority** | Authoritative user model, JWT/session issuance | Internal service caller verification; accepts `X-Correlation-Id` |
| **Public API Gateway** | Primary entry point for web frontend and CLI | Inter-service target invoked exclusively by Django backend |

### 9.2 Application Lifecycle & Connection Pooling

- **Modern Async Lifespan:** Bootstrapped via Starlette/FastAPI `@asynccontextmanager lifespan(app: FastAPI)` in [main.py](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/main.py), superseding deprecated `@app.on_event`.
- **Async Redis Pool:** Managed via `redis.asyncio.ConnectionPool.from_url` in [redis.py](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/core/redis.py) with bounded timeouts (`socket_connect_timeout=2.0s`, `socket_timeout=2.0s`) and max 50 connections.
- **Inter-Service HTTP Pool:** Managed via `httpx.AsyncClient` in [http_client.py](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/core/http_client.py) with automatic outbound `X-Correlation-Id` header injection hook and graceful teardown.

### 9.3 Observability, Correlation Tracking & Security Middlewares

- **Correlation ID Middleware:** [middleware.py](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/core/middleware.py) captures incoming `X-Correlation-Id` (sanitizing to 1–64 alphanumeric, `-`, `_` characters) or generates a clean 32-character UUIDv4 hex identifier. The ID is stored in a `ContextVar[str]` and returned in response headers alongside `X-Process-Time-Ms`.
- **Structured JSON Logging:** [logging.py](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/core/logging.py) emits single-line JSON records to `stdout` containing `timestamp`, `level`, `logger`, `message`, `correlation_id`, and `environment`. Sensitive patterns (`password`, `token`, `secret`, `authorization`, credentials in Redis URLs) are scrubbed automatically.
- **Payload Boundary Enforcement:** `RequestBodyLimitMiddleware` inspects `Content-Length` headers, rejecting payloads exceeding `max_request_body_size_bytes` (10 MB default) with HTTP 413 `PAYLOAD_TOO_LARGE`.
- **Centralized Normalized Error Envelopes:** [exceptions.py](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/core/exceptions.py) formats all error responses (`RequestValidationError`, `HTTPException`, custom `NexRuntimeError`, and unhandled `Exception`) into the uniform NEX JSON envelope. Unhandled 500 exceptions conceal stack traces when `app_debug=False`.

### 9.4 Health Probes & Versioned API

- **Decoupled Health Architecture:** [health.py](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/api/health.py) provides:
  - `GET /health` and `GET /health/live`: Pure liveness check returning HTTP 200 without downstream I/O.
  - `GET /health/ready`: Readiness check probing Redis DB 1 (`PING`) and Django backend reachability (`GET /health/`). Returns HTTP 200 `{"status": "ready"}` or HTTP 503 `{"status": "degraded"}`.
- **Versioned Router:** Mounted at `/api/v1/` in [router.py](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/api/v1/router.py) with `/api/v1/status`, `/api/v1/ping`, and `/api/v1/tasks/verify`.

---

## 10. Django ↔ FastAPI Backend Communication (Step 6F)

### 10.1 Communication Architecture

The NEX platform strictly enforces the following inter-service communication path:

```
Frontend / CLI  ──(HTTP/TLS)──>  Nginx Reverse Proxy  ──(Internal)──>  Django Backend  ──(Internal)──>  FastAPI Runtime
(Public Users)                    (Port 8080)                           (Port 8000)                      (Port 8001)
```

1. **Django as API Gateway:** Django remains the authoritative public boundary responsible for user authentication, organizations, repository ownership, permissions, and business models.
2. **FastAPI as Internal Execution Engine:** FastAPI is an isolated runtime reachable strictly within the Docker `internal` network. It has no published host ports and cannot be reached directly by external clients.
3. **Dedicated Internal Client:** All communication from Django to FastAPI must route through [`AgentRuntimeClient`](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/backend/apps/api/runtime_client.py). Django views and domain logic never execute ad-hoc HTTP requests.

### 10.2 Service Authentication & Key Rotation

- **Mutual Service Secret:** Inter-service requests carry `X-Internal-Service-Key` (or `Authorization: Bearer <secret>`).
- **Constant-Time Verification:** [`InternalServiceAuthMiddleware`](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/core/auth.py) uses `secrets.compare_digest` to prevent timing attacks.
- **Zero-Downtime Key Rotation:** Both Django and FastAPI support `INTERNAL_SERVICE_SECRET` (primary) and `INTERNAL_SERVICE_SECRET_FALLBACK` (secondary). Operational rotation steps:
  1. Generate new 32+ character random hex secret `NEW_SECRET`.
  2. Set `INTERNAL_SERVICE_SECRET_FALLBACK` to the current active secret across both services.
  3. Set `INTERNAL_SERVICE_SECRET` to `NEW_SECRET` across both services.
  4. Deploy both services. FastAPI accepts both primary and fallback keys.
  5. Once all Django workers are upgraded, clear `INTERNAL_SERVICE_SECRET_FALLBACK`.
- **Exempt Routes:** Container health probes (`/health`, `/health/live`) are exempt from service key requirements.

### 10.3 Dynamic Streaming Request Body Size Enforcement

- **ASGI-Level Protection:** [`RequestBodyLimitMiddleware`](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/apps/agent-runtime/app/core/middleware.py) enforces body size limits on both:
  1. **Stated Content-Length:** Rejects requests with `Content-Length > max_bytes` immediately without buffering.
  2. **Streaming / Chunked Bodies:** Dynamically accumulates byte counts across streamed chunks (`request.stream()`). If received bytes exceed `max_bytes` (10 MB default), stream reading is aborted immediately and HTTP 413 `PAYLOAD_TOO_LARGE` is returned.
  3. **Malformed Headers:** Non-integer `Content-Length` headers return HTTP 400 `BAD_REQUEST`.

### 10.4 Resilient Client Policies & SSRF Defense

- **Explicit Timeout Matrix:**
  - Connect Timeout: 3.0s
  - Read Timeout: 15.0s
  - Write Timeout: 10.0s
  - Pool Timeout: 5.0s
- **Idempotent Retry Policy:**
  - Idempotent methods (`GET`, `HEAD`) retry exactly once on transient `ConnectError` with backoff (0.1s).
  - Non-idempotent methods (`POST`, `PUT`, `DELETE`) NEVER retry automatically, preventing accidental duplicate task triggers or race conditions.
- **SSRF & Traversal Protection:** Request paths are validated before dispatch; paths missing `/`, containing scheme specifiers (`://`), protocol-relative URLs (`//`), or directory traversal (`..`) are rejected immediately with `ValueError`.
- **Correlation Propagation:** Outgoing requests automatically inject `X-Correlation-Id: get_correlation_id()`, enabling unified tracing across Django and FastAPI structured JSON logs.
- **Domain Exception Normalization:** Downstream outages map to `AgentRuntimeUnavailableError`, timeouts map to `AgentRuntimeTimeoutError`, and auth rejections map to `AgentRuntimeAuthenticationError`.

---

## 11. React Web Foundation Architecture (Step 8)

### 11.1 Language & Framework Contract

The frontend application in `frontend/` establishes the visual management and control center for NEX:
- **Strict JavaScript ES Modules:** Pure JavaScript (`.js` and `.jsx`). TypeScript is strictly prohibited (`tsconfig.json` and `@types/*` excluded).
- **Core Framework:** React 18+ bootstrapped with Vite 6.
- **Styling Engine:** Tailwind CSS with custom theme extension for Cyber Brutalist tokens.
- **State Management:** Redux Toolkit (`@reduxjs/toolkit` and `react-redux`) for global UI and application state.
- **Routing:** React Router DOM v6 with nested layout outlets and error boundary traps.
- **Form System:** React Hook Form with Zod resolvers.

### 11.2 Cyber Brutalist Visual Identity & Tokens

The design system implements a high-contrast Cyber Brutalist visual language:
- **Color Tokens:**
  - Background Primary: `#09090F` (`--color-bg-primary`)
  - Secondary Background: `#12121C` (`--color-bg-secondary`)
  - Elevated Surface: `#191927` (`--color-surface-elevated`)
  - Primary Accent: `#8B5CF6` (`--color-accent-primary`)
  - Secondary Accent (Cyan): `#00D9FF` (`--color-accent-secondary`)
  - Highlight Accent: `#C4B5FD` (`--color-accent-highlight`)
  - Primary Text: `#F5F3FF` (`--color-text-primary`)
  - Secondary Text: `#A1A1B5` (`--color-text-secondary`)
  - Structural Border: `#303044` (`--color-border`)
  - Status Indicators: Success (`#22C55E`), Warning (`#F59E0B`), Danger (`#EF4444`)
- **Typography Matrix:**
  - Display / Actions / Headings: `Space Grotesk`
  - Body Text / Forms: `Inter`
  - Technical Data / Code / Metrics: `IBM Plex Mono`
- **Brutalist Shadows & Borders:**
  - Sharp corners (`rounded-sm` / `rounded-none`), crisp 1.5px structural borders, and offset hard drop shadows (`shadow-brutal-accent`, `shadow-brutal-cyan`, `shadow-brutal`).

### 11.3 Modern Web Standards & Dialog Containment

- **Native `<dialog>` Implementation:** [Modal.jsx](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/frontend/src/components/ui/Modal.jsx) uses HTML5 native `<dialog>` with `showModal()`, `close()`, native Escape key cancellation, and backdrop click light-dismiss.
- **Overscroll Containment:** `dialog:modal` and `dialog::backdrop` use `overscroll-behavior: contain` in [index.css](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/frontend/src/styles/index.css) to stop background scroll leakage without locking `html`/`body` overflow.

### 11.4 API Client & Django Error Envelope Normalization

- **Axios HTTP Client:** [api.js](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/frontend/src/services/api.js) configures a 15-second default timeout, JSON request/response headers, and automated UUIDv4 correlation ID injection (`X-Correlation-Id`).
- **Normalized Error Envelope:** [errorHandler.js](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/frontend/src/services/errorHandler.js) transforms Django backend error envelopes (`{ error: { code, message, detail } }`), network disconnects, timeouts, and HTTP status codes into a predictable structure: `{ code, message, detail, status, isNetworkError, isTimeout }`.

### 11.5 Component & Layout Foundation

- **Cyber Brutalist UI Kit:** `Button`, `Input`, `Textarea`, `Select`, `Checkbox`, `Badge`, `Modal`, `ConfirmDialog`, `Tooltip`, `Dropdown`, `Tabs`, `Table`, `Skeleton`.
- **Feedback & Boundaries:** `ErrorBoundary` (with crash diagnosis and retry action), `LoadingSpinner`, `EmptyState`, `ErrorState`, `ToastContainer` / `ToastItem`, `Alert`.
- **Layout Shells:** `AppLayout` (with collapsible sidebar, breadcrumb, mobile drawer, and status header), `PublicLayout`, `AuthLayout`.
- **Page Views:** `DashboardPage` (system control dashboard and UI kit showcase), `ProjectsPage`, `RunsPage`, `ApprovalsPage`, `HistoryPage`, `SettingsPage`, `NotFoundPage`.

---

## 12. Python Command-Line Interface (CLI) Foundation (Step 9)

### 12.1 Command-First Design & Architecture

The NEX CLI is a production-grade developer control center built in Python 3.12+ using **Typer**, **Rich**, **HTTPX**, and **Pydantic**. Packaged standardly via `pyproject.toml` (`[project.scripts] nex = "nex.main:app"`), it exposes a command-first terminal interface adhering to the core philosophy:

$$\text{Understand} \longrightarrow \text{Plan} \longrightarrow \text{Build} \longrightarrow \text{Verify} \longrightarrow \text{Ship}$$

Key architectural features:
- **Argument Hoisting (`NexTyper`):** Automatically normalizes global options (`--json`, `--verbose`, `--yes`, `--no-color`, `--path`) regardless of whether placed before or after subcommands (e.g. `nex inspect --json` vs `nex --json inspect`).
- **Eager Version Callback:** Fast `--version` / `-V` handling with dual support for rich Cyber Brutalist branding or machine-readable JSON.
- **Dual Presentation Layers:** Pure Cyber Brutalist terminal formatting via Rich (`TerminalOutput`) and machine-readable JSON output on `stdout` (`print_json_success`, `print_json_error`) with diagnostics strictly isolated to `stderr`.

### 12.2 Command Catalog

| Command | Signature | Risk Level | Description |
|---|---|---|---|
| `nex init` | `nex init [-n name] [-f]` | `MEDIUM` | Scaffolds `.nex/config.toml` project configuration; prompts on overwrite unless `--force`. |
| `nex inspect` | `nex inspect [-s]` | `LOW` | Inspects working tree, active branch, languages, manifests, and file count without modifying files. |
| `nex review` | `nex review [-s/--staged]` | `LOW` | Inspects staged or working tree diffs and prepares review payloads for the agent review engine. |
| `nex fix` | `nex fix <issue> [-d/--dry-run]` | `HIGH` | Analyzes issues and prepares patch plans. Enforces interactive approval; `--yes` is forbidden. |
| `nex test` | `nex test [-l/--local] [-t target]` | `HIGH` (local) | Verifies test suites using hybrid execution policy (isolated sandbox default; local requires consent). |
| `nex security` | `nex security [-s/--strict]` | `LOW` | Scans workspace for exposed secrets (`.env*`, `*.pem`, `*.key`, `id_rsa*`) and loose permissions. |
| `nex pr` | `nex pr [-t title] [-b body] [-d]` | `CRITICAL` | Prepares and publishes pull requests. Enforces strict interactive consent; `--yes` is forbidden. |
| `nex config` | `nex config [show/path/get/set]` | `LOW`/`MEDIUM` | Inspects and safely mutates project or user configuration with recursive secret masking. |
| `nex runs` | `nex runs [list/get <id>]` | `LOW` | Queries historical agent runs and execution logs from the Django backend API gateway. |

### 12.3 Developer Approval Policy & Safety Controls

- **Four Risk Tiers:** `RiskLevel.LOW`, `RiskLevel.MEDIUM`, `RiskLevel.HIGH`, and `RiskLevel.CRITICAL`.
- **Strict `--yes` Restrictions:** The `--yes` flag is **strictly forbidden** from bypassing developer consent on `HIGH` (code modifications, test execution) and `CRITICAL` (git push, PR creation) risk operations. Passing `--yes` immediately raises `NexPolicyViolationError` (Exit code 7).
- **Non-Interactive Terminal Defense:** Interactive prompts check `sys.stdin.isatty()`. In automated CI/CD or non-TTY environments without dry-run, operations safely halt with `NexApprovalRequiredError` (Exit code 6).
- **Hybrid Execution Policy:** Untrusted or AI-generated commands are barred from local host execution by `ExecutionPolicy` and must be routed to isolated containerized sandboxes. Dangerous shell strings (`rm -rf`, `sudo`, `chmod`, `curl | sh`) are blocked locally.

### 12.4 POSIX Exit Code Contract

All CLI operations terminate with predictable, standardized POSIX exit codes:

| Exit Code | Name | Meaning |
|---|---|---|
| `0` | `SUCCESS` | Operation completed successfully |
| `1` | `GENERAL_ERROR` | Unhandled failure or unexpected error |
| `2` | `INVALID_INPUT` | Invalid user arguments, unknown flags, or malformed input |
| `3` | `CONFIG_ERROR` | Missing configuration, invalid TOML, or schema violation |
| `4` | `AUTH_ERROR` | Authentication failed, invalid API key, or unauthorized |
| `5` | `BACKEND_UNAVAILABLE` | Backend unreachable, connection timeout, or gateway down |
| `6` | `APPROVAL_REQUIRED` | Action requires interactive consent or was rejected |
| `7` | `POLICY_VIOLATION` | Safety boundary violation, directory traversal, or disallowed `--yes` bypass |
| `8` | `VERIFICATION_FAILED` | Test suite execution or verification check failure |

### 12.5 Layered Configuration & Secret Redaction

Configuration is parsed and merged across 5 distinct layers in strict precedence:
1. Explicit CLI options & flags
2. Environment variables (`NEX_API_URL`, `NEX_DEFAULT_MODEL`, `NEX_VERBOSE`, `NEX_REQUIRE_APPROVAL`)
3. Project configuration (`<repo>/.nex/config.toml` or `nex.toml`)
4. User global configuration (`~/.nex/config.toml`)
5. Default schema values (`NexConfig` Pydantic model)

- **Recursive Secret Masking:** `redact_secrets()` masks all keys containing `api_key`, `secret`, `token`, `password`, `credential`, or `private_key` (e.g. `***7890`) before rendering to terminal or JSON output.
- **Secure File Permissions:** Configuration files are written with owner-only permissions (`0o600`) and recursive `None`-stripping to ensure clean TOML serialization.

### 12.6 Django API Gateway Client & Boundary

- **Synchronous HTTP Client:** [NexDjangoClient](file:///Users/himanshukumar/Developer/GenAi%20Projects/nex%20-%20ai%20software%20engineer/cli/nex/client/django.py) communicates strictly with the Django public API gateway (`http://localhost:8080/api/v1` or `http://localhost:8000/api/v1`). It never bypasses the gateway to call internal FastAPI ports (`8001`).
- **Health Probe Host Routing:** Probes targeting `/health/` automatically strip `/api/v1` to hit the infrastructure liveness endpoint at root level.
- **Explicit Timeout Matrix:** 5.0s connect timeout, 15.0s read timeout, 10.0s write timeout, 5.0s pool timeout.
- **Idempotent Retry Policy:** GET and HEAD requests automatically retry up to `retry_attempts` on transient connection disconnects. Non-idempotent methods (POST, PUT, DELETE, PATCH) never retry automatically.
- **Correlation ID Tracking:** Every request automatically injects an `X-Correlation-Id` header for cross-service observability.

### 12.7 Local Repository Discovery & Path Traversal Defense

- **Safe Path Resolution:** `resolve_within_repository()` verifies that all target paths resolve strictly within the repository workspace boundary, rejecting `../` directory traversal attempts with `NexPolicyViolationError`.
- **Sensitive File Exclusion:** File scanners (`collect_repository_summary`, `scan_sensitive_files`) filter out `.git`, `.venv`, and `node_modules`, and flag patterns matching credentials, private keys, or `.env*` files.

---

## 13. Comprehensive Verification Results (Steps 4, 5A, 6A, 6F, 8 & 9)

All checks directly verified against running containers and test suites:

| # | Check | Target | Execution Method | Result | Notes |
|---|---|---|---|---|---|
| 1 | Development Compose Config | `docker-compose.yml` | `docker compose config --quiet` | **PASSED** | Valid syntax with internal/egress networks |
| 2 | Production Compose Config | `docker-compose.prod.yml` | `docker compose -f ... config` | **PASSED** | Strictly enforces required secrets (`REDIS_PASSWORD`, `INTERNAL_SERVICE_SECRET`) |
| 3 | Application Image Build | `backend`, `agent-runtime` | `docker compose build` | **PASSED** | Multi-stage Dockerfiles + pinned dependencies (`httpx`, `redis`) |
| 4 | Service Startup | 5 Services | `docker compose up -d` | **PASSED** | All 5 services running |
| 5 | Container Health Checks | All 5 containers | `docker compose ps` | **PASSED** | All 5 containers report `(healthy)` |
| 6 | Nginx → Django Communication | Nginx Port 8080 | `curl http://localhost:8080/health/` | **PASSED** | HTTP 200 `{"status": "ok"}` |
| 7 | Internal Agent-Runtime Probe | Agent Runtime Port 8001 | `docker compose exec backend urllib.request` | **PASSED** | HTTP 200 `{"status": "ok"}` |
| 8 | Unpublished Database Ports | Ports 5432 & 6379 | `docker inspect --format '{{json .NetworkSettings.Ports}}'` | **PASSED** | Both ports `null` (no host binding) |
| 9 | DB External Network Isolation| Postgres & Redis | Outbound socket test to external IP | **PASSED** | `Network is unreachable` |
| 10| Agent-Runtime Outbound Access| Agent-Runtime | Outbound HTTPS request via `egress` network | **PASSED** | Outbound access enabled on egress network |
| 11| Production Settings Rejection | `production.py` & prod Compose | Run with missing/insecure secrets | **PASSED** | Rejects missing secrets at configuration/startup |
| 12| Redis Password Hardening | Redis Service | Inspect config template vs compose args | **PARTIAL** | Health check uses `REDISCLI_AUTH`; template provided |
| 13| Container Hardening & Non-Root| Backend & Agent-Runtime | `docker compose exec ... id` | **PASSED** | Both run as `uid=1001(nex)` |
| 14| Query String Log Exclusion | Nginx Access Log | Request with sensitive query tokens | **PASSED** | URI query parameters omitted from logs |
| 15| Django Backend Automated Tests| `apps` test suite (106 tests)| `manage.py test apps` | **PASSED** | **106/106 tests passed** (10 core + 85 api + 11 runtime_client) |
| 16| Live Redis Rate Limiter | `LoginRateThrottle` | 12 sequential requests via live Redis | **PASSED** | 10 allowed, 11th/12th blocked (HTTP 429) |
| 17| Correlation ID In Header | Nginx → Django | `curl -sI http://localhost:8080/health/` | **PASSED** | Response contains `X-Correlation-Id: <uuid4>` |
| 18| Correlation ID Sanitization | Request with invalid header | Send `X-Correlation-Id: invalid-payload` | **PASSED** | Malformed header replaced with clean UUID4 |
| 19| ContextVar Logging | View/Service log tracing | `test_middleware.py` | **PASSED** | Logs automatically inherit request correlation ID |
| 20| Centralized Error Envelope | DRF Exception Handler | `test_exceptions.py` (11 tests) | **PASSED** | Normalized `error`, `message`, `detail` envelope |
| 21| 10-Category Failure Policy | Rate limit outage suite | `test_throttling.py` (outage tests) | **PASSED** | Sensitive endpoints fail closed; general traffic fails open |
| 22| Anti-Spoofing IP Resolution | XFF extraction (`-num_proxies`) | `test_throttling.py` (proxy suite) | **PASSED** | Correctly resolves real client IP; discards spoofed values |
| 23| IPv4 & IPv6 Normalization | IP Resolution | `test_throttling.py` (normalization suite) | **PASSED** | Port stripping + compressed IPv6 canonicalized |
| 24| Keyset Cursor Determinism | Duplicate timestamps test | `NexCursorPagination` (`-created_at`, `-id`) | **PASSED** | Zero duplicate/omitted records across pages |
| 25| Production Secret Validation | `production.py` | Missing/insecure `RATE_LIMIT_HMAC_SECRET` | **PASSED** | Aborts startup with `FATAL` error |
| 26| Agent-Runtime Unit Test Suite| `agent-runtime` (34 tests) | `docker compose exec agent-runtime pytest` | **PASSED** | **34/34 tests passed** (0 warnings, 0.15s) |
| 27| Service Auth: Valid Secret | FastAPI internal auth | `test_service_auth.py` | **PASSED** | HTTP 200 on valid primary secret |
| 28| Service Auth: Missing Secret | FastAPI internal auth | `test_service_auth.py` | **PASSED** | HTTP 401 UNAUTHORIZED on missing credentials |
| 29| Service Auth: Invalid Secret | FastAPI internal auth | `test_service_auth.py` | **PASSED** | HTTP 401 UNAUTHORIZED on invalid secret |
| 30| Service Auth: Fallback Rotation | FastAPI internal auth | `test_service_auth.py` | **PASSED** | HTTP 200 on fallback rotation key |
| 31| Service Auth: Bearer Header | FastAPI internal auth | `test_service_auth.py` | **PASSED** | HTTP 200 on `Authorization: Bearer <secret>` |
| 32| Streaming Body Limit (413) | Chunked transfer without header | `test_body_limit.py` | **PASSED** | HTTP 413 `PAYLOAD_TOO_LARGE` when streamed bytes > 1MB |
| 33| Streaming Body Within Limit | Chunked transfer within bound | `test_body_limit.py` | **PASSED** | HTTP 200 when chunked bytes within limit |
| 34| Malformed Content-Length | Invalid header format | `test_body_limit.py` | **PASSED** | HTTP 400 `BAD_REQUEST` |
| 35| Django Client SSRF Defense | Path traversal & absolute URLs | `test_runtime_client.py` | **PASSED** | Rejects `http://...` and `..` paths with `ValueError` |
| 36| Django Client Safe Retries | Network drop on GET vs POST | `test_runtime_client.py` | **PASSED** | GET retries once; POST strictly fails without retry |
| 37| Django Client Correlation Tracing| ContextVar propagation | `test_runtime_client.py` | **PASSED** | Attaches active `X-Correlation-Id` to request headers |
| 38| Live Container Round-Trip | Django → FastAPI client | Live container execution script | **PASSED** | `ping`, `get_status`, and `verify_task` succeeded; invalid auth rejected |
| 39| Live Inter-Service Log Tracing| Agent-Runtime structured logs | `docker compose logs agent-runtime` | **PASSED** | Log record tagged with Django's `live-e2e-trace-id-777` |
| 40| React Frontend Unit Tests | `frontend/tests/` (83 tests) | `npm --prefix frontend test` | **PASSED** | **83/83 tests passed** (16 test files, 2.95s) |
| 41| React Production Build | `frontend/dist/` assets | `npm --prefix frontend run build` | **PASSED** | Built production bundle in 1.84s (zero errors) |
| 42| Strict JavaScript Verification| `frontend/` source tree | `find frontend -name "*.ts" -o -name "*.tsx"` | **PASSED** | Zero TypeScript files or configs present |
| 43| Native Dialog Accessibility | `Modal.jsx` in JSDOM | `tests/Modal.test.jsx` | **PASSED** | Native showModal, backdrop dismiss & escape trap |
| 44| Error Envelope Normalization | `errorHandler.js` | `tests/errorHandler.test.js` | **PASSED** | Correctly maps Django envelope & network failures |
| 45| UI State Management | `uiSlice.js` | `tests/uiSlice.test.js` | **PASSED** | Sidebar, drawer, notice & toast reducers verified |
| 46| UI Component Functionality | `Button.jsx`, `AppLayout.jsx` | `tests/Button.test.jsx`, `AppLayout.test.jsx` | **PASSED** | Variant styling, drawer toggle, and loading states |
| 47| Frontend Dockerfile Multi-Stage| `infrastructure/docker/frontend/` | `docker build` (deps, dev, builder, prod) | **PASSED** | Verified all 4 stages build cleanly with layer caching |
| 48| Frontend Dev Container (HMR)  | `nex-frontend:dev` | `docker compose up -d frontend` | **PASSED** | Vite HMR server on port 3000, unprivileged `uid=1000(node)` |
| 49| Frontend Prod Container (SPA) | `nex-frontend:prod` | `docker run -p 3001:80 nex-frontend:prod` | **PASSED** | Hardened Nginx 1.28 (22.1 MB), unprivileged `uid=101(nginx)` |
| 50| Frontend Container Healthchecks| `nex-frontend` | `docker inspect --format '{{.State.Health.Status}}'` | **PASSED** | Dev `/` and Prod `/health` return HTTP 200 `{"status":"ok"}` |
| 51| Frontend Compose Integration  | `docker-compose.yml` & prod | `docker compose config --quiet` | **PASSED** | Valid syntax, volume caching, security opts & health checks |
| 52| 6-Service Docker Stack Health | All 6 services | `docker compose ps` | **PASSED** | All 6 services report `(healthy)` |
| 53| CLI Entry Point & Help Screen | `nex --help` | `nex --help` | **PASSED** | Displays Cyber Brutalist commands and global options |
| 54| CLI Version & JSON Formatting | `nex --version --json` | `nex --version --json` | **PASSED** | Emits machine-readable JSON envelope on stdout |
| 55| High-Risk Approval Enforcement | `nex fix` with `--yes` | `nex fix "Bug" --yes` | **PASSED** | Enforces Exit code 7 (`POLICY_VIOLATION`); blocks `--yes` |
| 56| Critical-Risk PR Approval     | `nex pr` with `--yes` | `nex pr --yes` | **PASSED** | Enforces Exit code 7 (`POLICY_VIOLATION`); blocks `--yes` |
| 57| Sensitive File & Secret Audit | `nex security` | `nex security` | **PASSED** | Identifies `.env*`, keys, and loose permissions |
| 58| Safe Config Mutation & Masking| `nex config show/get/set` | `nex config get/set` | **PASSED** | Redacts sensitive secrets; enforces 0o600 permissions |
| 59| CLI Code Quality & Typing     | `ruff`, `mypy` | `ruff check/format`, `mypy cli/` | **PASSED** | 0 lint errors, 37 formatted files, 0 typing issues |
| 60| Django Backend Test Suite     | `apps/backend/` (375 tests) | `python manage.py test` | **PASSED** | **375/375 tests passed** (incl. 30 `apps.mcp` host-env/GitHub/config/prod/RBAC/API tests) |
| 61| Agent Runtime Pytest Suite    | `apps/agent-runtime/` (226 tests) | `pytest`        | **PASSED** | **224 passed, 2 skipped** (external opt-in OpenAI live skipped; incl. 53 MCP/config tests) |
| 62| React Frontend Test Suite     | `frontend/tests/` (167 tests)| `npm --prefix frontend test` | **PASSED** | **167/167 tests passed** (30 test files, pure JS/JSX) |
| 63| Python CLI Test Suite         | `cli/tests/` (191 tests)     | `./.venv/bin/pytest cli/tests/` | **PASSED** | **191/191 tests passed** (20 test files; repaired `.venv` wrapper paths) |
| 64| Combined Platform Test Suite  | All layers (959 defined)     | Full verification suite | **PASSED** | **957 verified tests passing, 2 skipped** (0 failures) |
| 65| CLI & Runtime Type Safety     | `cli/` (58 files), `app/mcp/` | `mypy cli/` & scoped MCP check | **PASSED (Scoped)** | `./.venv/bin/mypy cli/`: **0 errors** (58 files, fixed `nex.core.git` import); scoped MCP runtime: **0 errors** (11 files; pre-existing repo-wide `Duplicate module named "tests"` in `mypy apps cli tests` and untouched non-MCP `no-any-return` documented) |
| 66| Linter & Code Style (Ruff)    | `apps/backend/config`, `apps.mcp`, `cli/`, `app/mcp/`, `app/tools/` | `ruff check` | **PASSED (Scoped)** | Clean (`0 errors`) across `apps/backend/config/`, `apps/backend/apps/mcp/`, `cli/`, `apps/agent-runtime/app/mcp/`, and `apps/agent-runtime/app/tools/` (pre-existing Phase 1-7 repo-wide style items tracked separately) |
| 67| React Production Build        | `frontend/` (Vite SPA)       | `npm run build`         | **PASSED** | Clean production bundle generated via `vite build` |
| 68| Live MCP & Security Checks    | Postgres, Nginx, Backend, Runtime | Live integration probes | **PASSED** | Nginx HTTP 403 on `/api/v1/internal/mcp/*`, unauth `/api/v1/mcp/servers/` HTTP 401, live Django <-> FastAPI bridge `/api/v1/internal/mcp/status/` HTTP 200 |
| 69| Env Forwarding, Secrets & Compose | `docker-compose*.yml`, `production.py`, `.env` | Config & container verification | **PASSED** | `RATE_LIMIT_HMAC_SECRET`/`CORS_ALLOWED_ORIGINS`/`NUM_PROXIES`/`RATE_LIMIT_FAIL_OPEN`/`POSTGRES_PASSWORD` & mandatory Fernet key enforced in `docker-compose.prod.yml`; LLM/checkpointer keys removed from `backend`; bare-hostname `DJANGO_ALLOWED_HOSTS` enforced; `.env` cleaned; recreated dev containers synced |

---

## 14. Phase Completion & Remaining Production Checklist

With **Step 16 (MCP Tool System)** implemented and audited (see [docs/MCP_TOOL_SYSTEM.md](docs/MCP_TOOL_SYSTEM.md) for adapter readiness and remaining pre-production hardening items):
- **Phase 1**: Django AgentRun Management & Lifecycle Persistence
- **Phase 2**: FastAPI Execution Coordinator & Distributed Claims
- **Phase 3**: LangGraph Workflow Engine & Checkpointing
- **Phase 4**: `nex inspect` Codebase Intelligence Workflow
- **Phase 5**: Events, Streaming & Observability Infrastructure
- **Phase 6**: CLI and Frontend Agent Execution Integration
- **Phase 7**: React Runs Dashboard & Report Viewers
- **Phase 8**: Production Hardening, Security Audits & Scale Limits
- **Step 13**: Production-Grade LangGraph Foundation (Centralized OpenAI, State Safety, Human Approval Gate)
- **Step 14**: Repository Intelligence (pgvector, AST Parsers, Dependency Cycles, Blast Radius, CLI `nex repo`, React Intelligence Tab)
- **Step 15**: RAG & pgvector Hybrid Retrieval (pgvector CosineDistance, PostgreSQL FTS GinIndex, Reciprocal Rank Fusion RRF k=60, Hardened Embeddings & Chunk Reuse/Backfill, LangGraph `retriever.py`, Internal Auth & Run Isolation)
- **Step 16**: MCP Tool System (Official `mcp==1.30.0` SDK Host/Client, Streamable HTTP + Admin STDIO + Internal Adapters, Dynamic Registry & Fingerprint Invalidations, Non-Plaintext Credentials, SSRF/RBAC Policy Engine, Single-Use Human Approvals, LangGraph `MCPToolExecutionNode`, CLI `nex mcp`, React `/mcp` Console)

### Production Deployment Checklist

1. **TLS Termination:** Place a TLS-terminating reverse proxy (Cloudflare, AWS ALB, GCP HTTPS LB) in front of Nginx to terminate SSL/TLS before traffic reaches Nginx on port 80.
2. **Secrets Provisioning:** Generate cryptographically secure values for `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `INTERNAL_SERVICE_SECRET`, `RATE_LIMIT_HMAC_SECRET`, and a canonical 32-byte Fernet key for `MCP_CREDENTIALS_ENCRYPTION_KEY`. Keep host `./secrets/mcp/` isolated from `./secrets/firebase-service-account.json` and `./secrets/github-app-private-key.pem` (mounted at `/run/secrets/mcp:ro` on `backend` only), and never commit `.env` to version control.
3. **mTLS for Multi-Host Inter-Service Communication:** In distributed multi-host deployments, mutual TLS (mTLS) with short-lived X.509 client certificates can supplement or supersede shared-secret authentication.
4. **Automated Event Pruning:** Schedule periodic pruning of completed/failed `AgentRunEvent` and checkpoint records according to organization retention policies (default: 90 days for runs, 30 days for checkpoints).
5. **pgvector Index Optimization:** Regularly monitor `RepositoryIndex` generations and run `VACUUM ANALYZE` on `CodeChunk` tables to maintain HNSW vector index recall accuracy and performance.

---

*Last updated: 2026-12-01 (Step 15 RAG & pgvector Hybrid Retrieval Complete)*
