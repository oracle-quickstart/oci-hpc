#!/usr/bin/env bash
set -o pipefail

if [[ $# -ne 1 || -z $1 || $1 == -* ]]; then
  echo "Usage: $0 <host>" >&2
  exit 2
fi

if ! interfaces=$(ssh -- "$1" /usr/sbin/ip -j addr | jq -r \
  '.[] | select(.ifname | test("rdma")) | select(.addr_info[0].local != null) | .ifname + " " + .addr_info[0].local'); then
  echo "Failed to discover RDMA interfaces on $1" >&2
  exit 1
fi
if [[ -z $interfaces ]]; then
  echo "No RDMA interface addresses found on $1" >&2
  exit 1
fi

status=0
while read -r interface address; do
  ping -q -I "$interface" -c 1 "$address" || status=1
done <<< "$interfaces"
exit "$status"
