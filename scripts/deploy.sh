#!/usr/bin/env bash
# Rebuild + redeploy the gateway stack with BUILD_SHA/BUILD_TIME actually
# populated (T81.3) — plain `docker compose up -d --build` leaves both
# "unknown" in /health forever, since docker-compose.yml's build args only
# get real values if the calling shell exports them first.
#
# Usage: docker/../scripts/deploy.sh [extra docker compose args...]
# Example: scripts/deploy.sh web-ssh-gateway mcp-server
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Ignore any external COMPOSE_PROJECT_DIRECTORY: relative binds in
# docker/docker-compose.yml (notably ./mcp-postgres/init.sql) must resolve
# under this checkout, never a stale worktree (issue #1297).
unset COMPOSE_PROJECT_DIRECTORY

export BUILD_SHA="$(git rev-parse HEAD)"
export BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

echo "BUILD_SHA=${BUILD_SHA}"
echo "BUILD_TIME=${BUILD_TIME}"

# Preflight: fail closed before any up if the init script is missing or
# resolves outside this checkout (e.g. a directory planted by an earlier
# auto-created bind). Never let Docker create it.
if ! test -f "$ROOT/docker/mcp-postgres/init.sql"; then
  echo "mcp-postgres init.sql missing or not a regular file: $ROOT/docker/mcp-postgres/init.sql" >&2
  exit 1
fi
INIT_REALPATH="$(realpath "$ROOT/docker/mcp-postgres/init.sql")"
case "$INIT_REALPATH" in
  "$ROOT"/docker/*) ;;
  *) echo "mcp-postgres init.sql resolves outside $ROOT/docker: $INIT_REALPATH" >&2; exit 1 ;;
esac

docker compose --project-directory "$ROOT/docker" -p web-ssh-gateway -f docker/docker-compose.yml up -d --build "$@"
