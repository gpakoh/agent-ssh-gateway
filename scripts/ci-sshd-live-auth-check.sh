#!/usr/bin/env bash
# Post-deploy SSHD acceptance: validate both running executors, never mutate them.
# The same executor digest may be published by multiple application releases.
set -euo pipefail

if [ "$#" -ne 1 ] || [ -z "${REGISTRY:-}" ]; then
  echo "::error::expected exact deployed executor digest and registry are required" >&2
  exit 2
fi
expected_ref="$1"
if [[ ! "$expected_ref" =~ ^[A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64}$ ]] ||
   [ "${expected_ref%@sha256:*}" != "$REGISTRY/gpakoh/ssh-gateway-sshd" ]; then
  echo "::error::invalid deployed executor digest" >&2
  exit 2
fi
expected_id="$(docker image inspect --format '{{.Id}}' "$expected_ref")"
digests="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$expected_ref")"
if [[ ! "$expected_id" =~ ^sha256:[0-9a-f]{64}$ ]] || ! grep -Fqx "$expected_ref" <<< "$digests"; then
  echo "::error::executor digest is not bound to a local immutable image" >&2
  exit 1
fi

verify_live_executor() {
  local name="$1" snapshot container_id running_id configured_ref extra effective setting
  snapshot="$(docker inspect --format '{{.Id}} {{.Image}} {{.Config.Image}}' "$name")"
  read -r container_id running_id configured_ref extra <<< "$snapshot"
  if [[ "$snapshot" == *$'\n'* || ! "$container_id" =~ ^[0-9a-f]{64}$ ]] ||
     [ "$running_id" != "$expected_id" ] || [ "$configured_ref" != "$expected_ref" ] || [ -n "$extra" ]; then
    echo "::error::$name runs unexpected executor image" >&2
    return 1
  fi
  effective="$(docker exec "$container_id" sshd -T -C user=mcpuser,host=localhost,addr=127.0.0.1)"
  for setting in \
    "passwordauthentication no" \
    "kbdinteractiveauthentication no" \
    "permitemptypasswords no" \
    "pubkeyauthentication yes" \
    "authenticationmethods publickey"; do
    # Avoid grep -q exiting before printf under pipefail: a producer SIGPIPE
    # must never make a present SSHD security setting look absent.
    if ! grep -Fqx "$setting" <<< "$effective"; then
      echo "::error::$name missing effective setting: $setting" >&2
      return 1
    fi
  done
  if ! docker exec "$container_id" /bin/sh -c 'grep -Eq "^mcpuser:NP:" /etc/shadow'; then
    echo "::error::$name is missing the non-crypt mcpuser password sentinel" >&2
    return 1
  fi
  if [ "$(docker inspect --format '{{.Id}} {{.Image}} {{.Config.Image}}' "$name")" != "$snapshot" ]; then
    echo "::error::$name generation changed during acceptance" >&2
    return 1
  fi
  echo "$name: pinned image, effective key-only auth, no usable password: PASS"
}

verify_live_executor ssh-gateway-sshd
verify_live_executor ssh-gateway-agent-sshd
