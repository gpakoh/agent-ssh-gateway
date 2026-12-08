#!/usr/bin/env bash
set -uo pipefail

max_attempts="${CI_DOCKER_BUILD_MAX_ATTEMPTS:-3}"
retry_delay_seconds="${CI_DOCKER_BUILD_RETRY_DELAY_SECONDS:-10}"

case "$max_attempts" in
  ''|*[!0-9]*|0) echo "invalid CI_DOCKER_BUILD_MAX_ATTEMPTS: $max_attempts" >&2; exit 2 ;;
esac
case "$retry_delay_seconds" in
  ''|*[!0-9]*) echo "invalid CI_DOCKER_BUILD_RETRY_DELAY_SECONDS: $retry_delay_seconds" >&2; exit 2 ;;
esac

log_file=$(mktemp)
cleanup() {
  rm -f "$log_file"
}
trap cleanup EXIT

is_transient_network_failure() {
  grep -Eqi \
    'TLS handshake timeout|i/o timeout|connection timed out|could not connect to|unable to connect to|no route to host|network is unreachable|proxyconnect tcp: dial tcp|connection reset by peer|Temporary failure in name resolution|no such host|net/http: request canceled|context deadline exceeded|client error \(Connect\)|operation timed out|502[[:space:]]+Bad Gateway|503[[:space:]]+Service Unavailable|504[[:space:]]+Gateway Timeout|500[[:space:]]+Internal Server Error|failed to (authorize|fetch anonymous token):.*Internal Server Error' \
    "$log_file"
}

original_args=("$@")
proxy_build_arg_present=0
iidfile=""
direct_args=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --iidfile)
      if [ "$#" -lt 2 ] || [ -z "$2" ] || [ -n "$iidfile" ]; then
        echo "expected one nonempty --iidfile path" >&2
        exit 2
      fi
      iidfile="$2"
      direct_args+=("$1" "$2")
      shift
      ;;
    --iidfile=*)
      if [ -z "${1#*=}" ] || [ -n "$iidfile" ]; then
        echo "expected one nonempty --iidfile path" >&2
        exit 2
      fi
      iidfile="${1#*=}"
      direct_args+=("$1")
      ;;
    --build-arg)
      direct_args+=("$1")
      shift
      if [ "$#" -eq 0 ]; then
        break
      fi
      case "$1" in
        http_proxy|https_proxy|all_proxy|ftp_proxy|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|FTP_PROXY)
          proxy_build_arg_present=1
          direct_args+=("$1=")
          ;;
        http_proxy=*|https_proxy=*|all_proxy=*|ftp_proxy=*|HTTP_PROXY=*|HTTPS_PROXY=*|ALL_PROXY=*|FTP_PROXY=*)
          proxy_build_arg_present=1
          direct_args+=("${1%%=*}=")
          ;;
        *)
          direct_args+=("$1")
          ;;
      esac
      ;;
    --build-arg=http_proxy|--build-arg=https_proxy|--build-arg=all_proxy|--build-arg=ftp_proxy|--build-arg=HTTP_PROXY|--build-arg=HTTPS_PROXY|--build-arg=ALL_PROXY|--build-arg=FTP_PROXY)
      proxy_build_arg_present=1
      direct_args+=("$1=")
      ;;
    --build-arg=http_proxy=*|--build-arg=https_proxy=*|--build-arg=all_proxy=*|--build-arg=ftp_proxy=*|--build-arg=HTTP_PROXY=*|--build-arg=HTTPS_PROXY=*|--build-arg=ALL_PROXY=*|--build-arg=FTP_PROXY=*)
      proxy_build_arg_present=1
      payload="${1#--build-arg=}"
      direct_args+=("--build-arg=${payload%%=*}=")
      ;;
    *)
      direct_args+=("$1")
      ;;
  esac
  shift
done

sanitize() {
  local value="${1:-}"
  if [ -z "$value" ]; then
    printf 'unknown'
    return 0
  fi
  printf '%s' "$value" | tr -c 'A-Za-z0-9._-' '_'
}

phase="unknown"
expect_dockerfile=0
for arg in "${original_args[@]}"; do
  if [ "$expect_dockerfile" -eq 1 ]; then
    phase=$(sanitize "$arg")
    expect_dockerfile=0
    continue
  fi
  case "$arg" in
    -f|--file)
      expect_dockerfile=1
      ;;
    -f=*|--file=*)
      phase=$(sanitize "${arg#*=}")
      ;;
    *)
      ;;
  esac
done

runner=$(sanitize "${RUNNER_NAME:-}")
run_id=$(sanitize "${GITHUB_RUN_ID:-}")
job=$(sanitize "${GITHUB_JOB:-}")

notice() {
  printf '::notice::docker-build-%s %s\n' "$1" "$2" >&2
}

# An image ID is evidence from one successful build, not from an earlier
# failed attempt. Reset only the caller's explicit output file, never a tag.
reset_iidfile() {
  [ -n "$iidfile" ] || return 0
  if [ -L "$iidfile" ] || { [ -e "$iidfile" ] && [ ! -f "$iidfile" ]; }; then
    echo "unsafe --iidfile output path" >&2
    return 2
  fi
  rm -f -- "$iidfile"
}

attempt=1
while [ "$attempt" -le "$max_attempts" ]; do
  reset_iidfile || exit 2
  : > "$log_file"
  start_epoch=$(date +%s)
  notice start "phase=${phase} runner=${runner} run_id=${run_id} job=${job} attempt=${attempt}/${max_attempts}"
  docker build "${original_args[@]}" 2>&1 | tee "$log_file"
  rc=${PIPESTATUS[0]}
  duration_s=$(( $(date +%s) - start_epoch ))

  if [ "$rc" -eq 0 ]; then
    notice end "phase=${phase} runner=${runner} run_id=${run_id} job=${job} attempt=${attempt}/${max_attempts} status=success duration_s=${duration_s}"
    exit 0
  fi

  if ! is_transient_network_failure; then
    notice end "phase=${phase} runner=${runner} run_id=${run_id} job=${job} attempt=${attempt}/${max_attempts} status=nonretryable_failure duration_s=${duration_s}"
    echo "docker build failed with a non-retryable error; not retrying" >&2
    exit "$rc"
  fi

  notice end "phase=${phase} runner=${runner} run_id=${run_id} job=${job} attempt=${attempt}/${max_attempts} status=transient_failure duration_s=${duration_s}"

  if [ "$attempt" -ge "$max_attempts" ]; then
    if [ "$proxy_build_arg_present" -eq 1 ]; then
      echo "::warning::docker build proxy retries exhausted; trying one direct fallback with proxy build args cleared" >&2
      reset_iidfile || exit 2
      : > "$log_file"
      start_epoch=$(date +%s)
      notice direct-fallback-start "phase=${phase} runner=${runner} run_id=${run_id} job=${job}"
      env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy \
        docker build "${direct_args[@]}" 2>&1 | tee "$log_file"
      direct_rc=${PIPESTATUS[0]}
      duration_s=$(( $(date +%s) - start_epoch ))
      if [ "$direct_rc" -eq 0 ]; then
        notice direct-fallback-end "phase=${phase} runner=${runner} run_id=${run_id} job=${job} status=success duration_s=${duration_s}"
        exit 0
      fi
      notice direct-fallback-end "phase=${phase} runner=${runner} run_id=${run_id} job=${job} status=failure duration_s=${duration_s}"
      echo "docker build direct fallback failed after ${attempt}/${max_attempts} transient-network proxy attempts" >&2
      exit "$direct_rc"
    fi
    echo "docker build failed after ${attempt}/${max_attempts} transient-network attempts" >&2
    exit "$rc"
  fi

  echo "::warning::docker build attempt ${attempt}/${max_attempts} hit a transient network/registry error; retrying" >&2
  if [ "$retry_delay_seconds" -gt 0 ]; then
    sleep "$retry_delay_seconds"
  fi
  attempt=$((attempt + 1))
done

exit 1

