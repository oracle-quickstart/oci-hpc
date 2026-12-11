#!/usr/bin/env bash
#
# Prepare shared third-party wheels, then install a separate venv on every node.
# A shared lock protects wheelhouse creation; every node installs locally.
# Install node-local uv and managed Python before preparing Python packages.
# Healthchecks is installed on every node; only the controller requests mgmt.
set -eu -o pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${script_dir}/common.sh"

readonly WHEELHOUSE_DIR="/config/wheelhouse"
readonly SOURCE_DIR="/config/src"
export UV_NO_PROGRESS="yes"
export PIP_PROGRESS_BAR=off

# Generate the common Python package set.
build_requirements_content() {
  cat <<EOF_REQUIREMENTS
pip
oci-cli

# Ansible and dependencies required by its filters/modules
ansible
python-debian
oci
netaddr
PyMySQL

# used for rack-aware node ordering (and cluster admin)
ClusterShell

# metrics-exporter - nvml_metrics_exporter.py
psutil

# metrics-exporter - nvml_metrics_exporter.py, nvlink_counters_exporter.py
nvidia-ml-py

# metrics-exporter - pcie_faults_exporter.py
pyudev

# metrics-exporter
requests

# slurm monitoring
mysql-connector-python
requests

# metrics-exporter
prometheus_client

# oci-metrics-telegraf - oci_metrics_telegraf_filter.py
cachetools
influx-line-protocol
line-protocol-parser

# ons_webhook.py.j2
fastapi
uvicorn
EOF_REQUIREMENTS
}

# Build a package from a source directory copied into the node-local working directory.
build_local_wheel() {
  local package="${1}"

  cp -a "${SOURCE_DIR}/${package}" "${package}"
  uv build --no-config --no-sources --wheel --no-python-downloads \
    --python "${python_executable}" --out-dir wheels "${package}"
}

# Called under the shared lock. Published wheelhouse directories stay immutable.
prepare_wheelhouse() (
  local package="${1:-}"
  local -a local_wheels=()
  local work_dir=""
  local publish_tmp=""

  if [[ -d "${wheelhouse_path}" ]]; then
    if ! cmp -s <(printf '%s\n' "${requirements_content}") "${wheelhouse_path}/requirements.in"; then
      echo "Wheelhouse requirements mismatch at ${wheelhouse_path}; refusing to reuse it" >&2
      return 1
    fi
    echo "Wheelhouse already prepared: ${wheelhouse_path}"
    return
  fi

  trap 'rm -rf "${work_dir}" "${publish_tmp}"' EXIT

  work_dir=$(mktemp -d "${UV_INSTALL_DIR}/tmp/wheelhouse.XXXXXX")
  export TMPDIR="${work_dir}/tmp"
  mkdir -p "${TMPDIR}" "${work_dir}/wheels"
  cd "${work_dir}"
  printf '%s\n' "${requirements_content}" > wheels/requirements.in

  # Binary-only downloads were verified on Ubuntu 24.04, Python 3.12,
  # x86_64/aarch64, and CUDA 12/13. If a future dependency lacks a compatible
  # wheel, pin a wheel-backed release or supply a prebuilt wheel. Supporting
  # source builds would require revisiting build dependencies and validation.
  if [[ -n "${package}" ]]; then
    build_local_wheel "${package}"
    local_wheels=(wheels/*.whl)
  fi
  uv venv --no-config --seed --no-python-downloads --python "${python_executable}" downloader
  downloader/bin/python -m pip --cache-dir "${UV_CACHE_DIR}/pip" download \
    --only-binary=:all: --dest wheels -r wheels/requirements.in "${local_wheels[@]}"

  # Pin the downloaded set and its wheel hashes for offline installation.
  uv pip compile --no-config --python "${python_executable}" \
    --offline --no-index --no-build --find-links wheels \
    --generate-hashes --no-header --no-annotate wheels/requirements.in -o wheels/requirements.txt

  # uv tool install cannot enforce requirement hashes, so verify tool artifacts separately.
  if [[ -n "${package}" ]]; then
    (cd wheels && sha256sum ./*.whl requirements.in requirements.txt > SHA256SUMS)
  fi

  # Copy to FSS staging, then publish with a rename on the same filesystem.
  publish_tmp=$(mktemp -d "${wheelhouse_path}.tmp.XXXXXX")
  cp "${work_dir}/wheels/"* "${publish_tmp}/"
  mv "${publish_tmp}" "${wheelhouse_path}"
  echo "Published Python wheelhouse: ${wheelhouse_path}"
)

# Prepare an immutable release wheelhouse; source changes require a version bump.
prepare_local_wheelhouse() {
  local package="${1}"
  local extra="${2:-}"
  local package_version

  package_version=$(uv version --no-config --project "${SOURCE_DIR}/${package}" --short)
  requirements_content="${package}${extra:+[${extra}]}==${package_version}"
  wheelhouse_path="${WHEELHOUSE_DIR}/${package}/${package_version}/${platform}/python-${python_version}${extra:+-${extra}}"

  sudo install -d -o "${install_owner%:*}" -g "${install_owner#*:}" "$(dirname "${wheelhouse_path}")"
  run_with_mkdir_lock "${wheelhouse_path}.lock" "${package} wheelhouse" \
    "${BOOTSTRAP_PYTHON_INSTALL_LOCK_TIMEOUT_SECONDS}" prepare_wheelhouse "${package}"
}

install_python_environment() {
  local installed_requirements="${VENV_PATH}/.requirements.txt"

  # Reuse only when both the interpreter and the installed requirements match.
  if [[ "${VENV_PATH}/bin/python" -ef "${python_executable}" ]] &&
     cmp -s "${wheelhouse_path}/requirements.txt" "${installed_requirements}"; then
    echo "Local Python environment already installed: ${VENV_PATH}"
    return
  fi

  # Recreate incomplete environments or install a different selected wheel set.
  sudo rm -rf -- "${VENV_PATH}"
  uv venv --no-config --offline --no-python-downloads \
    --python "${python_executable}" "${VENV_PATH}"
  uv pip install --no-config --no-cache --python "${VENV_PATH}/bin/python" \
    --offline --no-index --no-build --require-hashes --link-mode=copy --compile-bytecode \
    --find-links "${wheelhouse_path}" -r "${wheelhouse_path}/requirements.txt"
  uv pip check --no-config --python "${VENV_PATH}/bin/python"
  cp "${wheelhouse_path}/requirements.txt" "${installed_requirements}"
  echo "Installed local Python environment: ${VENV_PATH}"
}

# Install each tool independently of the common environment and other tools.
install_tool() {
  local wheelhouse_path="${1}"
  local toolname="${2}"
  local tool_path="${UV_TOOL_DIR}/${toolname}"
  local installed_requirements="${tool_path}/.requirements.txt"

  if [[ "${tool_path}/bin/python" -ef "${python_executable}" ]] &&
     cmp -s "${wheelhouse_path}/requirements.txt" "${installed_requirements}"; then
    echo "Local ${toolname} tool already installed: ${tool_path}"
    return
  fi

  # Clear installation marker.
  rm -f "${installed_requirements}"

  # uv tool install has no --require-hashes option; verify all published files
  # before installing offline with the artifact set's exact version constraints.
  (cd "${wheelhouse_path}" && sha256sum -c SHA256SUMS)
  uv tool install --no-config --offline --no-index --no-build --no-python-downloads \
    --python "${python_executable}" --link-mode=copy --force --compile-bytecode \
    --find-links "${wheelhouse_path}" --constraints "${wheelhouse_path}/requirements.txt" \
    "$(cat "${wheelhouse_path}/requirements.in")"
  uv pip check --no-config --python "${tool_path}/bin/python"
  cp "${wheelhouse_path}/requirements.txt" "${installed_requirements}"
  echo "Installed isolated ${toolname} tool: ${tool_path}"
}

main() {
  local install_owner
  local python_version
  local python_executable
  local cuda_major=12
  local requirements_content
  local requirements_hash
  local platform
  local wheelhouse_path

  if [[ "${ID}" == "ubuntu" ]]; then
    install_owner="ubuntu:ubuntu"
  else
    install_owner="opc:opc"
  fi
  sudo install -d -o "${install_owner%:*}" -g "${install_owner#*:}" \
    "${UV_INSTALL_DIR}/tmp" "${UV_CACHE_DIR}" "${UV_TOOL_DIR}" "${UV_TOOL_BIN_DIR}"
  bash "${script_dir}/setup_uv.sh"

  # Install the pinned interpreter locally from the shared archive mirror.
  python_version=$(bash "${script_dir}/setup_python.sh")
  python_executable=$(uv python find --no-config --managed-python \
    --no-python-downloads --offline "${python_version}")
  if compgen -G "/usr/local/cuda-13*" >/dev/null; then
    cuda_major=13
  elif ! compgen -G "/usr/local/cuda-12*" >/dev/null; then
    echo "/usr/local/cuda not found. Defaulting to CUDA 12" >&2
  fi
  requirements_content=$(build_requirements_content)
  # Hash the exact content written to requirements.in, including its final newline.
  requirements_hash=$(printf '%s\n' "${requirements_content}" | sha256sum | cut -c1-7)
  platform="${ID^}_${VERSION_ID}_$(uname -m)"
  wheelhouse_path="${WHEELHOUSE_DIR}/${platform}/python-${python_version}-cuda${cuda_major}-req-${requirements_hash}"

  sudo install -d -o "${install_owner%:*}" -g "${install_owner#*:}" "${WHEELHOUSE_DIR}/${platform}"
  run_with_mkdir_lock "${wheelhouse_path}.lock" "Python wheelhouse" \
    "${BOOTSTRAP_PYTHON_INSTALL_LOCK_TIMEOUT_SECONDS}" prepare_wheelhouse
  install_python_environment

  # Expose Ansible and ClusterShell commands alongside the other stack entry points.
  ln -sf "${VENV_PATH}"/bin/ansible* "${UV_TOOL_BIN_DIR}/"
  ln -sf "${VENV_PATH}"/bin/{clush,nodeset,clubak,cluset} "${UV_TOOL_BIN_DIR}/"
  sudo ln -sf "${UV_TOOL_BIN_DIR}"/{clush,nodeset,clubak,cluset} /usr/local/bin/

  # Make the wheelhouse-installed OCI CLI available to shells and sudo.
  ln -sf "${VENV_PATH}/bin/oci" "${UV_TOOL_BIN_DIR}/oci"
  sudo ln -sf "${UV_TOOL_BIN_DIR}/oci" /usr/local/bin/oci
  # Generate completion for the installed CLI/Click version.
  sudo install -d -m 0755 /etc/bash_completion.d
  _OCI_COMPLETE=bash_source "${VENV_PATH}/bin/oci" | sudo tee /etc/bash_completion.d/oci > /dev/null
  sudo chmod 0644 /etc/bash_completion.d/oci

  # Match the healthchecks role in site/compute/login/monitoring playbooks.
  prepare_local_wheelhouse healthchecks "cuda${cuda_major}"
  UV_TOOL_BIN_DIR="${UV_INSTALL_DIR}/healthchecks" install_tool "${wheelhouse_path}" healthchecks

  # Only controller.sh requests mgmt; other nodes use the SSH wrapper.
  if [[ "${1:-}" != "--install-mgmt" ]]; then
    return
  fi

  prepare_local_wheelhouse mgmt
  install_tool "${wheelhouse_path}" mgmt
}

main "$@"
