source /etc/os-release

export ID
export VERSION
export VERSION_ID
export VERSION_MAJOR="$(echo "${VERSION_ID}" | awk -F. '{print $1}')"

export UV_INSTALL_DIR="/opt/oci-hpc"
export PATH="/opt/oci-hpc/bin:${PATH}"
export UV_CACHE_DIR="${UV_INSTALL_DIR}/cache/uv"
export UV_PYTHON_INSTALL_DIR="${UV_INSTALL_DIR}/python"
export UV_PYTHON_BIN_DIR="${UV_INSTALL_DIR}/bin"
export VENV_PATH="${UV_INSTALL_DIR}/venv"
export UV_TOOL_DIR="${UV_INSTALL_DIR}/tools"
export UV_TOOL_BIN_DIR="${UV_INSTALL_DIR}/bin"
