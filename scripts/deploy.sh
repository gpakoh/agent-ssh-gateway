#!/usr/bin/env bash
# Rebuild + redeploy the gateway stack with BUILD_SHA/BUILD_TIME actually
# populated (T81.3) — plain `docker compose up -d --build` leaves both
# "unknown" in /health forever, since docker-compose.yml's build args only
# get real values if the calling shell exports them first.
#
# Usage: docker/../scripts/deploy.sh [extra docker compose args...]
# Example: scripts/deploy.sh web-ssh-gateway mcp-server
set -euo pipefail

ROOT="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# Ignore any external COMPOSE_PROJECT_DIRECTORY: relative binds in
# docker/docker-compose.yml (notably ./mcp-postgres/init.sql) must resolve
# under this checkout, never a stale worktree (issue #1297).
unset COMPOSE_PROJECT_DIRECTORY

export BUILD_SHA="$(git rev-parse HEAD)"
export BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

echo "BUILD_SHA=${BUILD_SHA}"
echo "BUILD_TIME=${BUILD_TIME}"

# Preflight: fail closed before any up if a bind source is missing or has
# the wrong type (e.g. a directory planted by an earlier auto-created bind).
# Never let Docker create it. $ROOT/docker is the pinned project directory,
# so relative sources in docker/docker-compose.yml resolve here. $ROOT is
# physical (cd -P), so the containment comparison below cannot
# false-positive on symlinked ancestors.
check_bind_file() {
  local path="$1"
  if ! test -f "$path"; then
    echo "bind source missing or not a regular file: $path" >&2
    exit 1
  fi
  local resolved
  resolved="$(realpath "$path")"
  case "$resolved" in
    "$ROOT"/docker/*|"$ROOT"/projects.yaml) ;;
    *) echo "bind source resolves outside this checkout: $resolved" >&2; exit 1 ;;
  esac
}
check_bind_file "$ROOT/docker/mcp-postgres/init.sql"
# projects.yaml is the default (PROJECTS_YAML_PATH unset) bind source for
# mcp-server, mcp-oauth and web-ssh-gateway.
if [ -z "${PROJECTS_YAML_PATH:-}" ]; then
  check_bind_file "$ROOT/projects.yaml"
fi

# Extra args go before the pinned flags: docker compose takes the last
# occurrence of -p/-f/--project-directory, so trailing "$@" could override
# the pin. Reject any attempt to override it directly instead.
for arg in "$@"; do
  case "$arg" in
    -p|--project|-p=*|--project=*) echo "extra args must not override the pinned compose project" >&2; exit 1 ;;
    --project-directory|--project-directory=*) echo "extra args must not override the pinned project directory" >&2; exit 1 ;;
    -f|--file|-f=*|--file=*) echo "extra args must not override the pinned compose file" >&2; exit 1 ;;
  esac
done
docker compose --project-directory "$ROOT/docker" -p web-ssh-gateway -f docker/docker-compose.yml up -d --build "$@"
