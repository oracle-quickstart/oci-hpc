#!/usr/bin/env bash
# Install node-local Python from the shared archive mirror. Print its pinned
# version on stdout for setup_python_packages.sh; send progress to stderr.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

arch=$(uname -m)
os_selector="${ID}"
if [[ "${ID}" == "ol" ]]; then
  os_selector=oraclelinux
fi
python_source=$(jq -ec --arg os "${os_selector}" --arg major "${VERSION_MAJOR}" \
  '.python | .[$os + $major] // .[$os] // .default' /config/version.json)
python_version=$(jq -er '.version' <<< "${python_source}")
python_key="cpython-${python_version}-linux-${arch}-gnu"

cache_python() (
  [[ -s "${cache_file}" ]] && return 0
  tmp_file=$(mktemp "${cache_file}.tmp.XXXXXX") || return
  trap 'rm -f "${tmp_file}"' EXIT

  while IFS= read -r url; do
    if curl -fsSL "${url}" -o "${tmp_file}" &&
       tar -tzf "${tmp_file}" >/dev/null; then
      chmod 0644 "${tmp_file}" || return
      mv "${tmp_file}" "${cache_file}" || return
      return 0
    fi
  done <<< "${urls}"

  echo "Failed to cache Python ${python_version}" >&2
  return 1
)

mirror_dir="/config/3rdparty/${arch}/bootstrap/python"
if ! uv python find --managed-python --no-python-downloads --offline "${python_key}" >/dev/null 2>&1; then
  urls=$(jq -er '.url[]' <<< "${python_source}" | sed \
    -e "s/{{ version }}/${python_version}/g" \
    -e "s/{{ architecture }}/${arch}/g")
  # uv appends the upstream build/filename to --mirror and decodes %2B to '+'.
  archive_path="${urls%%$'\n'*}"
  archive_path="${archive_path#*/releases/download/}"
  cache_file="${mirror_dir}/${archive_path//%2B/+}"
  mkdir -p "$(dirname "${cache_file}")"
  if [[ ! -s "${cache_file}" ]]; then
    run_with_mkdir_lock "${cache_file}.lock" "Python cache" 600 cache_python >&2
  fi
fi

uv python install --offline --default --mirror "file://${mirror_dir}" "${python_key}" >&2

printf '%s\n' "${python_version}"
