#!/usr/bin/python
"""Read VNIC addresses using instance-principal authentication."""

from ansible.module_utils.basic import AnsibleModule
from oci.auth.signers import InstancePrincipalsSecurityTokenSigner
from oci.core import VirtualNetworkClient
from oci.exceptions import RequestException, ServiceError
from oci.retry import DEFAULT_RETRY_STRATEGY


def main():
    module = AnsibleModule(
        argument_spec={"vnic_id": {"type": "str", "required": True}},
        supports_check_mode=True,
    )
    try:
        signer = InstancePrincipalsSecurityTokenSigner()
        client = VirtualNetworkClient(
            {}, signer=signer, retry_strategy=DEFAULT_RETRY_STRATEGY
        )
        vnic = client.get_vnic(module.params["vnic_id"]).data
    except (RequestException, RuntimeError, ServiceError) as error:
        module.fail_json(msg=str(error))
    module.exit_json(
        changed=False,
        vnic={"private_ip": vnic.private_ip, "public_ip": vnic.public_ip},
    )


if __name__ == "__main__":
    main()
