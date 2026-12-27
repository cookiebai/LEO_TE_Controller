#!/bin/bash
set -u

echo "===== Standalone Traffic Source Starting ====="
echo "TRAFFIC_ISIS_MODE=${TRAFFIC_ISIS_MODE:-auto}"
echo "TRAFFIC_NODE_NAME=${TRAFFIC_NODE_NAME:-${NODE_NAME:-unknown}}"

python3 -B /usr/local/bin/traffic_source_init.py
rc=$?
if [ "$rc" -ne 0 ]; then
    echo "traffic-source initialization failed with rc=$rc" >&2
    exit "$rc"
fi

echo "===== Standalone Traffic Source Ready ====="
mkdir -p /var/log/frr
touch /var/log/frr/zebra.log /var/log/frr/isisd.log /var/log/traffic-source-init.log
exec tail -F /var/log/frr/zebra.log /var/log/frr/isisd.log /var/log/traffic-source-init.log
