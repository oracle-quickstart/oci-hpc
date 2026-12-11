#!/bin/bash
exec >> /var/log/slurm/suspend.log 2>&1
# Expand the hostlist from the first argument
hosts=$(scontrol show hostnames "$1")

echo "$(date)"
/opt/oci-hpc/bin/mgmt nodes terminate --nodes "$(echo "$hosts" | paste -sd, -)" --no-wait
