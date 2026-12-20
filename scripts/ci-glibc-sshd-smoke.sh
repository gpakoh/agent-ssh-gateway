#!/usr/bin/env bash
# Offline isolated smoke of the EXACT built glibc SSHD image: no host
# ports or live volumes. Verifies the same trust boundary as the Alpine
# executor (publickey-only, NP shadow sentinel) plus the verifier
# toolchain (uv, ruff, pytest) and that torch CPU wheels are installable
# on this glibc plane.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "::error::glibc sshd smoke requires an immutable image ID" >&2
  exit 2
fi
image_id="$1"
if [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "::error::glibc sshd smoke requires an immutable local sha256 image ID" >&2
  exit 2
fi

docker run --rm --network none \
  --memory 1g --cpus 2.0 --pids-limit 256 \
  --entrypoint /usr/local/bin/sshd-entrypoint \
  "$image_id" /bin/sh -ec '
  set -eu
  effective="$(sshd -T -C user=mcpuser,host=localhost,addr=127.0.0.1)"
  for setting in \
    "passwordauthentication no" \
    "kbdinteractiveauthentication no" \
    "permitemptypasswords no" \
    "pubkeyauthentication yes" \
    "authenticationmethods publickey"; do
    if ! printf "%s\n" "$effective" | grep -Fqx "$setting"; then
      echo "sshd effective config is missing: $setting" >&2
      exit 1
    fi
  done
  grep -Eq "^mcpuser:NP:" /etc/shadow || {
    echo "mcpuser must have a non-crypt shadow password sentinel" >&2
    exit 1
  }
  ssh-keygen -q -t ed25519 -N "" -f /tmp/smoke_key
  chmod 600 /tmp/smoke_key
  ssh-keygen -y -f /tmp/smoke_key >/tmp/derived.pub
  cut -d " " -f 1,2 /tmp/derived.pub >/tmp/derived.normalized
  cut -d " " -f 1,2 /tmp/smoke_key.pub >/tmp/expected.normalized
  cmp /tmp/derived.normalized /tmp/expected.normalized
  cat /tmp/smoke_key.pub >> /home/mcpuser/.ssh/authorized_keys
  chown mcpuser:mcpuser /home/mcpuser/.ssh/authorized_keys
  chmod 600 /home/mcpuser/.ssh/authorized_keys
  /usr/sbin/sshd -D -e -o LogLevel=DEBUG1 -p 2222 >/tmp/sshd.log 2>&1 &
  sshd_pid=$!
  trap "kill $sshd_pid 2>/dev/null || true" EXIT HUP INT TERM
  connected=false
  n=0
  while [ "$n" -lt 8 ]; do
    if ssh -F /dev/null -vv -n \
      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
      -o IdentityAgent=none -o IdentitiesOnly=yes \
      -o ConnectTimeout=2 -o BatchMode=yes \
      -o PreferredAuthentications=publickey \
      -i /tmp/smoke_key -p 2222 mcpuser@127.0.0.1 true \
      >/tmp/pubkey.log 2>&1; then
      connected=true
      break
    fi
    n=$((n+1))
    sleep 1
  done
  if [ "$connected" != true ]; then
    echo "isolated public-key authentication failed" >&2
    tail -n 85 /tmp/pubkey.log >&2
    tail -n 85 /tmp/sshd.log >&2
    exit 1
  fi
  ssh_executor() {
    ssh -F /dev/null -n \
      -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
      -o IdentityAgent=none -o IdentitiesOnly=yes \
      -o ConnectTimeout=2 -o BatchMode=yes \
      -o PreferredAuthentications=publickey \
      -i /tmp/smoke_key -p 2222 mcpuser@127.0.0.1 "$@"
  }
  ssh_executor uv --version
  ssh_executor ruff --version
  ssh_executor python3 -m pytest --version
  # Torch/manylinux installability is proven separately by
  # ci-glibc-torch-probe.sh (needs network; this smoke stays offline).
  printf "%s\n" "answer = 42" >/tmp/ruff-smoke.py
  chmod 644 /tmp/ruff-smoke.py
  ssh_executor ruff check /tmp/ruff-smoke.py
'
echo "glibc sshd smoke OK"
