#!/usr/bin/env bash
set -euo pipefail

function_src="$1"
zip_path="$2"
build_dir="$(dirname "$zip_path")"
archive_dir="${build_dir}/archive"
requirements_file="${function_src}/requirements.txt"
function_code_dir="${function_src}/function"
python_version="${FUNCTION_PYTHON_VERSION:-3.12}"
python_abi="${FUNCTION_PYTHON_ABI:-cp312}"

if [ ! -f "$requirements_file" ] || [ ! -d "$function_code_dir" ]; then
  echo "Function source must contain requirements.txt and a function directory." >&2
  exit 1
fi

rm -rf "$archive_dir" "${build_dir}/wheels-x86" "${build_dir}/wheels-arm"
rm -f "$zip_path"
mkdir -p \
  "${archive_dir}/function" \
  "${archive_dir}/python" \
  "${archive_dir}/native/fn-arch-x86" \
  "${archive_dir}/native/fn-arch-arm" \
  "${build_dir}/wheels-x86" \
  "${build_dir}/wheels-arm"

cp -R "${function_code_dir}/." "${archive_dir}/function/"

for platform in manylinux2014_x86_64 manylinux2014_aarch64; do
  wheel_dir="${build_dir}/wheels-x86"
  if [ "$platform" = "manylinux2014_aarch64" ]; then
    wheel_dir="${build_dir}/wheels-arm"
  fi
  python3 -m pip download \
    -r "$requirements_file" \
    --no-cache-dir \
    --only-binary=:all: \
    --platform "$platform" \
    --implementation cp \
    --python-version "$python_version" \
    --abi "$python_abi" \
    -d "$wheel_dir" >&2
done

extract_wheels() {
  local wheel_dir="$1"
  local pure_target="$2"
  local native_target="$3"
  local extract_pure="$4"
  local wheel filename

  for wheel in "$wheel_dir"/*.whl; do
    [ -e "$wheel" ] || continue
    filename="$(basename "$wheel")"
    if [[ "$filename" == *-none-any.whl ]]; then
      if [ "$extract_pure" = "true" ]; then
        unzip -q -o "$wheel" -d "$pure_target"
      fi
    else
      unzip -q -o "$wheel" -d "$native_target"
    fi
  done
}

cleanup_tree() {
  local target_dir="$1"
  find "$target_dir" -type d -name __pycache__ -prune -exec rm -rf {} +
  find "$target_dir" -type f -name '*.pyc' -delete
  find "$target_dir" -type d -name '*.dist-info' -prune -exec rm -rf {} +
}

extract_wheels "${build_dir}/wheels-x86" "${archive_dir}/python" "${archive_dir}/native/fn-arch-x86" "true"
extract_wheels "${build_dir}/wheels-arm" "${archive_dir}/python" "${archive_dir}/native/fn-arch-arm" "false"

cleanup_tree "${archive_dir}/python"
cleanup_tree "${archive_dir}/native/fn-arch-x86"
cleanup_tree "${archive_dir}/native/fn-arch-arm"

(
  cd "$archive_dir"
  zip -rq "$zip_path" function python native
)

test -s "$zip_path"
unzip -tq "$zip_path" >/dev/null
