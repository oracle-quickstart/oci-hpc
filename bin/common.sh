#!/bin/bash
#
# Shared bootstrap helpers for setup scripts: logging traps and mkdir-based
# install locks used to coordinate one-time work across cluster nodes.

bootstrap_script_name=""

# Default wait times for cluster-wide one-time installs.
: "${BOOTSTRAP_PYTHON_INSTALL_LOCK_TIMEOUT_SECONDS:=1800}"
readonly BOOTSTRAP_PYTHON_INSTALL_LOCK_TIMEOUT_SECONDS

configure_hpc_apt_acquire() {
  local apt_conf_dir="/etc/apt/apt.conf.d"
  local apt_conf_file="${apt_conf_dir}/99-hpc-acquire"

  if ! command -v apt-get >/dev/null 2>&1; then
    return 0
  fi

  if [[ "${EUID}" -eq 0 ]]; then
    install -d -m 0755 "${apt_conf_dir}"
    cat >"${apt_conf_file}" <<'EOF'
Acquire::ForceIPv4 "true";
Acquire::Retries "2";
Acquire::http::Timeout "30";
Acquire::https::Timeout "30";
DPkg::Lock::Timeout "120";
EOF
  elif command -v sudo >/dev/null 2>&1; then
    sudo install -d -m 0755 "${apt_conf_dir}"
    sudo tee "${apt_conf_file}" >/dev/null <<'EOF'
Acquire::ForceIPv4 "true";
Acquire::Retries "2";
Acquire::http::Timeout "30";
Acquire::https::Timeout "30";
DPkg::Lock::Timeout "120";
EOF
  fi
}

# Emit uniform error/exit records so bootstrap failures are easy to correlate.
_bootstrap_log_error() {
  local rc="$1"
  local line="$2"
  local cmd="$3"
  local script_name="${bootstrap_script_name:-$(basename "$0")}"

  echo "ERROR script=${script_name} line=${line} rc=${rc} cmd=${cmd}"
}

_bootstrap_log_exit() {
  local rc="$1"
  local script_name="${bootstrap_script_name:-$(basename "$0")}"

  echo "EXIT script=${script_name} rc=${rc}"
}

setup_bootstrap_error_trap() {
  bootstrap_script_name="${1:-$(basename "$0")}"

  trap '_bootstrap_log_error $? $LINENO "$BASH_COMMAND"' ERR
}

setup_bootstrap_traps() {
  setup_bootstrap_error_trap "${1:-$(basename "$0")}"
  trap '_bootstrap_log_exit $?' EXIT
}

run_with_retry() {
  local max_attempts="${1}"
  local wait_time="${2}"
  local command_name="${3}"
  shift 3
  local attempt
  local rc=0

  for ((attempt = 1; attempt <= max_attempts; attempt++)); do
    echo "Attempt ${attempt} of ${max_attempts}: ${command_name}"
    if "$@"; then
      echo "${command_name} succeeded!"
      return 0
    else
      rc=$?
    fi

    echo "${command_name} failed."
    if (( attempt < max_attempts )); then
      echo "Retrying in (${wait_time})s ..."
      sleep "${wait_time}"
    fi
  done

  echo "Max attempts (${max_attempts}) reached for ${command_name}. Giving up."
  return "${rc}"
}

# Run a critical section in a subshell, releasing its lock on exit or interruption.
# Call directly for functions relying on errexit; Bash disables it in if/&&/|| callers.
run_with_mkdir_lock() (
  set -e
  local lock_dir="${1}"
  local lock_name="${2}"
  local timeout_seconds="${3}"
  shift 3
  local timeout
  local lock_hostname

  timeout=$(( SECONDS + timeout_seconds ))
  while (( SECONDS < timeout )); do
    if mkdir "${lock_dir}" 2>/dev/null; then
      trap 'rm -rf "${lock_dir}"' EXIT
      trap 'exit 130' INT
      trap 'exit 143' TERM
      hostname > "${lock_dir}/hostname" 2>/dev/null || true
      "$@"
      return
    fi

    lock_hostname="unknown"
    if [[ -f "${lock_dir}/hostname" ]]; then
      lock_hostname=$(cat "${lock_dir}/hostname" 2>/dev/null || true)
      [[ -n "${lock_hostname}" ]] || lock_hostname="unknown"
    fi

    echo "${lock_name} locked by ${lock_hostname}; waiting 1s remaining=$(( timeout - SECONDS ))s"
    sleep 1
  done

  echo "Timed out waiting for ${lock_name} lock: ${lock_dir}" >&2
  return 1
)
