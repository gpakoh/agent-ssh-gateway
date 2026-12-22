# agent-ssh-gateway — Hardened Docker Image
FROM python:3.12-slim
LABEL description="agent-ssh-gateway — SSH control plane"

# Security: Install only necessary packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# git (used by the workspace git tools in app/workspace/git.py) inspects
# host-bound project trees that are mostly root-owned while the gateway runs
# as uid 1000: git's ownership check would refuse them ("dubious ownership").
# The adapter scrubs the subprocess env (no HOME, no GIT_CONFIG_*), so the
# exception lives in system config, which git reads regardless of env.
RUN git config --system --add safe.directory '*'

# Security: Create non-root user with restricted shell
RUN groupadd -r -g 1000 appuser && \
    useradd -r -u 1000 -g appuser -d /app -s /sbin/nologin appuser

# Set working directory
WORKDIR /app

# Security: Install Python dependencies from frozen lockfile
COPY pyproject.toml uv.lock ./
RUN python -m pip install --default-timeout=120 --no-cache-dir uv && \
    uv sync --frozen --no-dev --no-install-project && \
    rm -rf /root/.cache/pip /root/.cache/uv
ENV PATH="/app/.venv/bin:$PATH"

# Security: Copy application with proper ownership
COPY --chown=appuser:appuser app/ ./app/

# Copy SDK for download endpoint
COPY --chown=appuser:appuser sdk/ ./sdk/

# Copy Alembic for database migrations
COPY --chown=appuser:appuser alembic.ini ./alembic.ini
COPY --chown=appuser:appuser alembic/ ./alembic/

# Copy the authenticated black-box smoke check deploy-from-registry.sh
# runs (via `docker exec`) after a real deploy -- P1 BLOCKER audit
# finding: the only prior post-deploy check was this image's own
# HEALTHCHECK below, proving process readiness, not that the real
# authenticated API surface works. Only this one script, not the whole
# scripts/ directory -- most of it is MCP-specific and not meaningful
# (or importable, given this image's leaner dependency set) here.
COPY --chown=appuser:appuser scripts/gateway_black_box_smoke.py ./scripts/gateway_black_box_smoke.py
COPY --chown=appuser:appuser scripts/coordination_browser_smoke.py ./scripts/coordination_browser_smoke.py
COPY --chown=appuser:appuser scripts/ensure-agent-known-host.py ./scripts/ensure-agent-known-host.py

# Source trees and the virtualenv are already installed with safe read/execute
# modes, and COPY --chown grants ownership of shipped source files. Avoid
# recursively rewriting every virtualenv inode on each image rebuild.
# Only runtime-writable paths need explicit ownership. /tmp retains its
# standard root-owned sticky permissions.
RUN mkdir -p /app/ssh_keys /app/logs /app/data && \
    chown appuser:appuser /app/ssh_keys /app/logs /app/data && \
    chmod 700 /app/ssh_keys

# Switch to non-root user
USER appuser

# Build-time proof: non-root can import locked dependencies and create files
# only in explicitly writable image directories, before any image is published.
RUN python -c "import fastapi, tempfile; [tempfile.TemporaryFile(dir=d).close() for d in ('/app/ssh_keys', '/app/logs', '/app/data')]"

# Volatile provenance belongs after every RUN/COPY, including build smoke.
# ARG values also affect subsequent RUN cache keys, even before ENV.
# BUILD_TIME is a deterministic function of the commit (the CI passes
# github.sha), not a wall-clock timestamp: a rerun of the same SHA must
# reproduce the identical image ID, or the immutable SHA-tag guard in
# scripts/ci-docker-push-pinned.sh refuses publication.
ARG BUILD_SHA
ARG BUILD_TIME
ENV BUILD_SHA=${BUILD_SHA}
ENV BUILD_TIME=${BUILD_TIME}

# Security: Read-only filesystem (except /tmp and /app/logs)
VOLUME ["/tmp", "/app/logs", "/app/data"]

# Health check
# /health always answers HTTP 200 (its body carries status/ready for callers
# to interpret) -- a plain urlopen() only proves the process accepted a
# connection, not that Redis/Postgres/SSH are actually working, so a
# deployment could sit "healthy" while genuinely degraded. Parse the body
# and only pass when status == "ok" (M17).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import json, sys, urllib.request; d = json.load(urllib.request.urlopen('http://localhost:8085/health', timeout=4)); sys.exit(0 if d.get('status') == 'ok' else 1)"

# Expose port
EXPOSE 8085

# Security: Drop all capabilities and run
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8085", "--proxy-headers"]
