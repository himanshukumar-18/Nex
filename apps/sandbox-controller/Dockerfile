# NEX Sandbox Controller — Dockerfile (Step 17)
#
# Independent internal service responsible ONLY for validating, staging, and
# supervising disposable Docker sandbox containers via a narrow typed HTTP API.
# Never mounts user secrets, never executes untrusted repository code locally,
# and is never exposed publicly or directly to users.

FROM python:3.12.11-slim-bookworm AS builder

SHELL ["/bin/sh", "-e", "-c"]

WORKDIR /build

COPY apps/sandbox-controller/requirements.txt ./requirements.txt

RUN pip install \
        --no-cache-dir \
        --timeout 60 \
        --prefix=/install \
        -r requirements.txt

FROM python:3.12.11-slim-bookworm AS runtime

SHELL ["/bin/sh", "-e", "-c"]

COPY --from=builder /install /usr/local

RUN groupadd --system --gid 1001 nex \
    && useradd --system --uid 1001 --gid nex --no-create-home --shell /sbin/nologin nex \
    && mkdir -p /app /workspaces /sandbox-staging /tmp \
    && chown nex:nex /app /sandbox-staging

WORKDIR /app

COPY apps/sandbox-controller/ .

RUN chown -R nex:nex /app

# Default unprivileged user (override in dev Compose only when local host socket
# requires root GID ownership; in prod connect over mTLS or rootless socket).
USER nex

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

EXPOSE 8002

ENTRYPOINT ["uvicorn"]
CMD ["app.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8002", \
     "--workers", "1", \
     "--log-level", "info", \
     "--timeout-graceful-shutdown", "10"]
