#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

install_dir=/opt/oci-hpc/bin
version=$(jq -er '.uv.default.version' /config/version.json)

if installed_version=$("${install_dir}/uv" --version 2>/dev/null) &&
   [[ "${installed_version}" == "uv ${version}" ||
      "${installed_version}" == "uv ${version} "* ]]; then
  exit 0
fi

architecture=$(uname -m)
cache_dir="/config/3rdparty/${architecture}/bootstrap/uv"
cache_file="${cache_dir}/uv-${version}.tar.gz"

cache_uv() (
  [[ -s "${cache_file}" ]] && return 0
  tmp_file=$(mktemp "${cache_file}.tmp.XXXXXX") || return
  trap 'rm -f "${tmp_file}"' EXIT

  while IFS= read -r url; do
    url=$(printf '%s\n' "${url}" | sed \
      -e "s/{{ version }}/${version}/g" \
      -e "s/{{ architecture }}/${architecture}/g") || return

    if curl -fsSL "${url}" -o "${tmp_file}" &&
       tar -tzf "${tmp_file}" >/dev/null; then
      chmod 0644 "${tmp_file}" || return
      mv "${tmp_file}" "${cache_file}" || return
      return 0
    fi
  done < <(jq -er '.uv.default.url[]' /config/version.json)

  echo "Failed to cache uv ${version}" >&2
  return 1
)

mkdir -p "${cache_dir}"
if [[ ! -s "${cache_file}" ]]; then
  run_with_mkdir_lock "${cache_file}.lock" "uv cache" 600 cache_uv
fi

tmp_dir=$(mktemp -d)
trap 'rm -rf "${tmp_dir}"' EXIT
tar -xzf "${cache_file}" -C "${tmp_dir}" --strip-components=1
mkdir -p "${install_dir}"
install -m 0755 "${tmp_dir}/uv" "${tmp_dir}/uvx" "${install_dir}/"
