#!/usr/bin/env bash
# Offline isolated smoke of the EXACT built SSHD image: no host ports or live volumes.
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "::error::sshd smoke requires an immutable image ID and Android SDK host path" >&2
  exit 2
fi
image_id="$1"
sdk_host_path="$2"
if [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "::error::sshd smoke requires an immutable local sha256 image ID" >&2
  exit 2
fi
# The CI job is a sibling of the executor, not the Docker daemon host.
# Validate the source syntax here, then let --mount reject a missing host
# source and verify the actual read-only mount inside the isolated executor.
if [[ ! "$sdk_host_path" =~ ^/([A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+$ ||
      "$sdk_host_path/" == */./* || "$sdk_host_path/" == */../* ]]; then
  echo "::error::sshd smoke requires an absolute Android SDK host path without traversal or mount-option characters" >&2
  exit 2
fi

docker run --rm --network none \
  --memory 1g --cpus 2.0 --pids-limit 256 \
  --mount "type=bind,src=${sdk_host_path},dst=/opt/android-sdk,readonly" \
  --entrypoint /usr/local/bin/sshd-entrypoint \
  "$image_id" /bin/sh -ec '
  set -eu
  if ! test -d /opt/android-sdk ||
     ! test -r /opt/android-sdk/platforms/android-36/android.jar ||
     ! grep -Eq "^[^ ]+ /opt/android-sdk [^ ]+ ro(,| )" /proc/mounts; then
    echo "Android SDK bind must be a readable directory mounted read-only with android-36/android.jar" >&2
    exit 1
  fi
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

  # Account must be enabled for SSH public keys but have no usable password.
  grep -Eq "^mcpuser:NP:" /etc/shadow || {
    echo "mcpuser must have a non-crypt shadow password sentinel" >&2
    exit 1
  }

  # Disposable key only in this one-shot test container, never in the image.
  ssh-keygen -q -t ed25519 -N "" -f /tmp/smoke_key
  # CI containers may use a permissive inherited umask: OpenSSH refuses
  # private keys with group/other access even when the server accepts the key.
  chmod 600 /tmp/smoke_key
  # Confirm that the test key really contains a readable signing private key.
  ssh-keygen -y -f /tmp/smoke_key >/tmp/derived.pub
  # The .pub line can include an optional comment; compare the key itself.
  cut -d " " -f 1,2 /tmp/derived.pub >/tmp/derived.normalized
  cut -d " " -f 1,2 /tmp/smoke_key.pub >/tmp/expected.normalized
  cmp /tmp/derived.normalized /tmp/expected.normalized
  cat /tmp/smoke_key.pub >> /home/mcpuser/.ssh/authorized_keys
  chown mcpuser:mcpuser /home/mcpuser/.ssh/authorized_keys
  chmod 600 /home/mcpuser/.ssh/authorized_keys

  # Keep diagnostics bounded and local to this disposable container.
  /usr/sbin/sshd -D -e -o LogLevel=DEBUG1 -p 2222 >/tmp/sshd.log 2>&1 &
  sshd_pid=$!
  trap "kill $sshd_pid 2>/dev/null || true" EXIT HUP INT TERM

  # Positive control: server starts and accepts a valid public key.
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
    echo "--- client diagnostic ---" >&2
    tail -n 85 /tmp/pubkey.log >&2
    echo "--- server diagnostic ---" >&2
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
  expect_remote_env() {
    name="$1"
    expected="$2"
    actual="$(ssh_executor printenv "$name")" || {
      echo "SSH command environment is missing $name" >&2
      exit 1
    }
    if [ "$actual" != "$expected" ]; then
      printf "SSH command environment %s: actual=%s expected=%s\n" "$name" "$actual" "$expected" >&2
      exit 1
    fi
  }
  expect_remote_env JAVA_HOME /usr/lib/jvm/java-17-openjdk
  expect_remote_env ANDROID_HOME /opt/android-sdk
  expect_remote_env ANDROID_SDK_ROOT /opt/android-sdk
  remote_path="$(ssh_executor printenv PATH)"
  case ":$remote_path:" in
    *:/usr/lib/jvm/java-17-openjdk/bin:*) ;;
    *) echo "SSH command PATH is missing Java 17: $remote_path" >&2; exit 1 ;;
  esac
  case ":$remote_path:" in
    *:/opt/android-sdk/platform-tools:*) ;;
    *) echo "SSH command PATH is missing Android platform-tools: $remote_path" >&2; exit 1 ;;
  esac
  ssh_executor java -version >/tmp/ssh-java.log 2>&1 || { cat /tmp/ssh-java.log >&2; exit 1; }
  ssh_executor adb version >/tmp/ssh-adb.log 2>&1 || { cat /tmp/ssh-adb.log >&2; exit 1; }
  ssh_executor /opt/android-sdk/build-tools/36.0.0/aapt2 version >/tmp/ssh-aapt2.log 2>&1 || { cat /tmp/ssh-aapt2.log >&2; exit 1; }
  ssh_executor test -r /opt/android-sdk/platforms/android-36/android.jar

  # The same image is also the standalone verifier toolchain.
  printf "%s\n" "answer = 42" >/tmp/ruff-smoke.py
  chmod 644 /tmp/ruff-smoke.py
  ssh_executor ruff --version
  ssh_executor ruff check --isolated --no-cache /tmp/ruff-smoke.py

  # Negative control: password-only login must never be accepted or offered.
  if ssh -F /dev/null -vv -n \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -o PubkeyAuthentication=no -o KbdInteractiveAuthentication=no \
    -o PasswordAuthentication=yes -o PreferredAuthentications=password \
    -o NumberOfPasswordPrompts=0 -o BatchMode=yes -o ConnectTimeout=3 \
    -p 2222 mcpuser@127.0.0.1 true >/tmp/deny.log 2>&1; then
    echo "password-only login unexpectedly succeeded" >&2
    exit 1
  fi
  if ! grep -Fq "Authentications that can continue: publickey" /tmp/deny.log; then
    echo "SSH client did not prove server offered publickey-only auth" >&2
    cat /tmp/deny.log >&2
    exit 1
  fi
  if grep -Eq "Authentications that can continue:.*(password|keyboard-interactive)" /tmp/deny.log; then
    echo "SSHD advertised disallowed password or interactive auth" >&2
    exit 1
  fi
  echo "isolated SSHD config + publickey success + password denial + Android SDK SSH environment: PASS"
'

# Match the candidate verifier's non-root, read-only execution boundary.
# Only the exact checked-out dependency inputs enter disposable tmpfs via
# stdin. No host source mounts, credentials, network or package installation.
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tar -C "$repo_root" -cf - pyproject.toml uv.lock |
docker run --rm --network none -i \
  --memory 1g --cpus 2.0 --pids-limit 256 \
  --user mcpuser --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --tmpfs /tmp:rw,nosuid,nodev,size=32m,mode=1777 \
  --entrypoint /bin/sh "$image_id" -ec '
  fixture="$(mktemp -d)"
  tar -xf - -C "$fixture"
  cd "$fixture"
  inputs="$(sha256sum pyproject.toml uv.lock)"
  # Metadata of fixed public image artifacts only; never read secrets or
  # dump caller environment on failure. Distinguish image admission from
  # source-lock admission before running the lint.
  stat -c "%n type=%F uid=%u mode=%a links=%h" \
    / /usr /usr/bin /usr/bin/uv /usr/bin/ruff \
    /usr/local /usr/local/share /usr/local/share/mcp-verifier \
    /usr/local/share/mcp-verifier/ruff \
    /usr/local/share/mcp-verifier/ruff/requirements.txt \
    /usr/local/share/mcp-verifier/ruff/binary.sha256 \
    /usr/local/libexec/mcp-verifier/locked-ruff-admission.py
  /usr/bin/python3 -I -S -B /usr/local/libexec/mcp-verifier/locked-ruff-admission.py --verify-image
  /usr/bin/python3 -I -S -B /usr/local/libexec/mcp-verifier/locked-ruff-admission.py "$fixture"
  printf "%s\n" "answer = 42" > sample.py
  /usr/bin/ruff check --no-cache sample.py
  test ! -e .venv
  test ! -e .ruff_cache
  test "$(sha256sum pyproject.toml uv.lock)" = "$inputs"
  touch uv.toml
  if /usr/bin/python3 -I -S -B /usr/local/libexec/mcp-verifier/locked-ruff-admission.py "$fixture"; then
    echo "unsupported uv configuration unexpectedly admitted" >&2
    exit 1
  else
    test "$?" = 3
  fi
  echo "locked image Ruff admission (real Gateway graph, offline, no venv): PASS"
  ruff --version
  printf "%s\n" "answer = 42" |
    ruff check --isolated --no-cache --stdin-filename smoke.py -
  if output="$(printf "%s\n" "print(undefined_name)" |
    ruff check --isolated --no-cache --stdin-filename smoke.py - 2>&1)"; then
    echo "standalone verifier Ruff failed to detect undefined name" >&2
    exit 1
  else
    rc=$?
    printf "%s\n" "$output"
    test "$rc" = 1
    printf "%s\n" "$output" | grep -q F821
  fi
  echo "standalone verifier Ruff positive + negative controls: PASS"
  printf "%s\n" "[pytest]" > standalone-pytest.ini
  printf "%s\n" "def test_pass(): assert True" > test_standalone.py
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -B -m pytest -c standalone-pytest.ini -q -p no:cacheprovider test_standalone.py
  printf "%s\n" "def test_fail(): assert False" > test_standalone_fail.py
  if PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -B -m pytest -c standalone-pytest.ini -q -p no:cacheprovider test_standalone_fail.py; then
    echo "pytest failed to detect failing assertion" >&2
    exit 1
  else
    test "$?" = 1
  fi
  echo "standalone verifier pytest positive + negative controls: PASS"
'
