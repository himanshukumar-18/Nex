# NEX Disposable Code Sandbox — Hardened Python Runtime Image
#
# Built strictly for executing untrusted repository tests and static checks
# inside an isolated, ephemeral, non-root, read-only container.
#
# Security design:
#   - Pinned base tag (python:3.12.11-slim-bookworm) matching NEX Python runtime
#   - Dedicated unprivileged UID/GID 10001:10001 (never UID 0 / root)
#   - Minimal Python test/lint toolchain only (no curl, wget, ssh, git, docker)
#   - Designed to run under:
#       read_only=True, cap_drop=ALL, no-new-privileges, seccomp allowlist,
#       network_mode=none, bounded tmpfs (/tmp) and isolated workspace (/workspace)

FROM python:3.12.11-slim-bookworm AS builder

SHELL ["/bin/sh", "-e", "-c"]

WORKDIR /build

RUN pip install --no-cache-dir --timeout 60 --prefix=/install \
    "pytest==8.3.4" \
    "pytest-timeout==2.3.1" \
    "ruff==0.8.6"

FROM python:3.12.11-slim-bookworm AS runtime

SHELL ["/bin/sh", "-e", "-c"]

COPY --from=builder /install /usr/local

# Remove unneeded SUID/SGID binaries and create fixed unprivileged sandbox user.
RUN find /usr /bin -xdev \( -perm -4000 -o -perm -2000 \) -exec chmod -s {} + 2>/dev/null || true \
    && groupadd --system --gid 10001 sandbox \
    && useradd --system --uid 10001 --gid sandbox --no-create-home --shell /usr/sbin/nologin sandbox \
    && mkdir -p /workspace /tmp \
    && chown sandbox:sandbox /workspace \
    && chmod 0555 /workspace

WORKDIR /workspace

USER 10001:10001

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONDONTWRITEBYTECODE_CACHE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    TMPDIR=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    RUFF_CACHE_DIR=/tmp/.ruff_cache \
    PYTEST_ADDOPTS="-o cache_dir=/tmp/.pytest_cache"

# Never auto-launch arbitrary services when idle; explicit argv is always supplied.
ENTRYPOINT []
CMD ["python3", "--version"]
