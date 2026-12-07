# NEX Disposable Code Sandbox — Hardened Node.js Runtime Image
#
# Built strictly for executing untrusted JavaScript/frontend tests inside an
# isolated, ephemeral, non-root, read-only, network-disabled container.

FROM node:20.19.0-alpine3.21 AS runtime

SHELL ["/bin/sh", "-e", "-c"]

# Install pinned Vitest CLI cleanly without keeping npm caches or network utilities.
RUN npm install -g --no-audit --no-fund "vitest@3.0.6" \
    && npm cache clean --force \
    && rm -rf /root/.npm /tmp/* \
    && delgroup node 2>/dev/null || true \
    && addgroup -S -g 10001 sandbox \
    && adduser -S -u 10001 -G sandbox -H -s /sbin/nologin sandbox \
    && mkdir -p /workspace /tmp \
    && chown sandbox:sandbox /workspace \
    && chmod 0555 /workspace

WORKDIR /workspace

USER 10001:10001

ENV NODE_ENV=test \
    CI=true \
    HOME=/tmp \
    TMPDIR=/tmp \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    NO_COLOR=1

ENTRYPOINT []
CMD ["node", "--version"]
