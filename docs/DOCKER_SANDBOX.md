# NEX Isolated Docker Code Sandbox (Step 17)

## Overview

The **NEX Docker Code Sandbox** executes untrusted repository code, test suites, and static verification tools inside short-lived, disposable, heavily restricted Docker containers managed by a dedicated internal **`sandbox-controller`** service.

Untrusted repository code **never** executes inside the Django API gateway (`nex-backend`), FastAPI agent runtime (`nex-agent-runtime`), MCP adapters, PostgreSQL, Redis, or Nginx containers.

---

## Architecture & Trust Boundaries

```text
Browser / NEX CLI
   │  (HTTPS / REST / SSE via Nginx)
   ▼
Django API Gateway (`nex-backend`)
   │  Ownership, RBAC, quota, and persistent audit (`SandboxExecution`, `SecurityAuditEvent`)
   │  NO Docker socket, NO container creation access
   ▼  (Internal service secret + X-Correlation-Id)
FastAPI Agent Runtime (`nex-agent-runtime`)
   │  LangGraph `TestWorkflow`, Redis concurrency/idempotency, cancellation propagation
   │  NO Docker socket, NO container creation access
   ▼  (Internal HTTP API only: `http://sandbox-controller:8002`)
Isolated Sandbox Controller (`apps/sandbox-controller/`)
   │  Strict Pydantic contracts (`extra="forbid"`), command allowlist, clean-room staging,
   │  hardcoded security profile, Docker Engine HTTP API client
   ▼  (Scoped container lifecycle ONLY)
Disposable Sandbox Container (`nex-sandbox-python` / `nex-sandbox-node`)
   └─ Non-root UID 10001, read-only rootfs, network=none, cap_drop=ALL, seccomp
```

### Separation from Step 16 MCP `docker_adapter`

- **MCP `docker_adapter`** (`apps/agent-runtime/app/mcp/servers/docker_adapter.py`): Optional **read-only inspection** adapter communicating strictly through an external `MCP_DOCKER_PROXY_URL`. Never spawns containers or mounts `/workspaces`.
- **Docker Code Sandbox** (`apps/sandbox-controller/`): Dedicated execution microservice communicating through a narrow typed API (`POST /api/v1/sandbox/executions`, cancel, reconcile, capabilities). Clients can **never** pass raw Docker flags, bind mounts, custom images, capabilities, host env vars, or shell strings.

---

## Container Isolation Controls

Every container created by `apps/sandbox-controller/app/engine/policy.py` enforces:

| Control | Enforced Setting | Notes |
| --- | --- | --- |
| User / Group | `10001:10001` (`sandbox`) | Strictly non-root; SUID/SGID stripped from sandbox images |
| Capabilities | `CapDrop: ["ALL"]`, `CapAdd: []` | Zero Linux capabilities retained |
| Privilege Escalation | `no-new-privileges:true` | Prevents privilege elevation via binaries |
| Privileged Flag | `Privileged: False` | Hardcoded; rejected in API schemas |
| Root Filesystem | `ReadonlyRootfs: True` | Prevents binary/config tampering inside container |
| Scratch `/tmp` & `/run` | `tmpfs` (`rw,noexec,nosuid,nodev,size=64m`) | Prevents compiled/dropped binary execution from `/tmp` |
| Network Isolation | `NetworkMode: "none"`, `NetworkDisabled: True` | Zero inbound/outbound TCP/UDP or metadata access |
| Process Limit | `PidsLimit` (default `64`, max `128`) | Contains fork bombs & runaway worker spawns |
| Memory & Swap | `Memory == MemorySwap` (default `512m`, max `2048m`) | Disables swap thrashing; OOM triggers clean kill (`oom_killed=true`) |
| CPU Limit | `NanoCpus` (default `1.0`, max `2.0` cores) | Prevents host CPU starvation |
| File Descriptors & Files | `nofile=256`, `fsize=10MB`, `core=0` | Prevents FD exhaustion and core dump leakage |
| Kernel IPC/PID/UTS | `IpcMode: "private"`, never `host` namespaces | Isolates host processes and IPC |
| Seccomp | Custom allowlist (`seccomp.json`) | `SCMP_ACT_ERRNO` default-deny; blocks `mount`, `ptrace`, `unshare`, `setns`, `bpf`, `kexec_load`, `keyctl`, `pivot_root`, `chroot`, `io_uring_*`, `clone3` (`ENOSYS`), and filters `clone` (`SCMP_CMP_MASKED_EQ` `0x7e020000`) to deny all `CLONE_NEW*` namespace flags while allowing threads |
| Environment Variables | `SANDBOX_ENV_ALLOWLIST=[]` by default | Hardcoded secret-pattern blocker drops `*SECRET*`, `*TOKEN*`, `*KEY*`, `*PASSWORD*`, `DJANGO_*`, `OPENAI_*`, etc. |

---

## Clean-Room Workspace Staging

Before spawning any container, `apps/sandbox-controller/app/engine/workspace_staging.py` prepares an isolated directory per execution inside the Docker staging volume (`nex_sandbox_staging:/sandbox-staging/<execution_id>`):

1. **Path Confinement**: Validates `repository_id` is a canonical UUID located directly inside `SANDBOX_WORKSPACE_ROOT` (`/workspaces`). Rejects `..`, Windows separators, NUL bytes, and symlinks along `target_path`.
2. **Credential & Artifact Stripping**: Unconditionally skips `.git/`, `.env`, `.env.*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`, `secrets/`, `id_rsa*`, `id_ed25519*`, symlinks, and non-regular files.
3. **Bounded Quotas**: Enforces `SANDBOX_MAX_FILE_BYTES` (5 MB), `SANDBOX_MAX_WORKSPACE_FILES` (5000), and `SANDBOX_MAX_WORKSPACE_BYTES` (50 MB).
4. **Mount Isolation**: Mounts ONLY the per-execution subpath via Docker `VolumeOptions.Subpath=<execution_id>` at `/workspace` (`ReadOnly: True` by default, `0555`/`0444`). Even `isolated_rw` writes only to the disposable staging copy and **never** touches `/workspaces/<repo_uuid>`.

---

## Host Capabilities & Platform Limitations

Docker Desktop (macOS) runs containers inside a Linux VM whose Docker Engine advertises `seccomp` (`profile=builtin`) and `cgroupns`, **not** `apparmor` or `rootless` mode.

To avoid silent security downgrades, `sandbox-controller` probes Docker `/info` at startup and before every execution (`/api/v1/sandbox/capabilities` and `/health/ready`):

- `SANDBOX_REQUIRE_SECCOMP=true`: Enforced everywhere (fails closed if missing or if `seccomp.json` fails startup `validate_seccomp_profile()` invariants).
- `SANDBOX_REQUIRE_APPARMOR=false` (dev/macOS default) / `true` (default in `docker-compose.prod.yml` for Linux AppArmor hosts): Fails closed with `SANDBOX_SECURITY_CAPABILITY_MISSING` if enabled on a host lacking AppArmor.
- `SANDBOX_REQUIRE_ROOTLESS=false` (dev/macOS default) / `true` (default in `docker-compose.prod.yml` for multi-tenant Linux production with rootless Docker daemon).
- **Production Fail-Closed Configuration (`APP_ENV=production`)**:
  - `sandbox-controller` rejects `APP_DEBUG=true`, `:latest` / `:dev` mutable tags, `SANDBOX_REQUIRE_IMAGE_DIGEST=false`, `SANDBOX_REQUIRE_SECCOMP=false`, and missing `@sha256:` runtime image digests at startup.
  - `docker-compose.prod.yml` runs `sandbox-controller` unprivileged (`user: "${SANDBOX_CONTROLLER_UID_GID:-1001:1001}"`), defaults `SANDBOX_REQUIRE_IMAGE_DIGEST`, `SANDBOX_REQUIRE_SECCOMP`, `SANDBOX_REQUIRE_APPARMOR`, and `SANDBOX_REQUIRE_ROOTLESS` to `true`, and requires explicit `@sha256:`-pinned `SANDBOX_PYTHON_IMAGE` / `SANDBOX_NODE_IMAGE`.
- **Socket Boundary & mTLS in Local Dev vs Production**:
  - In `docker-compose.yml` (local Docker Desktop), `/var/run/docker.sock` has mode `0660 root:root`, so `sandbox-controller` uses scoped socket access with dropped network egress (`internal` network only) while `backend` and `agent-runtime` never mount the Docker socket.
  - In `docker-compose.prod.yml`, `sandbox-controller` either connects to a single-host rootless Docker socket (`${SANDBOX_HOST_DOCKER_SOCKET:-/run/user/1001/docker.sock}`) matching UID `1001`, or connects to an isolated Docker Engine over `SANDBOX_DOCKER_HOST=tcp://<host>:2376` with strict mTLS (`SANDBOX_DOCKER_TLS_VERIFY=true`) using read-only mounted certs (`/run/secrets/sandbox_tls/{ca,cert,key}.pem:ro`). Both `Settings` and `DockerEngineClient` fail closed if any of the CA cert, client cert, or client key files is missing or unreadable.
  - **Open Pre-Production Blocker (`HIGH-03` — Remote Daemon Volume Staging)**: When deploying `sandbox-controller` against a **remote** TCP/mTLS Docker daemon (`SANDBOX_DOCKER_HOST=tcp://...`), local `sandbox_staging_prod` volume subpaths prepared inside `sandbox-controller` are local to the controller host and are **not** visible to the remote Docker Engine unless shared storage is provisioned or workspace archive streaming is implemented (tracked outside Step 17.2 as `HIGH-03`). Only single-host rootless deployments share the staging volume directly today.

---

## Execution Lifecycle, Audit & Orphan Cleanup (Step 17.3 Operational Hardening)

- **State Machine**: `queued -> creating -> running -> (cancelling ->) succeeded | failed | timed_out | cancelled`
  - **Monotonic State Transitions**: Both `SandboxExecutionManager` and Django `InternalSandboxExecutionRecordView` (`select_for_update()`) reject invalid backward transitions and keep terminal records (`succeeded`, `failed`, `timed_out`, `cancelled`) immutable (allowing only post-terminal `cleanup_status` settlement to `cleaned`/`cleanup_failed`).
  - **Audit Deduplication**: Django records `SecurityAuditEvent` rows only on initial creation or real status/cleanup transitions (`sandbox_execution_*`, `sandbox_cleanup_failed`), avoiding duplicates across polling retries.
- **Bounded Docker Log Streaming (`docker_client.py`)**:
  - `DockerEngineClient.stream_logs()` reads multiplexed Docker stdout/stderr frames (`follow=true`) concurrently with container wait via `IncrementalDockerLogDemuxer`, keeping memory strictly O(1) bounded without full-response HTTP buffering.
  - Enforces per-stream (`SANDBOX_MAX_OUTPUT_BYTES`, 64 KB default), combined (`SANDBOX_MAX_TOTAL_OUTPUT_BYTES`, 128 KB default), and raw stream read safety caps (`SANDBOX_LOG_STREAM_READ_CAP_BYTES`), redacts secrets (including truncated PEM blocks), appends explicit truncation notices inside the DB excerpt cap, and preserves partial output cleanly if a stream is interrupted or stalls past `SANDBOX_LOG_FLUSH_TIMEOUT_SECONDS`.
- **Atomic Concurrency Quotas & Fenced Leases**:
  - **Agent Runtime (`apps/agent-runtime/app/sandbox/quota.py`)**: Uses Redis DB 1 Lua scripts (`ACQUIRE_SANDBOX_SLOTS_LUA`, `RENEW_SANDBOX_SLOTS_LUA`, `RELEASE_SANDBOX_SLOTS_LUA`) backed by sorted sets (`nex:sandbox:slots:user:{user_id}` and `nex:sandbox:slots:global`) with score-based expiration pruning (`ZREMRANGEBYSCORE`) and owner-token fenced leases (`nex:sandbox:lease:{execution_id}` renewed periodically during execution). Fails closed (`503 SANDBOX_COORDINATION_UNAVAILABLE`) when Redis is unreachable and self-recovers crashed-worker slots upon lease expiry.
  - **Sandbox Controller (`apps/sandbox-controller/app/engine/manager.py`)**: Atomically checks and reserves both `SANDBOX_MAX_CONCURRENT_PER_USER` (default `4`) and `SANDBOX_MAX_CONCURRENT_EXECUTIONS` (default `8`) inside `self._lock` (returning HTTP `429` on saturation) and guarantees release on completion, failure, timeout, or cancellation.
- **Cleanup State, Durable State Store & Restart Recovery**: `pending -> cleaned | cleanup_failed` tracked in PostgreSQL `SandboxExecution` and persisted locally across restarts inside `<SANDBOX_STAGING_DIR>/.controller_state/` (`ExecutionStateStore`, atomic `0600` JSON files).
- **Reconciliation & Restart Preservation (`reconcile_orphans`)**:
  - Idempotently removes containers strictly matching `Labels["nex.managed"] == "true"` (never touching unrelated containers) when missing execution records, already terminal, exited (`salvaging` exit code & bounded logs first if active record existed), past timeout, or missing a valid Redis lease (`/api/v1/internal/sandbox/leases/{id}`), alongside stale `/sandbox-staging/<execution_id>` directories.
  - Preserves still-running managed containers that hold an active persisted record and valid lease across controller restarts (`preserved_active_containers`), automatically rehydrating state (`GET /executions/{id}`) and resuming supervision until completion and cleanup.
  - Handles Docker daemon unavailability gracefully without crashing startup.
- **Observability & Audit**:
  - FastAPI publishes full `sandbox.*` SSE lifecycle events (`queued`, `creating`, `started`, `completed`/`failed`/`timed_out`/`cancelled`, `cleaned`/`cleanup_failed`) streamed to the Run Detail **Code Sandbox** tab (`LOGS TRUNCATED` indicator) and `nex test --repo <UUID> --dispatch`.
- **Structured Test Result Intelligence (Step 17.4)**:
  - **Isolated Report Staging**: For JUnit-capable profiles (`pytest`, `vitest`, `node_test`), `sandbox-controller` stages an isolated per-execution directory at `/sandbox-staging/.reports/<execution_id>` and mounts it at `/nex-report` via Docker `VolumeOptions.Subpath=.reports/<execution_id>`, keeping `/workspace` read-only (`:ro`). `build_command_argv` injects native JUnit reporter flags alongside human-readable console output (`--junitxml=/nex-report/junit.xml` for pytest, `--reporter=default --reporter=junit --outputFile.junit=/nex-report/junit.xml` for vitest, `--test-reporter=spec --test-reporter=junit` for Node `--test`); `python_unittest` falls back cleanly to standard `unittest` stderr parsing.
  - **Hardened Parser (`app/engine/test_report.py`)**: Reads `/nex-report/junit.xml` using `lstat` + `O_NOFOLLOW` + regular-file verification (blocking container-created symlinks), enforces `SANDBOX_MAX_REPORT_BYTES` (512 KB default) prior to parsing, rejects `<!DOCTYPE` / `<!ENTITY` declarations before `ElementTree.fromstring()` to neutralize XXE/entity-expansion attacks, bounds failure list length (`SANDBOX_MAX_REPORT_FAILURES=25`) and per-failure tracebacks (`SANDBOX_MAX_FAILURE_TRACEBACK_CHARS=2048`), and scrubs secrets (`scrub_secrets` + Django `sanitize_test_report`).
  - **Honest Availability Statuses (No Fabricated Counts)**: Emits `StructuredTestReport` (`report_status`: `parsed | missing | malformed | oversized | unavailable`) on `SandboxExecutionResult`, Django `SandboxExecution.test_report` (migration `0002_sandboxexecution_test_report`), `TestWorkflow` `SummarizeTestResultsNode` (`result.test_report`), `sandbox.*` SSE `test_summary`, CLI `nex test`, and React `RunDetailPage.jsx` Code Sandbox UI (with expandable tracebacks), leaving raw `stdout_excerpt` / `stderr_excerpt` intact and keeping counts `null` whenever reports are missing, malformed, oversized, or unavailable.

### Deferred Production Readiness Scope

Production Linux worker deployment, live Linux AppArmor and rootless Docker verification, live remote Docker mTLS testing, and `HIGH-03` remote daemon workspace staging remain explicitly deferred to the dedicated production-hardening phase.

---

## Building, Pinning & Vulnerability Scanning Runtime Images

Build immutable sandbox runtime images cleanly before deploying:

```sh
docker build -t nex-sandbox-python:dev -f infrastructure/docker/sandbox-python/Dockerfile .
docker build -t nex-sandbox-node:dev -f infrastructure/docker/sandbox-node/Dockerfile .
docker build -t nex-sandbox-controller:dev -f apps/sandbox-controller/Dockerfile .
```

Scan images for CVEs and obtain immutable `@sha256:` digests for production (`SANDBOX_REQUIRE_IMAGE_DIGEST=true`):

```sh
docker scout cves nex-sandbox-python:dev
docker scout cves nex-sandbox-node:dev
docker inspect --format='{{index .RepoDigests 0}}' nex-sandbox-python:dev
```

## Coding Agent Workspace Bridge (Step 18.6)

- `sandbox-controller` mounts `coding_workspaces` / `coding_workspaces_prod` **read-only (`:ro`)** at `SANDBOX_CODING_WORKSPACE_ROOT=/coding-workspaces`.
- Requests specifying `workspace_source="coding_workspace"` require `workspace_mode="read_only"`, `coding_run_id == run_id`, backend `AgentRun.command == "coding"` ownership validation, and `.meta/<repo_uuid>/<run_id>.json` verification before staging a filtered clean-room copy into `/sandbox-staging/<execution_id>`.
