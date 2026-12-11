# Configure Ansible using the node-local Python environment.
# All required collections are bundled in the installed Ansible package.

set -Eeuo pipefail
source "$(dirname "${0}")/common.sh"
setup_bootstrap_error_trap "setup_ansible.sh"

: "${BOOTSTRAP_ANSIBLE_CFG_TIMEOUT_SECONDS:=120}"
: "${BOOTSTRAP_ANSIBLE_CFG_RETRIES:=3}"
readonly BOOTSTRAP_ANSIBLE_CFG_TIMEOUT_SECONDS
readonly BOOTSTRAP_ANSIBLE_CFG_RETRIES

trap '_bootstrap_log_exit $?' EXIT

# Load the node-local Python environment that provides Ansible and its collections.
echo "Starting setup_ansible.sh on host=$(hostname 2>/dev/null || echo unknown) user=$(id -un 2>/dev/null || echo unknown)"
echo "Activating virtualenv from ${VENV_PATH}/bin/activate"
source "${VENV_PATH}/bin/activate"
echo "Virtualenv activated; ansible=$(command -v ansible 2>/dev/null || echo missing)"

arch=$(uname -m)

# Scale Ansible forks with CPU count but cap concurrency to avoid overload.
threads=$(nproc)
forks=$(( threads * 8 ))
(( forks > 256 )) && forks=256
echo "Detected arch=${arch} threads=${threads} forks=${forks} ID=${ID:-unknown}"

if [[ "${ID}" == "ubuntu" ]]; then
  ansible_owner="ubuntu:ubuntu"
else
  ansible_owner="opc:opc"
fi
echo "Using ansible_owner=${ansible_owner}"

configure_ansible_cfg() {
  echo "Configuring /etc/ansible/ansible.cfg"

  if [[ ! -d /etc/ansible ]]; then
    sudo mkdir /etc/ansible
    sudo chown "${ansible_owner}" /etc/ansible
  fi

  # Build an Ansible config tuned for this bootstrap environment.
  echo "Generating base ansible.cfg via ansible-config"
  "${VENV_PATH}/bin/ansible-config" init --disabled -t all | sudo tee /etc/ansible/ansible.cfg > /dev/null
  sudo sed -i "s/^\(#\|;\)forks.*/forks = ${forks}/" /etc/ansible/ansible.cfg
  sudo sed -i "s/^\(#\|;\)fact_caching=.*/fact_caching=jsonfile/" /etc/ansible/ansible.cfg
  sudo sed -i "0,/^\(#\|;\)fact_caching_connection.*/s//fact_caching_connection=\/tmp\/ansible/" /etc/ansible/ansible.cfg
  sudo sed -i "s/^\(#\|;\)bin_ansible_callbacks.*/bin_ansible_callbacks=True/" /etc/ansible/ansible.cfg
  sudo sed -i "s/^\(#\|;\)retries.*/retries=5/" /etc/ansible/ansible.cfg
  sudo sed -i "s/^\(#\|;\)connect_timeout.*/connect_timeout=300/" /etc/ansible/ansible.cfg
  sudo sed -i "s/^\(#\|;\)command_timeout.*/command_timeout=120/" /etc/ansible/ansible.cfg
  sudo sed -i "s/^\(#\|;\)library=.*/library=\/config\/playbooks\/library/" /etc/ansible/ansible.cfg
  sudo sed -i "s/^\(#\|;\)facts_modules.*/facts_modules=setup, oci_hpc_facts/" /etc/ansible/ansible.cfg
  sudo sed -i "/^\[defaults\]/,/^\[/ s@^[#;]\?\(\(local\|remote\)_tmp\)\s*=.*@\1=/tmp/.ansible-tmp-\2@" /etc/ansible/ansible.cfg

  # Ensure the remote temp directory exists and is usable for any user (including become: true tasks)
  sudo mkdir -p /tmp/.ansible-tmp
  sudo chmod 1777 /tmp/.ansible-tmp

  # Replace the legacy yaml callback with the built-in default and enable YAML output
  sudo sed -i 's/^\([#;]\s*\)\?stdout_callback.*/stdout_callback = default/' /etc/ansible/ansible.cfg
  # Ensure the default callback outputs YAML (append the section if not present)
  if ! sudo grep -q '^\[callback_default\]' /etc/ansible/ansible.cfg; then
    sudo tee -a /etc/ansible/ansible.cfg >/dev/null <<'EOF'
[callback_default]
result_format = yaml
EOF
  else
    # Make sure result_format=yaml is set under [callback_default]
    sudo sed -i '/^\[callback_default\]/,/^\[/{s/^\([#;]\s*\)\?result_format.*/result_format = yaml/}' /etc/ansible/ansible.cfg
  fi
  echo "Finished configuring ansible.cfg"
}

configure_ansible_cfg_with_timeout() {
  local rc

  export VENV_PATH forks ansible_owner
  export -f configure_ansible_cfg

  if timeout --kill-after=300s "${BOOTSTRAP_ANSIBLE_CFG_TIMEOUT_SECONDS}s" bash -c 'configure_ansible_cfg'; then
    return 0
  else
    rc=$?
  fi

  case "${rc}" in
    124)
      echo "configure_ansible_cfg timed out after ${BOOTSTRAP_ANSIBLE_CFG_TIMEOUT_SECONDS}s"
      ;;
    137)
      echo "configure_ansible_cfg was killed after timeout grace period"
      ;;
    *)
      echo "configure_ansible_cfg failed rc=${rc}"
      ;;
  esac

  return "${rc}"
}

run_with_retry "${BOOTSTRAP_ANSIBLE_CFG_RETRIES}" 2 "configure_ansible_cfg" configure_ansible_cfg_with_timeout
echo "Ansible config phase complete"

echo "setup_ansible.sh complete"
