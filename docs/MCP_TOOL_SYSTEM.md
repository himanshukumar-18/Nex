# NEX: MCP Tool System Architecture & Security Reference

NEX operates as a security-hardened **Model Context Protocol (MCP) Host** coordinating authenticated **MCP Clients** connecting to external and built-in **MCP Servers**.

---

## 1. Layered Architecture

```
React UI / CLI (nex mcp ...)
       │  REST (JWT/Bearer, RBAC, IDOR protected)
       ▼
Django Backend (/api/v1/mcp/* & apps.mcp)
  ├── Persistent registry: MCPServer, MCPTool, MCPPermission
  ├── Non-plaintext credentials: MCPServerCredentialReference
  ├── Human approvals: MCPApprovalRequest (single-use hash-bound)
  └── Audit trail: MCPExecutionRecord + SecurityAuditEvent
       │  Authenticated internal service bridge (X-Internal-Service-Key)
       ▼
FastAPI Agent Runtime (/api/v1/internal/mcp/* & app/mcp/)
  ├── MCPConnectionManager (bounded lifecycle, clean AnyIO task exit)
  ├── MCPToolRegistry (namespaced mcp.<slug>.<tool>, fingerprint guard)
  ├── MCPPolicyEngine (schema validation, budgets, Django fail-closed auth)
  ├── LangGraph Bridge (StructuredTool, MCPToolExecutionNode, pause/resume)
  └── Built-in NEX Adapters (app/mcp/servers/)
       │
       ├── Streamable HTTP (HTTPS + SSRF validation, no implicit redirects)
       ├── STDIO (admin-only, MCP_ALLOW_STDIO=false default, no shell binaries)
       └── Internal Adapters (in-memory FastMCP memory streams)
```

---

## 2. Security Controls Implemented

1. **Public / Internal Separation**: Browser and CLI talk strictly to Django (`/api/v1/mcp/*`). Nginx returns `403` on `/api/v1/internal/*`; FastAPI MCP control endpoints sit behind `HasInternalServiceKey` / `verify_internal_service_key`.
2. **Non-Plaintext Credential Isolation & Host Env Protection**:
   - Supports `none`, `bearer_env`, `header_env`, `secret_file` (canonicalized strictly within `MCP_SECRETS_DIR`), `github_app` (reusing NEX's short-lived GitHub App installation token with Redis caching and expiry/401 refresh), and `encrypted_token` (Fernet-encrypted via `MCP_CREDENTIALS_ENCRYPTION_KEY`).
   - `bearer_env`, `header_env`, and STDIO `env_var_mappings` are restricted exclusively to administrators, reject all platform secret names (`DJANGO_SECRET_KEY`, `INTERNAL_SERVICE_SECRET`, `MCP_CREDENTIALS_ENCRYPTION_KEY`, `DATABASE_URL`, `POSTGRES_*`, `REDIS_*`, `OPENAI_*`, `ANTHROPIC_*`, `GITHUB_APP_*`, `FIREBASE_*`, etc.) even if present in config, and fail closed unless explicitly allowlisted in `MCP_ALLOWED_ENV_VARS` (default `[]`) at both configuration and runtime resolution time.
   - Raw secrets are excluded from all public API responses, CLI output, LangGraph checkpoints, `AgentState`, and audit logs.
3. **SSRF & Transport Restrictions**:
   - `validate_http_endpoint` enforces HTTPS by default, rejects private/loopback/link-local/metadata IPs (e.g. `169.254.169.254`), blocks internal Docker hostnames (`postgres`, `redis`, `backend`, `agent-runtime`), and disables automatic redirects.
   - `validate_stdio_config` blocks STDIO unless `MCP_ALLOW_STDIO=True`, restricts creation to `admin` users in Django, forbids shell interpreters (`bash`, `sh`, `zsh`, `cmd`, `powershell`), enforces allowlisted binaries, and strips host secrets (`OPENAI_API_KEY`, `DATABASE_URL`, `INTERNAL_SERVICE_SECRET`, etc.) from subprocess environments.
4. **Prompt Injection & Schema Tampering Defenses**:
   - External descriptions and tool outputs are scrubbed of token patterns and wrapped in escaped `<untrusted_mcp_content>` boundary tags.
   - JSON Schemas are validated up to `MCP_MAX_SCHEMA_BYTES`; tool arguments are validated prior to execution.
   - Canonical SHA-256 `schema_fingerprint` mutations automatically cancel pending/approved `MCPApprovalRequest`s and force re-approval.
5. **Policy Engine & Single-Use Human Approvals**:
   - Enforces explicit `DENY` > specific allow rules, repository ownership scoping, `AgentRun` user isolation, per-run tool call limits (`MCP_MAX_TOOL_CALLS_PER_RUN`), consecutive failure limits (`MCP_MAX_CONSECUTIVE_FAILURES`), and identical-call loop detection.
   - Sensitive/Write approvals bind strictly to exact canonical `arguments_hash` and `schema_fingerprint`, expire after `MCP_APPROVAL_TTL_SECONDS`, and transition `PENDING -> APPROVED -> CONSUMED` atomically (`SELECT FOR UPDATE`).

---

## 3. Built-in NEX MCP Adapters

| Adapter (`adapter_name`) | Exposed Tools | Hardening Posture |
|---|---|---|
| `github` | `get_repository_intelligence`, `list_pull_requests`, `get_pull_request_detail` | Strictly bound per `(user_id, repository_id, run_id)` via Django authorization; pins `owner`/`repo` and `repository_id`; passes `source=mcp`, `run_id`, and `user_id` to Django internal intelligence; reuses GitHub App installation tokens with proactive expiry and 401 refresh. |
| `filesystem` | `list_directory`, `read_file`, `search_files` | Strictly read-only and repository-scoped (`NEX_WORKSPACE_ROOT/<repository_uuid>`); rejects custom `working_dir`, symlinked roots/files, path traversal, and sensitive files (`.env`, `*.pem`, `*.key`, `*credentials*`, `.git/`, `secrets/`). Container mounts `./workspaces:/workspaces:ro`. |
| `database` | `list_tables`, `describe_table`, `run_readonly_query` | Disabled unless `MCP_DATABASE_READONLY_URL` set; `SELECT`/`WITH`/`EXPLAIN` only; `SET TRANSACTION READ ONLY`; redacts credential columns. |
| `docker` | `list_containers`, `inspect_container`, `get_container_logs` | Disabled unless `MCP_DOCKER_PROXY_URL` set; never mounts `/var/run/docker.sock`; strips `Config.Env`. |
| `browser` | `check_url_policy`, `fetch_page_summary` | Fails closed if `allowed_domains` / `MCP_BROWSER_ALLOWED_DOMAINS` empty; full SSRF + redirect block; strips `<script>`/`<style>`. |

---

## 4. Interfaces

- **Django Public REST API (`/api/v1/mcp/`)**:
  - `GET/POST /servers/`, `GET/PATCH/DELETE /servers/<id>/`
  - `POST /servers/<id>/connect|disconnect|refresh|test/`, `GET /servers/<id>/health/`
  - `GET /tools/`, `GET/PATCH /tools/<id>/`
  - `GET/POST /permissions/`, `DELETE /permissions/<id>/`
  - `GET /approvals/`, `POST /approvals/<id>/decide/`
  - `GET /executions/`
- **CLI**: `nex mcp {list, add, remove, inspect, connect, disconnect, refresh, test, tools}`
- **Web Dashboard**: `/mcp` governance console, `/approvals` integrated MCP approvals, and `/runs/:runId` pause/resume banner + MCP activity tab.

---

## 5. Configuration & Environment Ownership

Both `docker-compose.yml` and `docker-compose.prod.yml` explicitly forward MCP configuration to their owning services. List settings (`MCP_ALLOWED_HOSTS`, `MCP_STDIO_ALLOWED_COMMANDS`, `MCP_BROWSER_ALLOWED_DOMAINS`) prefer JSON string arrays (e.g. `["mcp.example.com"]`) and consistently normalize comma-separated strings in both Django (`config.settings.base.parse_mcp_list_value`) and FastAPI (`app.core.config.parse_mcp_list_setting`), failing closed on malformed syntax, invalid host patterns, or non-string items.

| Variable | Owner Service(s) | Default | Notes |
|---|---|---|---|
| `MCP_ENABLED` | `backend`, `agent-runtime` | `true` | Master toggle for MCP execution & policy checks. |
| `MCP_ALLOW_STDIO` | `backend`, `agent-runtime` | `false` | Subprocess STDIO disabled unless explicitly opted in. |
| `MCP_STDIO_ALLOWED_COMMANDS` | `backend`, `agent-runtime` | `["python","python3","uvx","npx","node"]` | Empty `[]`/`""` fails closed for all STDIO executables. |
| `MCP_REQUIRE_HTTPS` | `backend`, `agent-runtime` | `true` | Requires `https://` for remote Streamable HTTP servers. |
| `MCP_ALLOW_LOCALHOST` | `backend`, `agent-runtime` | `false` | Opt-in local loopback exception for dev endpoints. |
| `MCP_ALLOWED_HOSTS` | `backend`, `agent-runtime` | `[]` | Enforced identically at Django server registration/update and FastAPI runtime connection (`exact` or `*.subdomain`). |
| `MCP_BROWSER_ALLOWED_DOMAINS` | `agent-runtime` | `[]` | Independent domain allowlist for `browser` adapter; fails closed when empty. |
| `MCP_MAX_CONNECTIONS` | `agent-runtime` | `16` (`16` in Compose) | Bounded simultaneous active MCP sessions. |
| `MCP_CONNECT_TIMEOUT_SECONDS` | `agent-runtime` | `10.0` | Handshake timeout per MCP session. |
| `MCP_TOOL_TIMEOUT_SECONDS` | `agent-runtime` | `30.0` | Per-tool invocation timeout. |
| `MCP_MAX_TOOL_CALLS_PER_RUN` | `agent-runtime` | `15` (`.env`: `25`) | Hard per-`AgentRun` MCP tool call budget. |
| `MCP_MAX_CONSECUTIVE_FAILURES` | `agent-runtime` | `3` (`.env`: `5`) | Circuit breaker halting failing MCP call loops. |
| `MCP_MAX_RESPONSE_BYTES` | `agent-runtime` | `65536` (`.env`: `262144`) | Max capped tool response payload size. |
| `MCP_MAX_SCHEMA_BYTES` | `agent-runtime` | `32768` | Max JSON Schema byte size during discovery. |
| `MCP_APPROVAL_TTL_SECONDS` | `backend` | `900` | Single-use approval request expiration window. |
| `MCP_SECRETS_DIR` | `backend` | `/run/secrets/mcp` | Dedicated read-only MCP secrets directory (`./secrets/mcp:/run/secrets/mcp:ro`). |
| `MCP_CREDENTIALS_ENCRYPTION_KEY` | `backend` | `""` | Canonical 32-byte URL-safe base64 Fernet key; **mandatory in production** when `MCP_ENABLED=true`. |
| `MCP_ALLOWED_ENV_VARS` | `backend` | `[]` | Empty-by-default allowlist for admin-only `bearer_env` / `header_env` / `env_var_mappings`; NEX platform secrets remain blocked regardless of list contents. |
| `NEX_WORKSPACE_ROOT` | `agent-runtime` | `/workspaces` | Canonical base directory inside `agent-runtime` holding `<repository_uuid>` checkouts (rejects traversal/system/secret paths). |
| `NEX_HOST_WORKSPACE_DIR` | Compose (`agent-runtime`) | `./workspaces` | Host directory bind-mounted read-only (`:ro`) at `/workspaces` in `docker-compose.prod.yml` (`docker-compose.yml` mounts `./workspaces:/workspaces:ro`). |
| `MCP_DATABASE_READONLY_URL` | `agent-runtime` (opt-in) | Unset | Kept unset when disabled; requires a dedicated least-privilege read-only DB role (`SELECT` only). |
| `MCP_DOCKER_PROXY_URL` | `agent-runtime` (opt-in) | Unset | Kept unset when disabled; requires a dedicated read-only HTTP container proxy (never raw `/var/run/docker.sock`). |

---

## 6. Secret Isolation & Production Encryption

1. **Dedicated Secret Mount Isolation**: Host `./secrets/mcp` is mounted read-only at `/run/secrets/mcp:ro` solely inside `nex-backend`. Firebase (`./secrets/firebase-service-account.json`) and GitHub App (`./secrets/github-app-private-key.pem`) secrets remain outside `/run/secrets/mcp`, so `secret_file` path resolution and symlink traversal cannot read platform credentials. `nex-agent-runtime` receives zero secret mounts and only receives ephemeral per-connection tokens over internal authenticated RPC.
2. **Strict Fernet Key Validation**: `MCP_CREDENTIALS_ENCRYPTION_KEY` must decode to a canonical 32-byte URL-safe base64 Fernet key (generate with `python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`). Arbitrary strings/passphrases fail validation immediately, and `production.py` refuses to boot with a missing or invalid key when `MCP_ENABLED=true` (zero `DJANGO_SECRET_KEY` fallback in production).
3. **Log Redaction**: Both Django (`apps.api.middleware.SecretRedactionFilter`) and FastAPI (`app.core.logging.scrub_sensitive_data`) scrub Bearer tokens, `ghp_`/`ghs_`/`sk-`/Fernet `gAAAAAB...` values, key assignments, PEM blocks, and database/Redis DSN passwords from logs and exception tracebacks.

---

## 7. Built-in Adapter & Workflow Readiness Matrix

| Component / Adapter | Readiness Status | Verified Behavior & Operational Boundaries |
|---|---|---|
| `github` | **Ready for Multi-User Production** | Enforces per-`(user_id, repository_id, run_id)` isolated sessions; `InternalRepositoryIntelligenceView` mandates verified `run_id` + `user_id` for `source=mcp` calls; `list_pull_requests`/`get_pull_request_detail` pin `owner`/`repo` to authorized `repository_full_name`; `GitHubInstallationTokenManager` refreshes expiring or `401`-rejected tokens without recreating sessions or logging raw tokens (read-only operations tested; no real PR mutations). |
| `filesystem` | **Ready for Read-Only Project Access (Checkout Provisioning Required)** | Resolves workspace paths strictly via validated `repository_id` UUID inside read-only `/workspaces` (`NEX_WORKSPACE_ROOT`, OS `:ro` bind mount verified); rejects custom `working_dir`, symlink escapes, and sensitive files. **Boundary**: host provisioning of `<repository_uuid>` checkouts into `./workspaces/` is external (absent checkouts fail closed with `MCPWorkspaceError`); future writable workflows (`fix`/`test`) will require a dedicated disposable sandbox container/copy rather than modifying read-only mounts. |
| `browser` | **Opt-In Allowlist-Gated (Disabled by Default)** | Fails closed when `MCP_BROWSER_ALLOWED_DOMAINS` / server `allowed_domains` is empty; isolates domain allowlist from `MCP_ALLOWED_HOSTS` while preserving SSRF, DNS IP, and 3xx redirect blocking (verified via mock transport & unit tests). |
| `database` | **Disabled Intentionally** | Fails closed until `MCP_DATABASE_READONLY_URL` points to a dedicated read-only Postgres user (Postgres has only superuser `nex`; never configure with `DATABASE_URL`). |
| `docker` | **Disabled Intentionally** | Fails closed until `MCP_DOCKER_PROXY_URL` points to an HTTP read-only proxy (never mount `/var/run/docker.sock`). |
| Built-in LangGraph Workflows | **Partial Integration** | `InspectWorkflow` integrates optional read-only `collect_mcp_inspection_evidence`; interactive `MCPToolExecutionNode` pause/resume is verified on `_ApprovalTestWorkflow`, while `review`/`fix`/`test`/`security` remain Phase 3 stubs. |
| Host Env Credentials | **Hardened (Disabled by Default)** | `bearer_env` / `header_env` / `env_var_mappings` are gated strictly to `admin` users, enforce a permanent blocklist for all NEX platform secrets (`DJANGO_SECRET_KEY`, `DATABASE_URL`, `INTERNAL_SERVICE_SECRET`, `OPENAI_API_KEY`, etc.), and require explicit inclusion in `MCP_ALLOWED_ENV_VARS` (`[]` default) at both registration and runtime resolution. |
