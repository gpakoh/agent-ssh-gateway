#!/usr/bin/env bash
# Pull the latest CI-built web-ssh-gateway/mcp-server images, redeploy,
# smoke-test, and roll back to the last known-good digest if the smoke
# check fails. Mirrors quart-core's infra-quart/scripts/deploy-quart-core.sh.
#
# Deploys and records state by *digest* (repo@sha256:...), never by the
# floating :latest tag — if :latest gets overwritten by a bad push before
# a rollback is needed, rolling back to ":latest" would just redeploy the
# same bad image again. A digest reference is immutable regardless of
# what :latest currently points to.
#
# This is the CI/registry deploy path (docker compose pull && up). For
# local dev iteration, use scripts/deploy.sh instead (builds from source,
# no rollback tracking).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

# An explicit manual CI mode, not a second release or an operator env
# setting. Capture the typed dispatch inputs before sourcing runtime config.
ACTIVATE_VERIFIER_OVERLAY=false
if [ "$#" -ne 0 ]; then
  if [ "$#" -ne 1 ] || [ "$1" != "--activate-verifier-overlay" ]; then
    echo "Unsupported deploy argument" >&2
    exit 1
  fi
  ACTIVATE_VERIFIER_OVERLAY=true
fi
readonly ACTIVATE_VERIFIER_OVERLAY
# Preserve the build job's exact image ID before reading operator env.
readonly CI_EXPECTED_EXECUTOR_ID="${EXPECTED_SSHD_IMAGE_ID:-}"
if $ACTIVATE_VERIFIER_OVERLAY; then
  readonly ACTIVATION_EXPECTED_SHA="${MANUAL_RELEASE_EXPECTED_SHA:?expected exact release SHA}"
  readonly ACTIVATION_IMAGE="${VERIFIER_OVERLAY_ACTIVATION_IMAGE:-}"
  readonly ACTIVATION_BASE="${VERIFIER_OVERLAY_ACTIVATION_BASE:-}"
fi

# WEB_SSH_GATEWAY_REPO / MCP_SERVER_REPO name the real registry host —
# never hardcoded here (this script is tracked in a public repo). Real
# values live in the gitignored docker/.env, same place
# docker-compose.yml's own real secrets (API_KEY, JWT_SECRET, ...) live;
# `set -a` exports everything .env defines so both this script's own
# variables and the `docker compose` calls below see them.
if [ -f docker/.env ]; then
  set -a
  # shellcheck disable=SC1091
  source docker/.env
  set +a
fi

# Operator-controlled opt-in for the independent Quart Media API. Never let a
# custom Compose override bypass the reviewed overlay or its secret preflight.
if $ACTIVATE_VERIFIER_OVERLAY && [ -n "${COMPOSE:-}" ]; then
  echo "Verifier overlay activation requires the standard Compose project" >&2
  exit 1
fi
# Pin the Compose project directory to this checkout's docker/ so relative
# binds (notably ./mcp-postgres/init.sql) resolve here, never under an
# external COMPOSE_PROJECT_DIRECTORY / stale worktree (issue #1297).
unset COMPOSE_PROJECT_DIRECTORY
BASE_COMPOSE="docker compose --project-directory $ROOT/docker -p web-ssh-gateway -f docker/docker-compose.yml"
# A caller-supplied COMPOSE is operator-owned and would bypass the pinned
# --project-directory above: relative binds would resolve against the
# caller's cwd / COMPOSE_PROJECT_DIRECTORY instead of this checkout
# (issue #1297). Every overlay in this script is built from BASE_COMPOSE,
# so refuse any external override outright.
if [ -n "${COMPOSE:-}" ]; then
  echo "custom COMPOSE override is not allowed; overlays are built from the pinned BASE_COMPOSE" >&2
  exit 1
fi
# ComfyUI is a host-specific, optional checkout. Keep its mount out of the
# generic public Compose and preserve the overlay in every rollback path.
COMFYUI_CONFIG_OVERLAY_ENABLED="${COMFYUI_CONFIG_OVERLAY_ENABLED:-false}"
COMFYUI_REGISTRY_ARGS=()
case "$COMFYUI_CONFIG_OVERLAY_ENABLED" in
  true)
    if [ -n "${COMPOSE:-}" ]; then
      echo "ComfyUI config overlay: NO-GO (custom COMPOSE override is not allowed)" >&2
      exit 1
    fi
    if [[ "${MCP_COMFYUI_CONFIG_ROOT:-}" != /* ]] ||
       [[ "$MCP_COMFYUI_CONFIG_ROOT" == *$'\n'* ]] ||
       [[ "$MCP_COMFYUI_CONFIG_ROOT" == *','* ]]; then
      echo "ComfyUI config overlay: NO-GO (invalid checkout root)" >&2
      exit 1
    fi
    export MCP_COMFYUI_CONFIG_ROOT
    BASE_COMPOSE="$BASE_COMPOSE -f docker/compose.comfyui-config.example.yml"
    COMFYUI_REGISTRY_ARGS=(--comfyui-config-root "$MCP_COMFYUI_CONFIG_ROOT")
    ;;
  false) ;;
  *)
    echo "ComfyUI config overlay: NO-GO (toggle must be true or false)" >&2
    exit 1
    ;;
esac
SITE_MEDIA_OVERLAY_ENABLED="${SITE_MEDIA_OVERLAY_ENABLED:-false}"
case "$SITE_MEDIA_OVERLAY_ENABLED" in
  true)
    export MEDIA_API_BASE_URL=http://media-processing:8091
    COMPOSE="$BASE_COMPOSE -f docker/site-media.compose.yml"
    # Validates a redacted, exact Compose model before any image pull or
    # container replacement. Never logs rendered credentials.
    python3 "$ROOT/scripts/site_media_preflight.py" || exit 1
    ;;
  false)
    COMPOSE="$BASE_COMPOSE"
    ;;
  *)
    echo "Media overlay: NO-GO (SITE_MEDIA_OVERLAY_ENABLED must be true or false)" >&2
    exit 1
    ;;
esac

# Persistent, operator-only LXC SSH target mounts.  The opt-in belongs in
# docker/.env because CI invokes this script afresh on every rollout; a one-off
# `docker compose -f ...` command would be lost at the next deploy/rollback.
# Fail before any image pull or container replacement when local credentials
# are missing or unexpectedly readable by other host users.
SSH_TARGETS_OVERLAY_ENABLED="${SSH_TARGETS_OVERLAY_ENABLED:-false}"
case "$SSH_TARGETS_OVERLAY_ENABLED" in
  true)
    # The CI deploy job runs inside its OWN container and intentionally
    # does not bind the operator's private host keys into that job. Thus
    # host paths in docker/.env cannot be stat'ed from this shell. Inspect
    # them on the Docker HOST through the already-running, pinned MCP image
    # in a disposable networkless/read-only verifier instead.
    for variable in MCP_SSH_TARGETS_CONFIG_SOURCE MCP_SSH_LXC103_KEY_SOURCE MCP_SSH_LXC104_KEY_SOURCE; do
      source_file="${!variable:-}"
      if [[ "$source_file" != /* ]] || [[ "$source_file" == *$'\n'* ]]; then
        echo "SSH targets overlay: NO-GO (non-absolute or malformed $variable)" >&2
        exit 1
      fi
    done
    operator_dir="${MCP_SSH_TARGETS_CONFIG_SOURCE%/*}"
    if [ "$operator_dir" = "/" ] ||
       [ "$MCP_SSH_LXC103_KEY_SOURCE" != "$operator_dir/keys/lxc103" ] ||
       [ "$MCP_SSH_LXC104_KEY_SOURCE" != "$operator_dir/keys/lxc104" ]; then
      echo "SSH targets overlay: NO-GO (keys must share exact operator config directory)" >&2
      exit 1
    fi
    live_mcp_image_id=$(docker inspect -f '{{.Image}}' mcp-oauth 2>/dev/null) || {
      echo "SSH targets overlay: NO-GO (live MCP image unavailable)" >&2
      exit 1
    }
    if [[ ! "$live_mcp_image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
      echo "SSH targets overlay: NO-GO (live MCP image identity invalid)" >&2
      exit 1
    fi
    if ! timeout --signal=TERM --kill-after=5s 120s \
        docker run --rm --pull never --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --user 1000:1000 \
        --mount "type=bind,source=$operator_dir,target=/operator-ssh-targets,readonly" \
        --entrypoint python "$live_mcp_image_id" -c '
import os
import stat
from pathlib import Path

root = Path("/operator-ssh-targets")
def check(path, *, uid=None, exact_mode=None):
    entry = (root / path).lstat()
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise ValueError("not a regular singleton file")
    if uid is not None and entry.st_uid != uid:
        raise ValueError("incorrect owner")
    if exact_mode is not None and stat.S_IMODE(entry.st_mode) != exact_mode:
        raise ValueError("incorrect permissions")
    if not os.access(root / path, os.R_OK):
        raise ValueError("unreadable input")
    return entry

config = check("targets.json")
if stat.S_IMODE(config.st_mode) & 0o022:
    raise ValueError("writable configuration")
check("keys/lxc103", uid=1000, exact_mode=0o600)
check("keys/lxc104", uid=1000, exact_mode=0o600)
' >/dev/null 2>&1; then
      echo "SSH targets overlay: NO-GO (host operator input missing or unsafe)" >&2
      exit 1
    fi
    COMPOSE="$COMPOSE -f docker/compose.ssh-targets.example.yml"
    if ! $COMPOSE config -q >/dev/null 2>&1; then
      echo "SSH targets overlay: NO-GO (Compose configuration invalid)" >&2
      exit 1
    fi
    ;;
  false)
    ;;
  *)
    echo "SSH targets overlay: NO-GO (SSH_TARGETS_OVERLAY_ENABLED must be true or false)" >&2
    exit 1
    ;;
esac

# Persistent private MCP attachment, selected only by operator env.
# Refuse partial configuration before replacing any production container.
PRIVATE_MCP_NETWORK="${MCP_STREAMABLE_HTTP_MACVLAN_NETWORK:-}"
PRIVATE_MCP_FULL_BRIDGE_ENABLED="${MCP_PRIVATE_FULL_BRIDGE_ENABLED:-false}"
case "$PRIVATE_MCP_FULL_BRIDGE_ENABLED" in
  true|false) ;;
  *) echo "Private MCP full Bearer profile: NO-GO (MCP_PRIVATE_FULL_BRIDGE_ENABLED must be true or false)" >&2; exit 1 ;;
esac
if [ "$PRIVATE_MCP_FULL_BRIDGE_ENABLED" = "true" ] && [ -z "$PRIVATE_MCP_NETWORK" ] &&
   { [ -n "${MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS:-}" ] ||
     [ -n "${MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP:-}" ]; }; then
  echo "Private MCP full Bearer profile: NO-GO (trusted-IP settings require the private macvlan listener; clear them for host-proxy mode)" >&2
  exit 1
fi
PRIVATE_MCP_BASE_COMPOSE="$COMPOSE"
PRIVATE_MCP_PREVIOUS_ATTACHMENT=""
PRIVATE_MCP_TARGET_OWNER=""
PRIVATE_MCP_ROLLBACK_OVERLAY=""
PRIVATE_MCP_ROLLBACK_OWNER=""
if [ -n "$PRIVATE_MCP_NETWORK" ] ||
   [ -n "${MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS:-}" ] ||
   [ -n "${MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP:-}" ] ||
   [ "${MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE:-readonly}" != "readonly" ]; then
  PRIVATE_MCP_PLAN=$(python3 "$ROOT/scripts/private_mcp_network_preflight.py" --attachment-plan) || exit 1
  read -r PRIVATE_MCP_PREVIOUS_ATTACHMENT PRIVATE_MCP_TARGET_OWNER <<< "$PRIVATE_MCP_PLAN"
  case "$PRIVATE_MCP_TARGET_OWNER" in
    mcp-server) COMPOSE="$COMPOSE -f docker/compose.private-mcp.example.yml" ;;
    mcp-oauth) COMPOSE="$COMPOSE -f docker/compose.private-mcp-shared.example.yml" ;;
    *) echo "Private MCP network: NO-GO (invalid target)" >&2; exit 1 ;;
  esac
  # Only the forward rollout receives administrative credentials/mounts.
  # Rollback intentionally reconstructs the original network-only overlay,
  # which the previous immutable MCP image understands.
  if [ "$PRIVATE_MCP_FULL_BRIDGE_ENABLED" = "true" ]; then
    if [ "$PRIVATE_MCP_TARGET_OWNER" != "mcp-server" ]; then
      echo "Private MCP full Bearer profile: NO-GO (requires mcp-server listener)" >&2
      exit 1
    fi
    COMPOSE="$COMPOSE -f docker/compose.private-mcp-full.example.yml"
  fi
  PRIVATE_MCP_ROLLBACK_OWNER="$PRIVATE_MCP_PREVIOUS_ATTACHMENT"
  case "$PRIVATE_MCP_PREVIOUS_ATTACHMENT" in
    mcp-server) PRIVATE_MCP_ROLLBACK_OVERLAY="docker/compose.private-mcp.example.yml" ;;
    mcp-oauth)
      if [ "$PRIVATE_MCP_TARGET_OWNER" = "mcp-oauth" ]; then
        PRIVATE_MCP_ROLLBACK_OVERLAY="docker/compose.private-mcp-shared.example.yml"
      else
        # A requested privilege reduction must never be undone by rollback.
        # Restore the authenticated base stack, not the former elevated listener.
        PRIVATE_MCP_ROLLBACK_OWNER="none"
      fi
      ;;
    none) ;;
    *) echo "Private MCP network: NO-GO (invalid previous attachment)" >&2; exit 1 ;;
  esac
  if ! $COMPOSE config -q >/dev/null 2>&1; then
    echo "Private MCP network: NO-GO (invalid Compose configuration)" >&2
    exit 1
  fi
elif [ "$PRIVATE_MCP_FULL_BRIDGE_ENABLED" = "true" ]; then
  # Host-proxy full mode: no macvlan, no trusted-IP listener. The host
  # owns MCP_BIND_HOST and mcp-private-proxy forwards to the loopback
  # publish. The full overlay itself carries no network attachment, so it
  # applies directly on the base stack; rollback restores the base stack
  # (no rollback overlay is recorded), which is the safe profile.
  if [ "${MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE:-readonly}" != "readonly" ]; then
    echo "Private MCP full Bearer profile: NO-GO (host-proxy mode requires MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE=readonly)" >&2
    exit 1
  fi
  COMPOSE="$COMPOSE -f docker/compose.private-mcp-full.example.yml"
  if ! $COMPOSE config -q >/dev/null 2>&1; then
    echo "Private MCP full Bearer profile: NO-GO (invalid Compose configuration)" >&2
    exit 1
  fi
fi

GATEWAY_REPO="${WEB_SSH_GATEWAY_REPO:?set WEB_SSH_GATEWAY_REPO in docker/.env}"
MCP_REPO="${MCP_SERVER_REPO:?set MCP_SERVER_REPO in docker/.env}"
# CI publishes the executor next to the gateway artifact.
SSHD_REPO="${SSH_GATEWAY_SSHD_REPO:-${GATEWAY_REPO%/*}/ssh-gateway-sshd}"
# glibc verifier executor, published next to the Alpine executor.
GLIBC_SSHD_REPO="${SSH_GATEWAY_GLIBC_SSHD_REPO:-${GATEWAY_REPO%/*}/ssh-gateway-sshd-glibc}"
# CI's deploy job passes DEPLOY_SHA=${{ github.sha }}, the exact commit
# that passed every other job and triggered this deploy -- build-and-push
# already tags images with both :latest and :$DEPLOY_SHA. Deploying the
# SHA tag instead of resolving :latest's digest at pull time is
# defense-in-depth alongside ci.yml's own top-level `concurrency:` block
# (which now serializes master runs of the whole workflow): without
# DEPLOY_TAG, `docker compose pull` + a fresh `docker inspect ...:latest`
# moments later could still observe a different image than the one that
# triggered this specific run (e.g. a manual re-run/workflow_dispatch
# replay) -- silently deploying the wrong commit without either deploy
# run failing or even noticing. :latest is kept as the fallback for
# manual/local invocation, where no DEPLOY_SHA exists.
DEPLOY_TAG="${DEPLOY_SHA:-latest}"
# CI must provide a private, dedicated deployment-state mount. The legacy
# host-checkout .state (historically 0777/0666) is NOT trusted or migrated.
STATE_DIR="${DEPLOY_STATE_DIR:-$ROOT/.state}"
STATE_FILE="$STATE_DIR/web-ssh-gateway-deploy.json"
# Fail before Docker pulls/migrations when rollback identity is uncertain.
python3 "$ROOT/scripts/deploy_state.py" preflight "$STATE_DIR"

# The standard Compose stack attaches BOTH SSH executors to the existing
# proxy-parser worker bridge. A missing/misnamed external network makes
# Compose reject not just the new rollout but also the subsequent rollback.
# Validate it before pulling images, changing containers, or migrations.
# COMPOSE is always derived from the pinned BASE_COMPOSE (external
# overrides are rejected above), so the standard stack always applies.
if [[ "$COMPOSE" == "$BASE_COMPOSE"* ]]; then
  bash "$ROOT/scripts/deploy-proxy-network-preflight.sh"
fi

log() { echo "[$(date -Is)] $*"; }

image_id() {
  docker inspect --format '{{.Image}}' "$1" 2>/dev/null || echo ""
}

repo_digest() {
  docker inspect --format '{{index .RepoDigests 0}}' "$1" 2>/dev/null || echo ""
}

dump_health_failure_diagnostics() {
  local name="$1" container="$2"

  # /health is intentionally public and bounded to non-sensitive component
  # state/failure classes. Capture it before rollback destroys the failed
  # generation so a deploy failure says *which* dependency degraded instead
  # of only "status=unhealthy". Keep this narrow to the gateway because the
  # other services expose synthetic/authenticated health surfaces whose
  # bodies are not suitable for unconditional CI logging.
  if [ "$container" = "web-ssh-gateway" ]; then
    # The application may never bind its HTTP port. Inspect only fixed lifecycle
    # fields before rollback, never State.Error, probe output, logs or Config.Env.
    local snapshot health_json
    local state_pattern='^(created|running|paused|restarting|removing|exited|dead)\|(true|false)\|-?[0-9]+\|[0-9]+\|(none|starting|healthy|unhealthy)\|[0-9]+\|(-?[0-9]+,){0,5}$'
    if snapshot=$(timeout -k 2 8 docker inspect --format \
      '{{.State.Status}}|{{.State.OOMKilled}}|{{.State.ExitCode}}|{{.RestartCount}}|{{if .State.Health}}{{.State.Health.Status}}|{{.State.Health.FailingStreak}}|{{range .State.Health.Log}}{{.ExitCode}},{{end}}{{else}}none|0|{{end}}' \
      "$container" 2>/dev/null) && [[ "$snapshot" =~ $state_pattern ]]; then
      echo "  $name lifecycle (status|oom|exit|restarts|health|streak|probe exits): $snapshot"
    else
      echo "  $name lifecycle: unavailable"
    fi
    health_json=$(timeout -k 2 8 docker exec "$container" python3 -c \
      "import json, urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8085/health', timeout=4)); print(json.dumps(d, sort_keys=True, separators=(',', ':')))" \
      2>/dev/null) || health_json=""
    if [ -n "$health_json" ]; then
      echo "  $name health detail: $health_json"
    else
      echo "  $name health detail: unavailable"
    fi
  fi
}

# Docker's 30s HEALTHCHECK cadence can lag an application that has just become
# ready under runner contention. This is only evidence for a bounded grace
# period, never permission to skip Docker's own health verdict.
gateway_api_reports_ready() {
  local container="$1"
  docker exec "$container" python3 -c \
    "import json, sys, urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8085/health', timeout=4)); sys.exit(0 if d.get('status') == 'ok' and d.get('ready') is True else 1)" \
    >/dev/null 2>&1
}

wait_docker_health() {
  local name="$1" container="$2" timeout="$3"
  echo -n "  $name: "
  local start
  start=$(date +%s)
  while true; do
    local status
    status=$(docker inspect --format '{{.State.Health.Status}}' "$container" 2>/dev/null || echo "missing")
    if [ "$status" = "healthy" ]; then
      if [ "$container" = "ssh-gateway-sshd" ] || [ "$container" = "ssh-gateway-agent-sshd" ]; then
        local memory_bytes
        memory_bytes=$(docker inspect --format '{{.HostConfig.Memory}}' "$container" 2>/dev/null || echo "0")
        if ! [[ "$memory_bytes" =~ ^[0-9]+$ ]] || (( memory_bytes < 17179869184 )); then
          echo "FAIL (memory ceiling=${memory_bytes:-unknown}, required>=17179869184)"
          return 1
        fi
      fi
      echo "OK"
      return 0
    fi
    if (( $(date +%s) - start >= timeout )); then
      # A recently-ready gateway may still be awaiting Docker's next
      # 30-second health sample. Give exactly one bounded sample window,
      # but only when the authenticated-independent API body says ready.
      # All other containers and missing/unknown states fail immediately.
      if [ "$container" = "web-ssh-gateway" ] &&
         { [ "$status" = "unhealthy" ] || [ "$status" = "starting" ]; } &&
         gateway_api_reports_ready "$container"; then
        local grace_start
        grace_start=$(date +%s)
        while (( $(date +%s) - grace_start < 36 )); do
          sleep 2
          status=$(docker inspect --format '{{.State.Health.Status}}' "$container" 2>/dev/null || echo "missing")
          if [ "$status" = "healthy" ]; then
            echo "OK (Docker health confirmed after late API readiness)"
            return 0
          fi
          if [ "$status" != "starting" ] && [ "$status" != "unhealthy" ]; then
            break
          fi
        done
      fi
      echo "FAIL (status=$status after ${timeout}s)"
      dump_health_failure_diagnostics "$name" "$container"
      return 1
    fi
    sleep 2
  done
}

verify_oauth_docker_socket() {
  local mount version
  # The Actions job's Docker CLI may work even when its temporary socket
  # was mistakenly bound into the long-lived OAuth service. Inspect the
  # daemon's actual mount, then probe it as the configured container user.
  if ! mount=$(timeout 15s docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/run/docker.sock"}}{{.Type}}|{{.Source}}{{end}}{{end}}' mcp-oauth 2>/dev/null); then
    echo "  mcp-oauth Docker mount: FAIL (inspect unavailable)"
    return 1
  fi
  case "$mount" in
    "bind|/run/docker.sock"|"bind|/var/run/docker.sock") ;;
    *)
      echo "  mcp-oauth Docker mount: FAIL (not the permanent host socket)"
      return 1
      ;;
  esac
  if ! version=$(timeout 15s docker exec mcp-oauth docker version --format '{{.Server.Version}}' 2>/dev/null) || [ -z "$version" ]; then
    echo "  mcp-oauth Docker server: FAIL (unavailable)"
    return 1
  fi
  echo "  mcp-oauth Docker mount and server: OK"
}

smoke() {
  local expected_sha="${1:-$DEPLOY_TAG}"
  local ok=true
  wait_docker_health "ssh-gateway-sshd" ssh-gateway-sshd 120 || ok=false
  wait_docker_health "ssh-gateway-agent-sshd" ssh-gateway-agent-sshd 120 || ok=false
  # No curl against localhost:8085 here — this script may run from a CI
  # job container whose "localhost" is its own network namespace, not the
  # host's (same class of bug quart-core's deploy script documents).
  # web-ssh-gateway's and mcp-server's own Dockerfile HEALTHCHECKs already
  # run inside each container; wait_docker_health reads that via `docker
  # inspect`, which is the same signal without the cross-namespace problem.
  # 120s: the gateway HEALTHCHECK is interval 30s / retries 3, so a cold
  # first boot can legitimately take ~60-90s before reporting healthy.
  # PostgreSQL first: the gateway depends on mcp-postgres being healthy
  # for persistent sessions and the command plane. A DB-down deploy must
  # fail here, not pass on gateway health alone (issue #1297).
  wait_docker_health "mcp-postgres" mcp-postgres 120 || ok=false
  # Redis is a mandatory dependency (REDIS_URL is required by the gateway
  # and its healthcheck gates on it); a Redis-down deploy must fail here,
  # not pass on gateway health alone (issue #1297).
  wait_docker_health "ssh-gateway-redis" ssh-gateway-redis 120 || ok=false
  wait_docker_health "web-ssh-gateway" web-ssh-gateway 120 || ok=false
  if $ok; then
    echo -n "  web-ssh-gateway (/health readiness): "
    if docker exec web-ssh-gateway python3 -c \
        "import json, sys, urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8085/health', timeout=4)); sys.exit(0 if d.get('status') == 'ok' and d.get('redis') is True and d.get('postgres') is True and d.get('persistent_sessions') is True and d.get('ready') is True and d.get('command_plane', {}).get('state') == 'ready' else 1)"; then
      echo "OK"
    else
      echo "FAIL"; ok=false
    fi
  fi
  # The dedicated executor has its own hostname. Strict KnownHostsPolicy
  # intentionally rejects any hostname that has not been explicitly trusted,
  # so merely starting a healthy agent-sshd is not enough to make it usable.
  # Bootstrap trust through the gateway's authenticated known-hosts API from
  # inside the gateway container. API_KEY stays in the container environment;
  # only the non-secret executor host/port are supplied to docker exec.
  if $ok; then
    echo -n "  agent-sshd (known host): "
    if docker exec -e AGENT_SSH_HOST="${MCP_AGENT_EXECUTOR_SSH_HOST:-agent-sshd}" -e AGENT_SSH_PORT="${MCP_AGENT_EXECUTOR_SSH_PORT:-2222}" web-ssh-gateway python3 scripts/ensure-agent-known-host.py; then
      echo "OK"
    else
      echo "FAIL"; ok=false
    fi
  fi
  # glibc verifier executor is best-effort: trust its host key when the
  # service is up, but never fail the primary deploy over it.
  if $ok; then
    echo -n "  glibc-sshd (known host): "
    if docker exec -e AGENT_SSH_HOST="${MCP_GLIBC_EXECUTOR_SSH_HOST:-glibc-sshd}" -e AGENT_SSH_PORT="${MCP_GLIBC_EXECUTOR_SSH_PORT:-2222}" web-ssh-gateway python3 scripts/ensure-agent-known-host.py; then
      echo "OK"
    else
      echo "WARN (non-fatal; glibc routing falls back to Alpine executor)"
    fi
  fi
  wait_docker_health "mcp-server"      mcp-server      120 || ok=false
  # mcp-oauth (the public ChatGPT-facing OAuth endpoint, port 8788) reuses
  # the same mcp-server image but was, until this check existed, never
  # actually redeployed by this script at all -- deploy_services() below
  # only ever recreated web-ssh-gateway/mcp-server, so every CI-built image
  # landed in the registry with real provenance but mcp-oauth kept running
  # whatever had last been deployed to it manually (P0 audit finding:
  # "MCP runtime build_sha: unknown" -- root cause was this exact gap, not
  # a code bug in how BUILD_SHA is baked in or reported). Its own Docker
  # HEALTHCHECK (scripts/mcp_oauth_healthcheck.py) already does a real
  # authenticated MCP initialize+tools/list through the OAuth provider --
  # unlike mcp-server's HEALTHCHECK, which deliberately hits an
  # auth-exempt /healthz -- so wait_docker_health here is already a
  # meaningful OAuth readiness check, but it does not exercise the host
  # Docker connection. The socket-specific gate below checks that separately.
  wait_docker_health "mcp-oauth"       mcp-oauth       "${MCP_OAUTH_DEPLOY_HEALTH_TIMEOUT_SECONDS:-180}" || ok=false

  # P1 BLOCKER audit finding: wait_docker_health above only proves each
  # container's own HEALTHCHECK passes (process readiness) -- mcp-server's
  # HEALTHCHECK in particular hits /healthz, deliberately exempt from
  # bearer auth, so neither check had ever exercised the real API surface
  # or the auth boundary. `docker exec` runs inside each container's own
  # namespace regardless of where this script itself is running, so the
  # same cross-namespace problem the comment above avoids doesn't apply
  # here either. Only run these once the containers are already healthy
  # -- no point authenticating against a service still booting.
  if $ok; then
    # No -e API_KEY/-e MCP_STREAMABLE_HTTP_BEARER_TOKEN here -- `docker
    # exec` already inherits the TARGET container's own environment by
    # default, which is what's actually authoritative for this running
    # instance (set by docker-compose.yml at container start). Reading
    # this script's own sourced docker/.env instead would test against
    # what's on disk right now, not what the deployed container is
    # actually configured with -- a subtle drift if those two ever
    # disagree.
    echo -n "  web-ssh-gateway (authenticated): "
    if docker exec web-ssh-gateway python3 scripts/gateway_black_box_smoke.py; then
      echo "OK"
    else
      echo "FAIL"
      ok=false
    fi
    # A rollback may restore an older image which cannot contain this new
    # script. Probe the newly released SHA only; the already-existing
    # authenticated gateway/MCP probes still validate the legacy rollback.
    echo -n "  web-ssh-gateway (Coordination browser auth/readonly): "
    if [ "$expected_sha" != "$DEPLOY_TAG" ]; then
      echo "SKIP (prior rollback image)"
    elif docker exec web-ssh-gateway python3 scripts/coordination_browser_smoke.py; then
      echo "OK"
    else
      echo "FAIL"
      ok=false
    fi
    echo -n "  mcp-server (authenticated MCP):  "
    if docker exec \
      -e MCP_SMOKE_REQUIRED_TOOL=gitea_rerun_action_job \
      -e MCP_SMOKE_REQUIRED_INPUTS=owner,repo,run_id,job_id,expected_head_sha \
      mcp-server python3 scripts/mcp_black_box_smoke.py; then
      echo "OK"
    else
      echo "FAIL"
      ok=false
    fi
    verify_provenance "$expected_sha" || ok=false
    verify_oauth_docker_socket || ok=false
    if $ok && [ "$expected_sha" = "$DEPLOY_TAG" ] && [ "${PRIVATE_MCP_TARGET_OWNER:-}" = "mcp-oauth" ]; then
      echo -n "  private MCP (shared executor listener): "
      local observed_private_plan
      if observed_private_plan=$(python3 "$ROOT/scripts/private_mcp_network_preflight.py" --attachment-plan) &&
         [ "$observed_private_plan" = "mcp-oauth mcp-oauth" ] &&
         docker exec mcp-oauth python3 scripts/private_mcp_shared_smoke.py; then
        echo "OK"
      else
        echo "FAIL"
        ok=false
      fi
    fi
    if $ok && [ "${SITE_MEDIA_OVERLAY_ENABLED:-false}" = "true" ]; then
      echo -n "  mcp-oauth (Media API authenticated): "
      if docker exec mcp-oauth python3 scripts/site_media_runtime_smoke.py; then
        echo "OK"
      else
        echo "FAIL"
        ok=false
      fi
    fi
  fi
  $ok
}

verify_provenance() {
  local expected_sha="${1:-$DEPLOY_TAG}"
  # P0 BLOCKER audit finding: nothing ever confirmed the container actually
  # running after a deploy is the commit that triggered it -- a stuck
  # `docker compose up -d` (wrong image resolved, a stale local tag
  # shadowing the pulled one, ...) could leave the OLD code running while
  # every check above still reports healthy. Only meaningful when
  # DEPLOY_TAG is a real commit SHA (CI always sets DEPLOY_SHA); a manual
  # invocation with no DEPLOY_SHA falls back to the floating :latest tag,
  # which has no single commit to compare against.
  if [ "$expected_sha" = "latest" ]; then
    return 0
  fi
  if [ -z "$expected_sha" ]; then
    echo "  provenance expected SHA is empty"
    return 1
  fi
  local ok=true
  local name sha
  for name in web-ssh-gateway mcp-server mcp-oauth; do
    sha=$(docker exec "$name" printenv BUILD_SHA 2>/dev/null || echo "")
    if [ "$sha" != "$expected_sha" ]; then
      echo "  $name: provenance MISMATCH (running BUILD_SHA='$sha', expected '$expected_sha')"
      ok=false
    else
      echo "  $name: provenance OK ($sha)"
    fi
  done
  $ok
}

validate_image_ref() {
  # Defense in depth after trust-checked receipt reads: only allow a digest
  # pinned to the exact expected repository. Path/owner/mode verification
  # alone does not establish semantic image provenance.
  local ref="$1" expected_repo="$2"
  if [[ "$ref" =~ ^${expected_repo}@sha256:[0-9a-f]{64}$ ]]; then
    return 0
  fi
  return 1
}

validate_sshd_image_ref() {
  local ref="$1" expected_running_id="$2"
  if validate_image_ref "$ref" "$SSHD_REPO"; then
    return 0
  fi
  [ -n "$expected_running_id" ] && [ "$ref" = "$expected_running_id" ] && [[ "$ref" =~ ^sha256:[0-9a-f]{64}$ ]]
}

verify_executor_build_binding() {
  local ref="$1" expected="$2" observed
  if [[ ! "$expected" =~ ^sha256:[0-9a-f]{64}$ ]] ||
     [[ ! "$ref" =~ ^[A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64}$ ]] ||
     [ "${ref%@sha256:*}" != "$SSHD_REPO" ]; then
    log "Executor build binding invalid; refusing deployment."
    return 1
  fi
  observed=$(docker image inspect --format '{{.Id}}' "$ref") || return 1
  if [ "$observed" != "$expected" ]; then
    log "Executor image differs from the smoke-tested build; refusing deployment."
    return 1
  fi
}

read_state_field() {
  python3 "$ROOT/scripts/deploy_state.py" read "$STATE_DIR" "$1"
}

image_build_sha() {
  local image_ref="$1"
  docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$image_ref" 2>/dev/null \
    | sed -n 's/^BUILD_SHA=//p' \
    | head -n 1 || true
}

write_state() {
  python3 "$ROOT/scripts/deploy_state.py" write "$STATE_DIR" "$1" "$2" "$3" "$DEPLOY_TAG"
}

is_transient_compose_failure() {
  local output="$1"
  if [[ "$output" == *"cannot stop container"* ]] &&
    [[ "$output" == *"tried to kill container, but did not receive an exit event"* ]]; then
    return 0
  fi
  [[ "$output" == *"Error when allocating new name: Conflict."* ]] &&
    [[ "$output" == *'container name "/ssh-gateway-agent-sshd" is already in use'* ]]
}

run_compose_up() {
  # Compose can rarely fail while replacing a container because dockerd did
  # not emit the stop/kill exit event. Retry only that exact transient class;
  # unrelated failures must propagate immediately to the rollback path.
  local attempt output rc
  local max_attempts=2
  for ((attempt = 1; attempt <= max_attempts; attempt++)); do
    rc=0
    output=$("$@" 2>&1) || rc=$?
    if [ -n "$output" ]; then
      printf '%s\n' "$output"
    fi
    if [ "$rc" -eq 0 ]; then
      return 0
    fi
    if [ "$attempt" -lt "$max_attempts" ] && is_transient_compose_failure "$output"; then
      log "Compose transient replacement failure detected; retrying once."
      sleep 2
      continue
    fi
    return "$rc"
  done
  return 1
}

deploy_services() {
  # One container per `up -d` call, not both together -- mirrors
  # deploy-quart-core.sh's fix for a Compose rename-swap race when
  # recreating multiple containers in a single call. mcp-oauth reuses the
  # same MCP_SERVER_IMAGE as mcp-server (see docker-compose.yml) -- both
  # must be redeployed together or mcp-oauth silently drifts from what
  # was just pushed/rolled back (see verify_provenance()).
  local gateway_image="$1" mcp_image="$2" sshd_image="$3"
  SSH_GATEWAY_SSHD_IMAGE="$sshd_image" WEB_SSH_GATEWAY_IMAGE="$gateway_image" run_compose_up $COMPOSE up -d --no-deps --no-build sshd web-ssh-gateway || return $?
  SSH_GATEWAY_SSHD_IMAGE="$sshd_image" run_compose_up $COMPOSE up -d --no-deps --no-build agent-sshd || return $?
  # glibc verifier executor is best-effort: its digest is resolved from the
  # same tag as the other images, but a missing glibc artifact must not fail
  # the primary deploy. Routing falls back to the Alpine executor when the
  # glibc client is unconfigured or the service is absent.
  if [ -n "${GLIBC_SSHD_REPO:-}" ]; then
    local glibc_image
    glibc_image="$(repo_digest "$GLIBC_SSHD_REPO:$DEPLOY_TAG" 2>/dev/null || true)"
    if [ -n "$glibc_image" ]; then
      SSH_GATEWAY_GLIBC_SSHD_IMAGE="$glibc_image" run_compose_up $COMPOSE up -d --no-deps --no-build glibc-sshd || log "glibc-sshd deploy failed (non-fatal; routing falls back to Alpine executor)"
    fi
  fi
  # Release the old static address before recreating its new owner. This
  # order also applies to rollback, which restores the observed old topology.
  local service
  local mcp_services=(mcp-server mcp-oauth)
  if [ "${PRIVATE_MCP_TARGET_OWNER:-}" = "mcp-server" ]; then
    mcp_services=(mcp-oauth mcp-server)
  fi
  for service in "${mcp_services[@]}"; do
    # The plan is explicit for both directions; do not inherit stale pins
    # from docker/.env or the calling shell when the executor base changes.
    MCP_VERIFIER_OVERLAY_IMAGE="${DEPLOY_OVERLAY_IMAGE:-}" MCP_VERIFIER_OVERLAY_BASE="${DEPLOY_OVERLAY_BASE:-}" \
      SSH_GATEWAY_SSHD_IMAGE="$sshd_image" MCP_SERVER_IMAGE="$mcp_image" MCP_COMPOSE_RUNNER_IMAGE="$mcp_image" MCP_SYSTEMD_VERIFIER_IMAGE="$mcp_image" run_compose_up $COMPOSE up -d --no-deps --no-build "$service" || return $?
  done
}

verify_overlay_release() {
  python3 -m scripts.verifier_overlay_release verify --base "$1" \
    --image="${DEPLOY_OVERLAY_IMAGE:-}" --overlay-base="${DEPLOY_OVERLAY_BASE:-}"
}

# Independently reconstruct a produced source bundle exactly as a consuming
# agent does (git clone) in a throwaway directory and prove the object graph
# is connected before anything is published. `git bundle list-heads` alone is
# NOT sufficient: it only proves the advertised HEAD object exists. A shallow
# or incomplete source can still produce a bundle whose advertised HEAD bytes
# are present while the commit graph this agent will actually clone is broken
# (its merge parents are missing) -- the real-world signature is a bundle that
# passes list-heads yet later fails `git fsck --connectivity-only` on clones.
# Reconstructing and running `git fsck --connectivity-only` fails closed on
# exactly that. Returns 0 only if the clone succeeds, connectivity proves out,
# and the reconstructed HEAD equals the expected SHA.
verify_source_bundle_connected() {
  local bundle_path="$1" expected_head="$2" verify_dir clone_dir actual_head
  verify_dir=$(mktemp -d /tmp/mcp-agent-verify.XXXXXX)
  clone_dir="$verify_dir/checkout"
  if ! git -C "$verify_dir" clone -q --no-hardlinks "$bundle_path" "$clone_dir"; then
    rm -rf "$verify_dir"
    return 1
  fi
  if ! (cd "$clone_dir" && git fsck --connectivity-only >/dev/null 2>&1); then
    rm -rf "$verify_dir"
    return 1
  fi
  actual_head=$(git -C "$clone_dir" rev-parse HEAD 2>/dev/null || true)
  rm -rf "$verify_dir"
  [ "$actual_head" = "$expected_head" ]
}

publish_agent_source_bundle() {
  # Agents must never clone from the mutable host checkout. CI checked out the
  # exact DEPLOY_SHA that passed the workflow, so publish that Git object graph
  # as an immutable bundle into a dedicated volume. sshd sees this volume
  # read-only; mcp-oauth is the only runtime writer.
  if [ "$DEPLOY_TAG" = "latest" ]; then
    log "Agent source bundle: skipped for unpinned manual :latest deploy."
    return 0
  fi
  if ! [[ "$DEPLOY_TAG" =~ ^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$ ]]; then
    log "Agent source bundle: invalid deploy SHA '$DEPLOY_TAG'."
    return 1
  fi

  local checkout_sha project_key bundle_tmp container_dir container_path container_tmp bundle_head
  checkout_sha=$(git rev-parse HEAD 2>/dev/null || true)
  if [ "$checkout_sha" != "$DEPLOY_TAG" ]; then
    log "Agent source bundle: checkout SHA mismatch ($checkout_sha != $DEPLOY_TAG)."
    return 1
  fi
  # Fail closed on a shallow/incomplete source checkout before bundling: a
  # --depth clone can still advertise the tip while the graph behind it
  # (merge parents in particular) is missing, which would publish an
  # un-clonable bundle. ci.yml's deploy job now checks out with
  # fetch-depth: 0, but defense in depth means the publisher refuses anyway.
  if [ "$(git rev-parse --is-shallow-repository 2>/dev/null || echo true)" = "true" ]; then
    log "Agent source bundle: refusing to publish from a shallow/incomplete source checkout."
    return 1
  fi
  project_key=$(python3 -c 'from examples.mcp_server.agent_paths import project_state_key; print(project_state_key("web-ssh-gateway"))')
  bundle_tmp=$(mktemp /tmp/mcp-agent-source.XXXXXX.bundle)
  if ! git bundle create "$bundle_tmp" HEAD; then
    rm -f "$bundle_tmp"
    return 1
  fi
  bundle_head=$(git bundle list-heads "$bundle_tmp" HEAD 2>/dev/null | awk 'NR==1 {print $1}')
  if [ "$bundle_head" != "$DEPLOY_TAG" ]; then
    log "Agent source bundle: generated HEAD mismatch ($bundle_head != $DEPLOY_TAG)."
    rm -f "$bundle_tmp"
    return 1
  fi
  # Connectivity gate (defense in depth over list-heads): reconstruct the
  # bundle in a fresh throwaway clone and run git fsck --connectivity-only.
  # Rejects shallow/incomplete source before anything reaches the container.
  if ! verify_source_bundle_connected "$bundle_tmp" "$DEPLOY_TAG"; then
    log "Agent source bundle: produced bundle failed connectivity verification."
    rm -f "$bundle_tmp"
    return 1
  fi

  container_dir="/var/lib/mcp-agent/sources/$project_key"
  container_path="$container_dir/${DEPLOY_TAG,,}.bundle"
  container_tmp="$container_path.tmp.$$"
  if ! docker exec mcp-oauth mkdir -p "$container_dir"; then
    rm -f "$bundle_tmp"
    return 1
  fi
  if ! docker exec -i mcp-oauth python3 -c 'import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())' "$container_tmp" < "$bundle_tmp"; then
    rm -f "$bundle_tmp"
    return 1
  fi
  rm -f "$bundle_tmp"

  bundle_head=$(docker exec mcp-oauth git bundle list-heads "$container_tmp" HEAD 2>/dev/null | awk 'NR==1 {print $1}')
  if [ "$bundle_head" != "$DEPLOY_TAG" ]; then
    log "Agent source bundle: container verification mismatch ($bundle_head != $DEPLOY_TAG)."
    docker exec mcp-oauth python3 -c 'import pathlib,sys; pathlib.Path(sys.argv[1]).unlink(missing_ok=True)' "$container_tmp" || true
    return 1
  fi
  if ! docker exec mcp-oauth python3 -c 'import os,sys; os.replace(sys.argv[1], sys.argv[2])' "$container_tmp" "$container_path"; then
    log "Agent source bundle: atomic publication failed."
    docker exec mcp-oauth python3 -c 'import pathlib,sys; pathlib.Path(sys.argv[1]).unlink(missing_ok=True)' "$container_tmp" || true
    return 1
  fi
  bundle_head=$(docker exec mcp-oauth git bundle list-heads "$container_path" HEAD 2>/dev/null | awk 'NR==1 {print $1}')
  if [ "$bundle_head" != "$DEPLOY_TAG" ]; then
    log "Agent source bundle: final verification mismatch ($bundle_head != $DEPLOY_TAG)."
    docker exec mcp-oauth python3 -c 'import pathlib,sys; pathlib.Path(sys.argv[1]).unlink(missing_ok=True)' "$container_path" || true
    return 1
  fi
  log "Agent source bundle published: $container_path"
  return 0
}


run_migrations() {
  # Persistent-session schema ownership belongs to Alembic. SessionStore
  # no longer creates ssh_sessions during startup, so a deploy must migrate
  # successfully before the new image is considered
  # healthy/usable. Runs inside the already-deployed gateway container -- it
  # carries Alembic, the exact application models and the authoritative
  # DATABASE_URL on the same network as PostgreSQL.
  docker exec web-ssh-gateway alembic upgrade head
}

restart_gateway_after_migrations() {
  # The first container start happens before migrations so Alembic can run
  # from the new image. Restart once after the schema is current so startup
  # session restoration observes the migrated ownership columns.
  docker restart web-ssh-gateway >/dev/null
}

alembic_revision() {
  # Last non-INFO line of `alembic current`'s output is the revision id
  # (e.g. "003_webhook_delivery_headers (head)"), or empty on a container
  # that doesn't exist / can't reach the DB -- callers treat empty as
  # "unknown", not as "unchanged".
  docker exec "$1" alembic current 2>&1 | tail -1 || true
}

# Preflight: fail closed before any pull/up — including the
# verifier-overlay activation path below — if a bind source is missing or
# has the wrong type (e.g. a directory planted by an earlier auto-created
# bind). Never let Docker create it; the volume
# web-ssh-gateway_mcp_postgres_data must never be reset to re-init.
# $ROOT/docker is the pinned project directory, so relative sources in
# docker/docker-compose.yml resolve here and nowhere else.
# $ROOT is physical (cd -P / realpath), so the containment comparison
# below cannot false-positive on symlinked ancestors.
ROOT="$(realpath "$ROOT")"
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
# mcp-server, mcp-oauth and web-ssh-gateway; an operator-supplied absolute
# PROJECTS_YAML_PATH is host-owned and validated separately below.
if [ -z "${PROJECTS_YAML_PATH:-}" ]; then
  check_bind_file "$ROOT/projects.yaml"
fi

# Reuse the same deployment configuration and master concurrency, but do
# not pull/rebuild any image, migrate the DB or rewrite last-known-good state.
if $ACTIVATE_VERIFIER_OVERLAY; then
  MANUAL_RELEASE_EXPECTED_SHA="$ACTIVATION_EXPECTED_SHA" python3 "$ROOT/scripts/ci_manual_release_guard.py"
  python3 -m scripts.activate_verifier_overlay \
    --state-dir "$STATE_DIR" --expected-sha "$ACTIVATION_EXPECTED_SHA" \
    --image "$ACTIVATION_IMAGE" --base-digest "$ACTIVATION_BASE" \
    --compose "$COMPOSE" --gateway-repo "$GATEWAY_REPO" --mcp-repo "$MCP_REPO" --sshd-repo "$SSHD_REPO"
  exit $?
fi

log "=== deploy-from-registry: checking for a new image (tag: $DEPLOY_TAG) ==="

# Pull the exact tag we're about to check/deploy directly -- not via
# `$COMPOSE pull`, which follows docker-compose.yml's own (env-substituted,
# usually :latest-defaulting) image references and would silently pull the
# wrong tag whenever DEPLOY_TAG is a SHA.
docker pull "$GATEWAY_REPO:$DEPLOY_TAG"
docker pull "$MCP_REPO:$DEPLOY_TAG"
docker pull "$SSHD_REPO:$DEPLOY_TAG"

# Gitea-only source mappings must be present in the actual operator-owned
# registry bind, not only the freshly built image. The Compose bind overrides
# /app/projects.yaml. Test that host file read-only BEFORE recreating services.
# Never auto-rewrite it: other operator-owned projects must be preserved.
if [[ "${PROJECTS_YAML_PATH:-}" != /* ]]; then
  log "REGISTRY_CONFIG_DRIFT: PROJECTS_YAML_PATH must be host-absolute."
  exit 1
fi
if ! docker run --rm -i \
    --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges --pids-limit 64 --memory 256m \
    --mount "type=bind,source=${PROJECTS_YAML_PATH},target=/app/projects.yaml,readonly" \
    --entrypoint python "$MCP_REPO:$DEPLOY_TAG" \
    -B scripts/check_gitea_only_registry_mount.py --mounted /app/projects.yaml "${COMFYUI_REGISTRY_ARGS[@]}" \
    < "$ROOT/projects.yaml"; then
  log "REGISTRY_CONFIG_DRIFT: refusing deploy; exact-SHA operator reconciliation required."
  exit 1
fi

SITE_MEDIA_FIRST_ATTACHMENT=false
if [ "$SITE_MEDIA_OVERLAY_ENABLED" = "true" ]; then
  if docker inspect mcp-oauth --format '{{json .NetworkSettings.Networks}}' 2>/dev/null | \
      python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if "quart-media-internal" in d else 1)' 2>/dev/null; then
    log "Media overlay already attached to mcp-oauth; preserve attachment on rollback."
  else
    SITE_MEDIA_FIRST_ATTACHMENT=true
    log "First Media overlay attachment: rollback will restore the original base-only network."
  fi
fi

RUNNING_SSHD_ID=$(image_id ssh-gateway-sshd)

PREVIOUS_GATEWAY_IMAGE=$(read_state_field gateway_image)
PREVIOUS_MCP_IMAGE=$(read_state_field mcp_server_image)
PREVIOUS_SSHD_IMAGE=$(read_state_field sshd_image)
PREVIOUS_SSHD_IMAGE="${PREVIOUS_SSHD_IMAGE:-$RUNNING_SSHD_ID}"

# Pin by digest for the actual deploy + state recording — never a floating
# tag (:latest or otherwise).
NEW_GATEWAY_IMAGE=$(repo_digest "$GATEWAY_REPO:$DEPLOY_TAG")
NEW_MCP_IMAGE=$(repo_digest "$MCP_REPO:$DEPLOY_TAG")
NEW_EXECUTOR_IMAGE=$(repo_digest "$SSHD_REPO:$DEPLOY_TAG")
# CI requires a nonempty build receipt. Check the digest selected for
# deployment, not a mutable local tag. Legacy standalone deploy has no
# build-job receipt and continues through the digest/LKG acceptance gate.
if [ -n "$CI_EXPECTED_EXECUTOR_ID" ]; then
  verify_executor_build_binding "$NEW_EXECUTOR_IMAGE" "$CI_EXPECTED_EXECUTOR_ID" || exit 1
fi

# Snapshot the previously activated overlay before replacing OAuth. Reuse
# only on the exact same executor digest; retain the old pair for rollback.
# Unknown or malformed observations are a deployment blocker, not a miss.
OVERLAY_PLAN=$(python3 -m scripts.verifier_overlay_release plan --state-dir "$STATE_DIR" \
  --new-base "$NEW_EXECUTOR_IMAGE" --mcp-repo "$MCP_REPO" --sshd-repo "$SSHD_REPO") || exit 1
read -r PREVIOUS_OVERLAY_IMAGE PREVIOUS_OVERLAY_BASE NEW_OVERLAY_IMAGE NEW_OVERLAY_BASE OVERLAY_EXTRA <<< "$OVERLAY_PLAN"
if [[ "$OVERLAY_PLAN" == *$'\n'* || -n "$OVERLAY_EXTRA" || -z "$PREVIOUS_OVERLAY_IMAGE" ||
      -z "$PREVIOUS_OVERLAY_BASE" || -z "$NEW_OVERLAY_IMAGE" || -z "$NEW_OVERLAY_BASE" ]]; then
  log "Verifier overlay plan invalid; refusing deployment."
  exit 1
fi
DEPLOY_OVERLAY_IMAGE="${NEW_OVERLAY_IMAGE#-}"
DEPLOY_OVERLAY_BASE="${NEW_OVERLAY_BASE#-}"

# MAJOR audit finding: rollback below reverts the application images but
# has never reverted the DB schema -- Alembic has no downgrade step here,
# and a real auto-downgrade is its own hazard (data loss on a migration
# that dropped/renamed a column). The correct discipline is that
# migrations themselves stay backward-compatible with the previous app
# version for at least one release (expand/contract), which no script
# can enforce after the fact. What this script CAN do honestly: notice
# whether a migration actually advanced the schema before a rollback, and
# say so plainly instead of printing an unqualified "Rollback OK" that
# implies full reversion when only the application was reverted.
PRE_DEPLOY_REVISION=$(alembic_revision web-ssh-gateway)

log "Deploying $NEW_GATEWAY_IMAGE / $NEW_MCP_IMAGE / $NEW_EXECUTOR_IMAGE"
DEPLOY_SERVICES_OK=true
if ! deploy_services "$NEW_GATEWAY_IMAGE" "$NEW_MCP_IMAGE" "$NEW_EXECUTOR_IMAGE"; then
  log "Service deployment FAILED."
  DEPLOY_SERVICES_OK=false
fi

if $DEPLOY_SERVICES_OK; then
  log "Running database migrations (alembic upgrade head)..."
  if ! run_migrations; then
    log "Database migration FAILED."
  elif ! restart_gateway_after_migrations; then
    log "Gateway restart after database migration FAILED."
  elif smoke; then
    if verify_overlay_release "$NEW_EXECUTOR_IMAGE"; then
      if publish_agent_source_bundle; then
        write_state "$NEW_GATEWAY_IMAGE" "$NEW_MCP_IMAGE" "$NEW_EXECUTOR_IMAGE"
        log "Deploy OK — recorded as last known good."
        exit 0
      fi
      log "Agent source publication FAILED."
    else
      log "Verifier overlay acceptance FAILED."
    fi
  else
    log "Smoke test FAILED."
  fi
fi

POST_MIGRATION_REVISION=$(alembic_revision web-ssh-gateway)

if [ -z "$PREVIOUS_GATEWAY_IMAGE" ]; then
  log "No previous known-good image recorded (first deploy) — cannot roll back. Leaving the failed deploy in place for manual investigation."
  exit 1
fi

if ! validate_image_ref "$PREVIOUS_GATEWAY_IMAGE" "$GATEWAY_REPO" || ! validate_image_ref "$PREVIOUS_MCP_IMAGE" "$MCP_REPO" || ! validate_sshd_image_ref "$PREVIOUS_SSHD_IMAGE" "$RUNNING_SSHD_ID"; then
  log "Rollback state in $STATE_FILE does not look like a valid digest-pinned image reference — refusing to roll back to it. Leaving the failed deploy in place for manual investigation."
  exit 1
fi

if ! docker pull "$PREVIOUS_GATEWAY_IMAGE" || ! docker pull "$PREVIOUS_MCP_IMAGE"; then
  log "Rollback image pull FAILED — cannot verify or restore the last-known-good images."
  exit 1
fi

PREVIOUS_DEPLOY_SHA=$(read_state_field deploy_sha)
PREVIOUS_GATEWAY_BUILD_SHA=$(image_build_sha "$PREVIOUS_GATEWAY_IMAGE")
PREVIOUS_MCP_BUILD_SHA=$(image_build_sha "$PREVIOUS_MCP_IMAGE")
if [ -z "$PREVIOUS_DEPLOY_SHA" ] || [ "$PREVIOUS_DEPLOY_SHA" = "latest" ]; then
  PREVIOUS_DEPLOY_SHA="$PREVIOUS_GATEWAY_BUILD_SHA"
fi
if ! [[ "$PREVIOUS_DEPLOY_SHA" =~ ^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$ ]] || \
   [ "$PREVIOUS_GATEWAY_BUILD_SHA" != "$PREVIOUS_DEPLOY_SHA" ] || \
   [ "$PREVIOUS_MCP_BUILD_SHA" != "$PREVIOUS_DEPLOY_SHA" ]; then
  log "Rollback provenance is missing or inconsistent — refusing to claim a verified rollback."
  exit 1
fi

if [ "$SITE_MEDIA_FIRST_ATTACHMENT" = "true" ]; then
  # First opt-in must not strand the OAuth endpoint on a failing new private
  # network. Preserve the old image and the old base-only Compose topology.
  COMPOSE="$BASE_COMPOSE"
  if [ "${SSH_TARGETS_OVERLAY_ENABLED:-false}" = "true" ]; then
    COMPOSE="$COMPOSE -f docker/compose.ssh-targets.example.yml"
  fi
  SITE_MEDIA_OVERLAY_ENABLED=false
  log "Rolling back the first Media attachment to the original Gateway network."
else
  COMPOSE="${PRIVATE_MCP_BASE_COMPOSE:-$COMPOSE}"
fi
if [ -n "${PRIVATE_MCP_ROLLBACK_OVERLAY:-}" ]; then
  COMPOSE="$COMPOSE -f $PRIVATE_MCP_ROLLBACK_OVERLAY"
fi
PRIVATE_MCP_TARGET_OWNER="${PRIVATE_MCP_ROLLBACK_OWNER:-}"
DEPLOY_OVERLAY_IMAGE="${PREVIOUS_OVERLAY_IMAGE#-}"
DEPLOY_OVERLAY_BASE="${PREVIOUS_OVERLAY_BASE#-}"
log "Rolling back to $PREVIOUS_GATEWAY_IMAGE / $PREVIOUS_MCP_IMAGE / $PREVIOUS_SSHD_IMAGE"
if ! deploy_services "$PREVIOUS_GATEWAY_IMAGE" "$PREVIOUS_MCP_IMAGE" "$PREVIOUS_SSHD_IMAGE"; then
  log "Rollback deployment FAILED — manual investigation required."
  exit 1
fi

SCHEMA_ADVANCED=false
if [ -n "$PRE_DEPLOY_REVISION" ] && [ -n "$POST_MIGRATION_REVISION" ] && [ "$PRE_DEPLOY_REVISION" != "$POST_MIGRATION_REVISION" ]; then
  SCHEMA_ADVANCED=true
fi

if smoke "$PREVIOUS_DEPLOY_SHA"; then
  if ! verify_overlay_release "$PREVIOUS_SSHD_IMAGE"; then
    log "Rollback overlay verification FAILED — manual investigation required."
    exit 1
  fi
  if [ "$SCHEMA_ADVANCED" = "true" ]; then
    log "Rollback PARTIAL — application reverted to $PREVIOUS_GATEWAY_IMAGE and passed smoke, but the DB schema was NOT reverted: still at '$POST_MIGRATION_REVISION' (was '$PRE_DEPLOY_REVISION' before this deploy). The rolled-back application is now running against a newer schema than it shipped with -- verify compatibility manually; downgrading the schema automatically is not attempted here (real data-loss risk on some migrations)."
  else
    log "Rollback OK — $NEW_GATEWAY_IMAGE failed smoke, reverted to $PREVIOUS_GATEWAY_IMAGE. No schema change to reconcile (migrations were a no-op or never ran)."
  fi
else
  log "Rollback ALSO failed smoke — manual investigation required."
fi

exit 1
