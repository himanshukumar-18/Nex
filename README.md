# NEX

NEX is a proprietary, full-stack AI software engineering platform that helps developers understand, modify, test, review, and ship code through intelligent automation.

> **Project status: Step 16 MCP Tool System Hardened & Verified (Local Dev Synced; Production Infra Checklist Documented).** NEX operates as a **Model Context Protocol (MCP) Host & Client platform** built on top of Django, FastAPI, LangGraph, PostgreSQL + pgvector, Redis, Python CLI, and React. Capabilities implemented and tested include: official Python `mcp` client with Streamable HTTP, admin-only controlled STDIO, and in-memory internal adapters; SSRF protection, secret-ref isolation (`secret_file` under isolated `/run/secrets/mcp:ro`, auto-refreshing GitHub App installation tokens, mandatory production Fernet encryption, admin-gated `MCP_ALLOWED_ENV_VARS=[]` with platform-secret blocklist); dynamic schema-validated tool registry with SHA-256 fingerprint tamper invalidation; centralized policy engine enforcing RBAC, per-`(user, repository, run)` isolation, UUID-scoped read-only workspaces (`/workspaces:ro`), per-run budgets, loop guards, and single-use human approvals; LangGraph `StructuredTool` & `MCPToolExecutionNode` pause/resume bridge (read-only evidence active in `InspectWorkflow`; interactive approval loop verified in graph tests); built-in adapters (`github` & `filesystem` repository-isolated; `browser` opt-in allowlisted; `database` & `docker` disabled by default); Django `/api/v1/mcp/*` & internal `/api/v1/internal/mcp/*` APIs; CLI `nex mcp`; and React `/mcp` governance UI plus `ApprovalsPage` & `RunDetailPage` approval controls. See [docs/MCP_TOOL_SYSTEM.md](docs/MCP_TOOL_SYSTEM.md) for current readiness and operational boundaries.

---

## Product Philosophy

- **Agentic by design** — AI is a first-class participant in the engineering workflow, not an add-on.
- **Developer-first** — Accessible through a web interface and a purpose-built CLI.
- **Security from day one** — Secrets management, container hardening, query timeouts, and network segmentation enforced from the start.
- **Production parity** — Development environment mirrors production via Docker from day one.
- **No unnecessary abstractions** — Code stays clean, readable, and maintainable.

---

## Technology Stack

| Layer | Technology | Version |
|---|---|---|
| Backend API | Django + Django REST Framework | 5.2.3 / 3.16.0 |
| AI Agent Runtime | FastAPI + uvicorn | 0.115.14 / 0.34.3 |
| Agent Orchestration | LangGraph + Checkpoint Postgres | 0.3.34 / 2.0.19 |
| LLM Boundary | LangChain Core / Providers | 0.3.77 (OpenAI/Anthropic/Mock) |
| Web Frontend | React 18 + Vite 6 + Tailwind CSS | 18.3.1 / 6.2.0 |
| Frontend State | Redux Toolkit | 2.6.0 |
| CLI | Python | ≥ 3.12 |
| Primary Database | PostgreSQL + pgvector | pg17 (vector 0.8.7) |
| Cache / Queue | Redis | 7.4.4-alpine |
| Reverse Proxy | Nginx | 1.28.0-alpine |
| Containerisation | Docker + Docker Compose | v29 / v5.5.1 |

---

## Architecture

```
  Browser / CLI  →  (TLS LB)  →  Nginx :8080 (dev) / :80 (prod)
                                          │
                                   Django Backend :8000
                                   (internal network only)
                                          │
                             ┌────────────┤
                             │            │
                      PostgreSQL 17    Redis
                      + pgvector       (internal)
                      (internal)

  Agent Runtime :8001  ←──── Django (internal)
  (internal + egress)  ──────────────────────────→  AI Providers (internet)
```

- **Nginx** is the sole public entry point. Agent-runtime is not proxied publicly.
- **`internal: true`** network keeps PostgreSQL and Redis isolated with zero internet access.
- **`egress`** network provides agent-runtime with outbound internet for AI provider calls.
- **FastAPI Agent Runtime (Step 6A, Phase 2 & Phase 3)**: Dedicated internal AI execution runtime with async lifespan connection pooling (Redis DB 1, backend HTTP client, and PostgreSQL checkpoint connection), centralized error envelopes, `X-Correlation-Id` tracking, dynamic streaming request size bounding (413), and decoupled `/health` (liveness) and `/health/ready` (readiness) probes.
- **Agent Run Management & Execution Coordination (Phase 1 & Phase 2)**: Authoritative lifecycle engine in Django (`apps.agent_runs`) connected to the FastAPI Agent Execution Coordinator (`apps.agent-runtime`). Persistent `AgentRun` and `AgentRunEvent` models, atomic Redis DB 1 distributed execution claims (`acquire_claim.lua`, `renew_claim.lua`, `release_claim.lua`), owner-token fencing, background lease renewals (15s), bounded timeouts, cooperative cancellation events, and mutual secret auth.
- **LangGraph Workflow Engine & `nex inspect` Intelligence Workflow (Phase 3 & Phase 4)**: Provider-independent intelligence execution runtime inside FastAPI (`apps.agent-runtime/app/agents/`). Features shared typed `AgentState` with append-only message reducers, stateless `NexGraphFactory` for compiling StateGraph pipelines, `BaseNode` interface with cooperative cancellation checks, async PostgreSQL checkpointing via `langgraph-checkpoint-postgres` (persisting to `langgraph_` tables in `nex` database), provider-independent `LLMProvider` boundary with `SecretStr` credentials, and `LangGraphWorkflow` adapter connecting graph execution directly into the coordinator lifecycle. Phase 4 powers the `nex inspect` workflow via a 12-node pipeline (`InspectWorkflow`), deterministic technology detection (`detect_technologies_from_context`), evidence verification, maintainability scoring, schema v1.0.0 validation (`InspectionReport`), and CLI integration with `--path`, `--dry-run`, and `--json`.
- **Events, Streaming & Observability Infrastructure (Phase 5)**: Real-time, durable event pipeline across PostgreSQL, Redis, FastAPI, Django, Nginx, CLI, and React. Monotonic sequential event numbering per run with `select_for_update()`, atomic event batch ingestion (`POST /api/v1/internal/agent-runs/{id}/events/`), Redis Pub/Sub broadcast on transaction commit (`on_commit`), unbuffered authenticated SSE streaming (`GET /api/v1/agent-runs/{id}/events/stream/`) with single-use tickets (`POST /api/v1/agent-runs/{id}/events/ticket/`), 15s keep-alive heartbeats, and client resumption via `Last-Event-ID`. FastAPI runtime callbacks record LLM usage metrics (prompt, completion, total tokens), node durations, and warnings. Real-time observability surfaced in both the CLI (`nex runs events <run-id> [-f]` and live stepper during `nex inspect`) and the React Web Dashboard (12-stage visual pipeline stepper, telemetry bar, and searchable real-time log viewer).
- **CLI and Frontend Agent Execution Integration (Phase 6)**: End-to-end integration across both developer entry points. The CLI supports rich run inspection (`nex runs list [--status/--command]`, `nex runs show <id>`, `nex runs cancel <id>`), while the web dashboard provides dedicated run detail navigation at `/runs/:runId`, embedding live execution observability (`RunObservabilityPanel`) and structured AI engineering inspection deliverables (`InspectionReportViewer`). Full cross-interface consistency ensures runs dispatched from the CLI are immediately viewable, monitorable, and cancellable in the browser, and vice versa.
- **Inter-Service Communication (Step 6F)**: Resilient communication between Django and FastAPI via dedicated `AgentRuntimeClient` (thread-safe connection pooling, explicit timeout matrix, safe idempotent GET retries, zero non-idempotent retries, SSRF defense) and constant-time mutual secret authentication (`InternalServiceAuthMiddleware` with zero-downtime key rotation).
- **Database Connection Management**: Persistent connections (`CONN_MAX_AGE=60`), connection health checks, and connection-level statement timeouts (`statement_timeout=30s`, `lock_timeout=10s`) prevent denial of service and runaway locks.
- **Abstract Base Models**: All future models inherit from `apps.core.models.BaseModel` (UUIDv4 primary keys and automated timestamp auditing).
- **Distributed Rate Limiting**: Redis-backed sliding-window counter using atomic Lua scripts (O(1) memory, privacy-masked client identifiers, configurable fail-open policy).
- **Centralized Exception Handling & Tracing**: All API errors conform to a unified JSON envelope (`error`, `message`, `detail`), and every request is tracked across workers with a UUID4 `X-Correlation-Id`.
- **Repository Intelligence & Hybrid RAG Retrieval (Step 14 & Step 15)**: AST/lexical parsing (`Python`, `JS/TS`, `Go`), dependency graph resolution with Tarjan cycle detection, persistent PostgreSQL + pgvector indexing (`RepositoryIndex`, `IndexedFile`, `CodeSymbol`, `CodeDependency`, `CodeChunk`), chunk-hash embedding reuse & backfill, pgvector cosine similarity + PostgreSQL FTS (`GinIndex`) fused via Reciprocal Rank Fusion (`RRF k=60`), explicit degradation reporting, and bounded `<untrusted_file_content>` RAG context injection into LangGraph `InspectWorkflow`.
- **Automated Test Coverage**: **957 verified tests passing across the stack (2 opt-in external OpenAI live tests skipped)** (375 Django backend + 224 FastAPI agent-runtime [2 skipped] + 191 Python CLI + 167 React frontend tests), plus live PostgreSQL pgvector HNSW/GIN + Nginx internal block + backend-runtime integration verified.

See [DIRECTORY.md](DIRECTORY.md) for detailed architecture, security decisions, and verification records.

---

## Prerequisites

- **Docker Engine** ≥ 26 (or Docker Desktop)
- **Docker Compose** ≥ 2.24
- **Python** ≥ 3.12 (for local dev tools only — not required to run the stack)

---

## Development Setup

### 1. Configure environment

```bash
cp .env.example .env
```

Set required development variables in `.env`:

```bash
DJANGO_SECRET_KEY=<generate: python -c "import secrets; print(secrets.token_urlsafe(50))">
POSTGRES_PASSWORD=<strong random password>
# DATABASE_URL is constructed automatically in development from POSTGRES_* vars
```

### 2. Build and start all services

```bash
docker compose up -d --build
```

### 3. Apply database migrations

```bash
docker compose exec backend python manage.py migrate
```

### 4. Verify service health and readiness

```bash
docker compose ps                               # all 6 services should report (healthy)
curl http://localhost:8080/health/              # Backend liveness probe   → {"status":"ok"}
curl http://localhost:8080/health/ready/        # Backend readiness probe  → {"status":"ready","database":"connected"}
curl http://localhost:8080/nginx-health         # Nginx proxy probe        → {"status":"ok"}
curl http://localhost:3000/                     # Frontend UI probe        → HTTP 200 (HTML)
```

---

## Frontend Development Commands

```bash
# Navigate to frontend directory
cd frontend

# Start Vite development server (port 3000, proxies /api to port 8080)
npm run dev

# Run Vitest automated component and unit test suite
npm test

# Run tests in watch mode
npm run test:watch

# Build production bundle to dist/
npm run build

# Preview production build locally
npm run preview
```

---

## Command-Line Interface (CLI) Commands

The `nex` executable is installed via standard Python packaging (`pyproject.toml`):

```bash
# View all available CLI commands and global options
./.venv/bin/nex --help

# Display CLI version (supports both terminal and machine-readable JSON)
./.venv/bin/nex --version
./.venv/bin/nex --version --json

# Initialize a project configuration (.nex/config.toml)
./.venv/bin/nex init

# Inspect local repository structure, detected languages, manifests, and Git status
./.venv/bin/nex inspect
./.venv/bin/nex inspect --json

# Review working tree or staged code changes
./.venv/bin/nex review
./.venv/bin/nex review --staged

# Plan targeted issue fixes with dry-run preview (HIGH risk requires interactive approval)
./.venv/bin/nex fix "Fix memory leak in auth middleware" --dry-run
./.venv/bin/nex fix "Fix memory leak in auth middleware"

# Run tests under hybrid sandbox execution policy
./.venv/bin/nex test
./.venv/bin/nex test --local

# Scan workspace for exposed credentials, private keys, and loose permissions
./.venv/bin/nex security
./.venv/bin/nex security --strict

# Prepare and submit pull requests (CRITICAL risk requires interactive approval)
./.venv/bin/nex pr --title "Fix authentication token issue" --draft

# Inspect and safely mutate configuration settings (secrets automatically masked)
./.venv/bin/nex config show
./.venv/bin/nex config path
./.venv/bin/nex config get general.default_model
./.venv/bin/nex config set general.default_model "gemini-2.0-flash"

# Local Git inspection and repository diagnostics (Step 11 Phase 1)
./.venv/bin/nex git status                       # Working tree status, merge/rebase state, staged/unstaged
./.venv/bin/nex git status --json                # Machine-readable JSON output
./.venv/bin/nex git branches                     # List local branches and tracking status
./.venv/bin/nex git branches -a                  # Include remote-tracking branches
./.venv/bin/nex git log -n 5                     # View recent commit history
./.venv/bin/nex git diff                         # Inspect unified diffs (sensitive files/tokens redacted)
./.venv/bin/nex git diff --staged                # Inspect staged changes only
./.venv/bin/nex git diff --stat                  # Summary of file additions/deletions
./.venv/bin/nex git remotes                      # Configured remote repository URLs
./.venv/bin/nex git inspect                      # Complete repository health audit and diagnostic

# Inspect historical agent execution runs from Django backend
./.venv/bin/nex runs list                             # List recent task runs
./.venv/bin/nex runs list --status running           # Filter runs by status
./.venv/bin/nex runs list --command inspect          # Filter runs by command
./.venv/bin/nex runs show <run-uuid>                 # Rich run detail with telemetry, events, and report
./.venv/bin/nex runs cancel <run-uuid>               # Cancel active or queued run
./.venv/bin/nex runs get <run-uuid>                  # Raw run attributes dump

# Live event streaming and real-time observability (Phase 5)
./.venv/bin/nex runs events <run-uuid>                 # List historical events for run
./.venv/bin/nex runs events <run-uuid> -f              # Follow / live stream events via SSE in real time
./.venv/bin/nex runs events <run-uuid> --after-seq 5   # Stream events starting after sequence #5
./.venv/bin/nex runs events <run-uuid> --limit 50      # Limit historical events retrieved

# Inspect and manage authorized GitHub App installations (Step 11 Phase 2)
./.venv/bin/nex auth github                      # Display connected GitHub account and installations
./.venv/bin/nex auth github --connect            # Initiate browser-based GitHub App authorization
./.venv/bin/nex auth github --json               # Machine-readable JSON output

# Discover, sync, and inspect GitHub repositories (Step 11 Phase 3)
./.venv/bin/nex repos list                       # List synchronized repositories (formatted table)
./.venv/bin/nex repos list --visibility private  # Filter by private or public repositories
./.venv/bin/nex repos list --search "core"       # Search repositories by name or description
./.venv/bin/nex repos list --json                # Machine-readable JSON repository list
./.venv/bin/nex repos sync                       # Trigger manual sync across active installations
./.venv/bin/nex repos show <owner/repo>          # Display repository details, clone URLs, and metadata

# Repository Intelligence & Hybrid RAG retrieval (Step 14 & Step 15)
./.venv/bin/nex repo index [--path PATH] [--reindex]               # Incremental AST, dependency & pgvector indexing
./.venv/bin/nex repo status [--path PATH] [--repo ID]              # Inspect index generation & vector coverage
./.venv/bin/nex repo search "<query>" [--mode hybrid|semantic|lexical] [--symbol-type KIND] [--dependencies]
./.venv/bin/nex repo symbols [--path PATH] [--name NAME] [--kind KIND]
./.venv/bin/nex repo deps [--path PATH] [--internal-only]          # Inspect module imports & cycle warnings
./.venv/bin/nex repo impact <file_or_symbol> [--depth 3]           # Compute downstream blast radius

# Safe Git operations with approval policy & stale-plan detection (Step 11 Phase 4)
./.venv/bin/nex git branch list                  # List local and remote branches
./.venv/bin/nex git branch create <name>         # Safely create branch with validation (--dry-run supported)
./.venv/bin/nex git branch switch <name>         # Safely switch branch (enforces clean working tree)
./.venv/bin/nex git stage <files...>             # Selectively stage files (blocks wildcards & sensitive files)
./.venv/bin/nex git unstage <files...>           # Selectively unstage files from Git index
./.venv/bin/nex git staged                       # Inspect staged metrics and redacted diff preview
./.venv/bin/nex git commit -m "<message>"        # Commit staged changes with preview & developer approval
./.venv/bin/nex git push [--remote] [--branch]   # Push approved branch via secure GIT_ASKPASS token helper

# Pull Request integration with preview fingerprinting & approval (Step 11 Phase 5)
./.venv/bin/nex pr [--base main] [--title "..."] # Preview & publish PR with CRITICAL-risk approval
./.venv/bin/nex pr --dry-run                     # Preview commit/file comparison without publishing
./.venv/bin/nex pr list [--state open|all]       # List repository pull requests with status badges
./.venv/bin/nex pr view <number> [--sync]        # Inspect PR details and sync live GitHub status

# Run CLI automated unit and integration test suite (191 tests)
./.venv/bin/pytest cli/tests/

# Run CLI linting and type checking
./.venv/bin/ruff check cli/
./.venv/bin/mypy cli/
```

---

## Database & Development Commands

```bash
# Apply database migrations
docker compose exec backend python manage.py migrate

# Inspect migration status
docker compose exec backend python manage.py showmigrations

# Create new migrations after model changes
docker compose exec backend python manage.py makemigrations

# Run test suite (10 automated tests for DB, vector math, and health checks)
docker compose exec backend python manage.py test apps.core

# Interactive PostgreSQL access (safe inside internal network)
docker compose exec postgres psql -U nex -d nex

# Interactive Redis access
docker compose exec redis redis-cli

# View service logs
docker compose logs -f backend
```

---

### GitHub App Configuration & Setup URL Reference

- **GitHub App Setup URL (Backend Callback)**: `http://localhost:8080/api/v1/repositories/github/callback/`
  - Configured in the GitHub App settings under **Setup URL** (redirect on install).
  - GitHub redirects here on both fresh installations and configuration updates (`github.com/settings/installations/<id>`).
  - Fresh installs are validated with single-use Redis cryptographic state tokens (anti-replay defense).
  - Updates from existing installations without state are safely reconciled for verified existing users (unbound installations are rejected with `UNVERIFIED_INSTALLATION`).
  - Note: **OAuth Callback URL** is **not required** for the installation-only flow because authorization relies on the GitHub App Setup URL and installation tokens.
- **Frontend Redirect Destination (`GITHUB_APP_CALLBACK_URL`)**: `http://localhost:3000/settings`
  - Once the backend processes the installation callback, it redirects the browser to this frontend URL with query parameters (`?github=connected` or `?github=connected&sync=failed`).
- **Webhook Endpoint**: `http://localhost:8080/api/v1/repositories/github/webhook/`
  - Receives installation, repository, and pull request lifecycle events.
  - Payloads are verified via constant-time HMAC-SHA256 against `GITHUB_WEBHOOK_SECRET`.
- **Private Key Configuration & Docker Mount**:
  - Store your 2048-bit RSA PEM key on the host at `./secrets/github-app-private-key.pem`.
  - The key is mounted read-only into the Django backend container at `/run/secrets/github-app-private-key.pem:ro`.
  - Configured via `GITHUB_APP_PRIVATE_KEY_PATH=/run/secrets/github-app-private-key.pem`.
  - The key is validated with strict cryptographic checks (rejecting SHA256 fingerprints, public keys, or non-PEM strings).
- **Required Minimum Permissions (Repository)**:
  - `Metadata`: Read-only (mandatory for all GitHub Apps)
  - `Contents`: Read and write (for repository inspection, file staging, branch creation, commit creation, and git push)
  - `Pull requests`: Read and write (for pull request creation, listing, inspection, and live sync)
- **Required Webhook Events**:
  - `Installation` (installation lifecycle: created, deleted, suspend)
  - `Installation target` / `Installation repositories` (repository access changes: added, removed)
  - `Repository` (repository lifecycle: created, deleted, archived, renamed)
  - `Pull request` (PR lifecycle: opened, closed, synchronized, edited)
- **Local Webhook Testing (HTTPS Tunnel)**:
  - GitHub webhooks require a publicly accessible HTTPS endpoint. For local development, establish an HTTPS tunnel:
    ```bash
    # Option A: ngrok
    ngrok http 8080

    # Option B: Cloudflare Tunnel
    cloudflared tunnel --url http://localhost:8080
    ```
  - In your GitHub App settings, set **Webhook URL** to:
    `https://<your-tunnel-subdomain>/api/v1/repositories/github/webhook/`
  - Set **Webhook secret** to match `GITHUB_WEBHOOK_SECRET` in `.env`.
- **Security Notice on Installation Linking**:
  - Insecure manual linking by Installation ID has been completely removed to prevent unauthorized installation hijacking. All installation bindings require verified cryptographic state tokens or Setup URL owner verification.
- **Frontend Development Proxy**:
  - In `frontend/vite.config.js`, both `/api` and `/health` are proxied to `http://localhost:8080`.

### MCP Tool System Configuration & Security Hardening (Step 16)

- **Compose Forwarding & Least-Privilege Ownership**: Both `docker-compose.yml` and `docker-compose.prod.yml` forward runtime MCP execution budgets (`MCP_MAX_*`, `MCP_BROWSER_ALLOWED_DOMAINS`, `NEX_WORKSPACE_ROOT`) and LLM/checkpointer credentials (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `CHECKPOINT_DATABASE_URL`, `LLM_PROVIDER`) strictly to `agent-runtime`, while forwarding rate-limiter/CORS/host security settings (`RATE_LIMIT_HMAC_SECRET`, `RATE_LIMIT_FAIL_OPEN`, `NUM_PROXIES`, `DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`) and MCP governance/secret variables (`MCP_APPROVAL_TTL_SECONDS`, `MCP_SECRETS_DIR`, `MCP_CREDENTIALS_ENCRYPTION_KEY`, `MCP_ALLOWED_ENV_VARS`) to `backend` (and keeping shared policy flags synchronized).
- **Production Startup Gates (`production.py`)**: Refuses startup if `DJANGO_SECRET_KEY` (< 50 chars/placeholder), `RATE_LIMIT_HMAC_SECRET` (< 32 chars/placeholder), `INTERNAL_SERVICE_SECRET` (< 32 chars/placeholder), `DATABASE_URL` (missing/placeholder password), `DJANGO_ALLOWED_HOSTS` (empty, wildcard `*`, or URL scheme/path), `CORS_ALLOWED_ORIGINS` (defaults empty `[]` with zero localhost fallback; rejects wildcards/paths), or `MCP_CREDENTIALS_ENCRYPTION_KEY` (mandatory canonical 32-byte URL-safe base64 Fernet key) are missing or invalid.
- **Host Env Var Hardening**: `bearer_env`, `header_env`, and STDIO `env_var_mappings` are restricted strictly to `admin` users, always reject platform secrets (`DJANGO_SECRET_KEY`, `INTERNAL_SERVICE_SECRET`, `DATABASE_URL`, `OPENAI_API_KEY`, etc.), and require explicit inclusion in `MCP_ALLOWED_ENV_VARS` (`[]` default) at both registration and runtime resolution.
- **GitHub Repository Isolation & Token Refresh**: Built-in `github` adapter tools bind to verified `(user_id, repository_id, run_id)` sessions, mandate `run_id` + `user_id` on `source=mcp` repository intelligence lookups, and automatically refresh short-lived GitHub App installation tokens on expiry or HTTP `401`.
- **Read-Only Repository Workspaces**: `./workspaces` (`${NEX_HOST_WORKSPACE_DIR:-./workspaces}` in prod) is bind-mounted read-only (`:ro`) at `/workspaces` inside `agent-runtime` only. Built-in `filesystem` tools resolve `<NEX_WORKSPACE_ROOT>/<repository_uuid>` strictly from authorized policy scope, forbid custom `working_dir` overrides, and treat host checkout provisioning as external (future writable workflows will require a dedicated disposable sandbox).
- **List Format Consistency**: Use JSON string arrays (e.g., `MCP_ALLOWED_HOSTS=["mcp.example.com"]`) as the primary syntax (normalized CSV is also accepted; empty `""` or `[]` disables STDIO commands when set on `MCP_STDIO_ALLOWED_COMMANDS`; malformed syntax fails closed at startup).
- **Dedicated MCP Secrets Mount**: Host `./secrets/mcp` is mounted read-only into `backend` at `/run/secrets/mcp:ro` with `MCP_SECRETS_DIR=/run/secrets/mcp`, isolating MCP `secret_file` credentials away from `/run/secrets/firebase-service-account.json` and `/run/secrets/github-app-private-key.pem`.
- **Production Fernet Key Requirement**: In production (`DJANGO_SETTINGS_MODULE=config.settings.production`), `MCP_CREDENTIALS_ENCRYPTION_KEY` must be a valid 32-byte URL-safe base64 Fernet key when `MCP_ENABLED=true` (no `DJANGO_SECRET_KEY` fallback). Generate one with:
  ```bash
  python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
  ```
- **Opt-In Infrastructure Adapters**: `MCP_DATABASE_READONLY_URL` and `MCP_DOCKER_PROXY_URL` remain unset/disabled until a dedicated read-only PostgreSQL user or read-only Docker HTTP proxy container is provisioned. See [docs/MCP_TOOL_SYSTEM.md](docs/MCP_TOOL_SYSTEM.md) for the complete reference.

---

## Agent Run Management & Execution Coordinator (Phase 1 & 2)

NEX implements a centralized, persistent Agent Run Management System in Django (`apps.agent_runs`) connected to a production-grade Agent Execution Coordinator in FastAPI (`apps.agent-runtime`) to orchestrate AI agent workflows (`inspect`, `review`, `fix`, `test`, `security`).

### Architectural Boundaries

- **Django Core is Authoritative**: Django persists and controls all `AgentRun` and `AgentRunEvent` records, enforcing IDOR isolation, permission checks, state machine transitions, concurrency safety (`select_for_update`), and security audit trails (`SecurityAuditEvent`).
- **FastAPI Execution Coordinator (Phase 2)**: FastAPI coordinates background workflow tasks, leases, cooperative cancellation, timeouts, and reports status transitions (`running`, `completed`, `failed`, `cancelled`) back to Django.
- **Distributed Claims & Fencing**: Redis DB 1 atomic Lua scripts (`acquire_claim.lua`, `renew_claim.lua`, `release_claim.lua`) guarantee distributed single-execution semantics, preventing duplicate dispatch, race conditions, or stale worker overwrites. Fencing tokens and owner verification protect active claims with a 15-second renewal cycle.
- **Provider-Independent Workflow Contracts**: Workflows implement `BaseWorkflow` and receive `WorkflowContext` with cooperative `cancellation_event`. Unregistered workflows safely return HTTP 501 `WORKFLOW_NOT_IMPLEMENTED` without emitting fake production analysis (Phase 3 LangGraph foundation).
- **Task ID Canonical Mapping**: `AgentRun.id` (UUIDv4) is the canonical identifier used across the platform and passed to FastAPI during execution.

### Lifecycle State Machine

```
  [ queued ] ──────────────────────────────────────────┐
      │                                                │
      ▼                                                ▼
  [ running ] ──────► [ waiting_approval ]       [ cancelled ]
      │       ◄─────┘         │                  (terminal)
      ├───────────────────────┤                        ▲
      │                       └────────────────────────┤
      ▼                                                │
  [ completed ]                                        │
  (terminal)                                           │
      ▲                                                │
      │                                                │
  [ failed ] ──────────────────────────────────────────┘
  (terminal)
```

| Source State | Permitted Destination States | Notes |
|---|---|---|
| `queued` | `running`, `cancelled` | Dispatched to FastAPI runtime via `POST /api/v1/agent-runs/<id>/dispatch/` |
| `running` | `completed`, `failed`, `waiting_approval`, `cancelled` | Transitioned during active agent execution |
| `waiting_approval` | `running`, `cancelled` | Human-in-the-loop approval gate |
| `completed` | *None* | Terminal state; cancellation rejected with HTTP 409 |
| `failed` | *None* | Terminal state; cancellation rejected with HTTP 409 |
| `cancelled` | *None* | Terminal state; cancel is idempotent (returns existing record) |

### REST & Internal API Endpoints

#### User-Facing Endpoints (`/api/v1/agent-runs/`)
Requires authentication (`Bearer <firebase_token>` or API key):

| Method | Endpoint | Description | Rate Limit |
|---|---|---|---|
| `GET` | `/api/v1/agent-runs/` | List user's runs with `NexCursorPagination` (`status`, `command` query filters) | Authenticated (120/min) |
| `GET` | `/api/v1/agent-runs/metrics/` | Aggregate status metrics counts (`total`, `running`, `completed`, `failed`, `cancelled`, `queued`) | Authenticated (120/min) |
| `POST` | `/api/v1/agent-runs/` | Create a new run (`auto_dispatch`, `command`, `task_description`, `target_path`, `config`) | Authenticated (120/min) |
| `GET` | `/api/v1/agent-runs/<id>/` | Retrieve run details, duration, result/error payloads, and complete event timeline | Authenticated (120/min) |
| `POST` | `/api/v1/agent-runs/<id>/cancel/` | Idempotently cancel run; signals active runtime worker and records audit log | Authenticated (120/min) |
| `POST` | `/api/v1/agent-runs/<id>/dispatch/` | Dispatch a queued run to the FastAPI execution coordinator | Authenticated (120/min) |

#### Internal Execution Endpoints (`/api/v1/internal/`)
Protected by mutual shared secret (`X-Internal-Service-Key`):

| Method | Service | Endpoint | Description |
|---|---|---|---|
| `POST` | Agent Runtime | `/api/v1/internal/agent-runs/{id}/execute/` | Dispatch execution, acquire Redis claim, spawn background task (202 Accepted) |
| `GET` | Agent Runtime | `/api/v1/internal/agent-runs/{id}/status/` | Query active execution claim telemetry or terminal state |
| `POST` | Agent Runtime | `/api/v1/internal/agent-runs/{id}/cancel/` | Deliver cooperative cancellation signal to active worker |
| `POST` | Django Backend | `/api/v1/internal/agent-runs/<id>/lifecycle/` | Update run status, persist `result` or `error` JSON, record timeline event |

### Security & Validation

- **Strict IDOR Protection**: Runs and events are scoped strictly to `request.user.id`. Access to another user's run returns HTTP 404.
- **Internal Service Key Authentication**: Inter-service endpoints verify `X-Internal-Service-Key` using constant-time string comparison (`secrets.compare_digest`) with fallback secret support for zero-downtime rotation.
- **Fail-Closed Distributed Claims**: If Redis DB 1 is unreachable, claim acquisition immediately fails closed (HTTP 503) to guarantee runs are never executed concurrently without coordination.
- **Path Traversal Defense**: `target_path` is sanitized to reject absolute paths and parent directory traversals (`..`).
- **Config Payload Bounding**: Configuration dictionaries are capped at 64 KB to prevent JSON denial-of-service.
- **Audit Logging**: All run creations (`AGENT_RUN_CREATED`) and cancellations (`AGENT_RUN_CANCELLED`) are recorded in `SecurityAuditEvent` with correlation IDs and client IP metadata.

---

## Production Deployment

> **TLS notice:** Production deployments require a TLS-terminating load balancer or Nginx SSL certificates. See [`infrastructure/nginx/README.md`](infrastructure/nginx/README.md).

### Required production secrets

| Variable | Description |
|---|---|
| `DJANGO_SECRET_KEY` | 50+ character random key |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated public bare hostname(s) (no schemes, paths, or `*`) |
| `CORS_ALLOWED_ORIGINS` | Optional comma-separated `https://` browser origin(s) (defaults empty `[]`) |
| `DATABASE_URL` | `postgres://user:pass@postgres:5432/nex` |
| `POSTGRES_PASSWORD` | Strong random password |
| `REDIS_PASSWORD` | Strong random password |
| `RATE_LIMIT_HMAC_SECRET` | Dedicated 32+ character random HMAC key |
| `INTERNAL_SERVICE_SECRET` | Dedicated 32+ character random inter-service key |
| `MCP_CREDENTIALS_ENCRYPTION_KEY` | Canonical 32-byte URL-safe base64 Fernet key |

### Deploy production stack

```bash
# 1. Build hardened production images
docker compose -f docker-compose.prod.yml build

# 2. Start stack (all secrets supplied via environment / secret manager)
docker compose -f docker-compose.prod.yml up -d

# 3. Apply migrations via one-off container
docker compose -f docker-compose.prod.yml run --rm --no-deps backend python manage.py migrate
```

---

## Production Operations Runbook

### 1. Service Lifecycle Management

- **Start production stack**: `docker compose -f docker-compose.prod.yml up -d`
- **Graceful shutdown**: `docker compose -f docker-compose.prod.yml stop -t 30` (allows 30 seconds for active LLM workflows and SSE streams to complete or save checkpoints).
- **Restart specific service**: `docker compose -f docker-compose.prod.yml restart backend`
- **View aggregated structured logs**: `docker compose -f docker-compose.prod.yml logs -f --tail=100`

### 2. Database Backup & Disaster Recovery

- **Full PostgreSQL backup (schema + data + pgvector)**:
  ```bash
  docker compose -f docker-compose.prod.yml exec -T postgres pg_dump -U nex -Fc nex > nex_backup_$(date +%Y%m%d_%H%M%S).dump
  ```
- **Restore from dump file**:
  ```bash
  docker compose -f docker-compose.prod.yml exec -T postgres pg_restore -U nex -d nex --clean --if-exists < nex_backup_YYYYMMDD_HHMMSS.dump
  ```
- **Automated point-in-time recovery (PITR)**: Configure PostgreSQL WAL archiving to durable object storage (e.g., S3/GCS) in high-availability environments.

### 3. Zero-Downtime Secret & Key Rotation

NEX supports dual-key rotation for internal service authentication between the Django Backend and FastAPI Agent Runtime:
1. Generate new 64-character hex secret: `openssl rand -hex 32`.
2. Set `INTERNAL_SERVICE_SECRET_FALLBACK` to the existing primary key in both services.
3. Set `INTERNAL_SERVICE_SECRET` to the new key in both services.
4. Deploy or rolling-restart the services.
5. Once all services are running with the new primary key, clear `INTERNAL_SERVICE_SECRET_FALLBACK`.

### 4. Event & Checkpoint Retention Policy

- **AgentRunEvent pruning**: Runs and their corresponding event history can be retained based on compliance needs (default recommended: 90 days).
  ```bash
  docker compose exec backend python manage.py shell -c "
  from datetime import timedelta; from django.utils import timezone; from apps.agent_runs.models import AgentRun
  cutoff = timezone.now() - timedelta(days=90)
  AgentRun.objects.filter(created_at__lt=cutoff, status__in=['completed', 'failed', 'cancelled']).delete()
  "
  ```
  *(Cascade deletes automatically prune associated `AgentRunEvent` and `AgentRunContext` records).*
- **LangGraph Checkpoint maintenance**: LangGraph checkpointer tables (`langgraph_checkpoints`, `langgraph_writes`) retain intermediate node state for active and completed runs. For terminal runs older than 30 days, checkpoints may be vacuumed or purged.

### 5. Health Probe & Monitoring Matrix

| Service | Endpoint | Protocol | Auth | Expected Response | Probe Type |
|---|---|---|---|---|---|
| Nginx | `/nginx-health` | HTTP GET | None | `{"status":"ok"}` | Liveness |
| Django Backend | `/health/` | HTTP GET | None | `{"status":"ok"}` | Liveness |
| Django Backend | `/health/ready/` | HTTP GET | None | `{"status":"ready","database":"connected"}` | Readiness |
| Agent Runtime | `/health` | HTTP GET | None | `{"status":"ok","service":"agent-runtime"}` | Liveness |
| Agent Runtime | `/health/ready` | HTTP GET | `X-Internal-Service-Key` | `{"status":"ready","service":"agent-runtime","components":{"redis":"ok","backend":"ok"}}` | Readiness |
| Sandbox Controller | `/health` | HTTP GET | None | `{"status":"alive","service":"sandbox-controller"}` | Liveness |
| Sandbox Controller | `/health/ready` | HTTP GET | None | `{"status":"ready","capabilities":{...}}` | Readiness |
| React Frontend | `/` | HTTP GET | None | HTTP 200 (HTML) | Liveness |

---

### Isolated Docker Code Sandbox (Step 17)

Untrusted repository verification runs execute strictly inside disposable, hardened containers orchestrated by `apps/sandbox-controller/` (`SandboxExecutionManager`), isolated from `nex-backend`, `nex-agent-runtime`, PostgreSQL, Redis, and Nginx:

- **Socket & Network Segregation**: Only `sandbox-controller` talks to the Docker Engine API (internal network only; no host ports, no Nginx route, no Docker socket in Django or FastAPI).
- **Kernel & Container Hardening**: Enforces UID/GID `10001:10001`, `cap_drop: ["ALL"]`, `no-new-privileges:true`, custom allowlist `seccomp.json` (denying `unshare`/`setns`/`clone3` and filtering `clone` with `SCMP_CMP_MASKED_EQ` `0x7e020000` against all `CLONE_NEW*` namespace flags), `read_only` rootfs, `noexec,nosuid,nodev` bounded `/tmp`, `network_mode="none"`, `PidsLimit`, memory/CPU/ulimits, and empty-by-default `SANDBOX_ENV_ALLOWLIST`.
- **Clean-Room Workspace Staging**: Strips `.git/`, `.env*`, `*.pem`, `*.key`, `secrets/`, and symlinks before mounting per-execution volume subpaths (`:ro` by default).
- **Reliability, Quotas & Restart Recovery (Step 17.3)**:
  - **Bounded Log Streaming**: Incremental Docker multiplexed frame demuxing (`IncrementalDockerLogDemuxer`) enforces O(1) bounded per-stream/combined caps without buffering full container outputs, preserves secret redaction and partial logs on stream errors, and flags truncation across controller, Django DB, CLI, and React UI.
  - **Atomic Quotas & Fenced Leases**: Redis DB 1 Lua ZSET scripts (`SandboxQuotaCoordinator`) + controller lock-guarded reservations enforce per-user and global concurrency caps with crashed-slot expiry pruning and fail-closed coordination.
  - **Orphan & Restart Recovery**: Persisted `.controller_state` + lease verification (`reconcile_orphans`) preserve valid running containers across controller restarts, idempotently remove orphans without touching unrelated containers, enforce monotonic state transitions in Django, and emit complete `sandbox.*` SSE events.
- **Structured Test Result Intelligence (Step 17.4)**: Isolates per-execution JUnit XML reports in `/nex-report` alongside `:ro` `/workspace` (`pytest`, `vitest`, `node_test`) plus `python_unittest` text fallback, enforces `O_NOFOLLOW`/DTD-blocked/byte-capped parsing with secret redaction, reports honest statuses (`parsed | missing | malformed | oversized | unavailable` without fabricated counts) across Django `SandboxExecution.test_report`, FastAPI `TestWorkflow`/`sandbox.*` SSE, CLI `nex test`, and React `RunDetailPage` Code Sandbox UI (with expandable tracebacks).
- **Production Policy & Platform Capabilities**: In `APP_ENV=production`, `sandbox-controller` fails closed on `:dev`/`:latest` tags, unpinned digests (`SANDBOX_REQUIRE_IMAGE_DIGEST=true`), disabled seccomp, or incomplete mTLS certs (`/run/secrets/sandbox_tls:ro`). Probes host Docker `SecurityOptions` cleanly (Seccomp + cgroupns enforced on macOS Docker Desktop and Linux; AppArmor/Rootless defaulted to `true` in `docker-compose.prod.yml` for Linux hosts). Production Linux AppArmor/rootless verification, remote mTLS testing, and `HIGH-03` remote staging remain deferred pre-production work. See [docs/DOCKER_SANDBOX.md](docs/DOCKER_SANDBOX.md).
- **Coding Agent Architecture, Planning, Context, Generation, Controlled Edits, Verification & Controlled Git Delivery (Steps 18.1 – 18.7)**: Establishes typed Pydantic domain contracts, explicit lifecycle & iteration limits, `TaskUnderstandingEngine`, `RepositoryTaskAnalyzer`, `ImplementationPlanner`, `RepositoryStructureAnalyzer`, `RepositoryFileSelector`, `RepositoryDependencyAnalyzer`, `RepositoryContextAssembler`, `CodeGenerationPromptBuilder`, `CodeGenerationEngine` + `CodeGenerationValidator`, `PatchBuilder` + `PatchValidator`, Step 18.5 `RepositoryWorkspaceManager` (isolated writable per-run staging under `NEX_CODING_WORKSPACE_ROOT` while keeping `NEX_WORKSPACE_ROOT` `:ro`), `PatchApprovalGateNode`, `ControlledFileOperationsEngine`, `WorkspaceVerifier`, Step 18.6 `FunctionalVerificationEngine`, `FailureAnalysisEngine`, bounded fresh-approval repair loop, and Step 18.7 `DeveloperReviewEngine`, `DeliveryApprovalValidator`, `GitDeliveryBoundary`, Django `GitHubDeliveryService` (token-isolated GitHub Git Data REST API + `PullRequestService`), user-scoped `/api/v1/agent-runs/{id}/{review,delivery}/` endpoints, and `RunDetailPage` Review & Delivery UI. Auto-merging remains disabled. See [docs/CODING_AGENT.md](docs/CODING_AGENT.md).

---

## Project Structure

```
apps/backend/           Django REST API service (Core foundation, abstract models, AgentRuntimeClient, MCP, Sandbox governance)
apps/agent-runtime/     FastAPI agent runtime (Internal AI execution, LangGraph Inspect & Test workflows, MCP & Sandbox clients)
apps/sandbox-controller/ Dedicated internal Docker Code Sandbox controller (isolated disposable container lifecycle)
cli/                    NEX command-line interface (Typer, Rich, HTTPX, Pydantic, POSIX exit codes)
frontend/               React web application (Cyber Brutalist, Redux Toolkit, containerized)
docs/                   Architecture & security manuals (MCP_TOOL_SYSTEM.md, DOCKER_SANDBOX.md)
packages/               Shared library code
infrastructure/         Dockerfiles (backend, agent-runtime, frontend, sandbox-python, sandbox-node), Nginx proxy, Redis template
scripts/            Development automation scripts
tests/              Cross-service test suites
workspaces/         Read-only repository workspace root mounted at /workspaces in agent-runtime
```

See [DIRECTORY.md](DIRECTORY.md) for the complete annotated tree, model standards, and operational guidelines.

---

## Licence

Copyright (c) 2026 Himanshu Kumar. All rights reserved. Proprietary and confidential — see [LICENSE](LICENSE).
