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
| Seccomp | Custom allowlist (`seccomp.json`) | `SCMP_ACT_ERRNO` default-deny; blocks `mount`, `ptrace`, `unshare`, `setns`, `bpf`, `kexec_load`, `keyctl`, `pivot_root`, `chroot`, `io_uring_*`, kernel module ops |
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

- `SANDBOX_REQUIRE_SECCOMP=true`: Enforced everywhere (fails closed if missing).
- `SANDBOX_REQUIRE_APPARMOR=false` (dev/macOS default) / `true` (recommended on Linux AppArmor hosts): Fails closed with `SANDBOX_SECURITY_CAPABILITY_MISSING` if enabled on a host lacking AppArmor.
- `SANDBOX_REQUIRE_ROOTLESS=false` (dev/macOS default) / `true` (recommended for multi-tenant Linux production with rootless Docker daemon).
- **Socket Boundary in Local Dev vs Production**:
  - In `docker-compose.yml` (local Docker Desktop), `/var/run/docker.sock` has mode `0660 root:root`, so `sandbox-controller` uses scoped socket access with dropped network egress (`internal` network only) while `backend` and `agent-runtime` never mount the Docker socket.
  - In production (`docker-compose.prod.yml`), point `SANDBOX_DOCKER_HOST=tcp://<isolated-rootless-docker-host>:2376` with mTLS (`SANDBOX_DOCKER_TLS_VERIFY=true`) to remove local host Docker socket mounting entirely.

---

## Execution Lifecycle, Audit & Orphan Cleanup

- **State Machine**: `queued -> creating -> running -> (cancelling ->) succeeded | failed | timed_out | cancelled`
- **Cleanup State**: `pending -> cleaned | cleanup_failed` tracked in PostgreSQL `SandboxExecution`.
- **Reconciliation**:
  - Automatic `try/finally` removal of containers (`force=True&v=True`) and `/sandbox-staging/<execution_id>` after every run.
  - Startup sweep and `POST /api/v1/sandbox/reconcile` remove any containers matching label `nex.managed=true` left behind by crashes plus stale staging directories exceeding `SANDBOX_ORPHAN_MAX_AGE_SECONDS`.
- **Observability & Audit**:
  - Django PostgreSQL model `apps.sandbox.models.SandboxExecution` stores bounded, secret-redacted `stdout_excerpt`/`stderr_excerpt`, resource metrics, and audited `security_profile`.
  - Security transitions emit `SecurityAuditEvent` rows (`sandbox_execution_*`, `sandbox_cleanup_failed`).
  - FastAPI publishes `sandbox.*` SSE events streamed cleanly to the Run Detail **Code Sandbox** tab and `nex test --repo <UUID> --dispatch`.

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
