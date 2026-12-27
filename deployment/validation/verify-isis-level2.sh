#!/usr/bin/env bash
set -euo pipefail

# Lightweight 2-container IS-IS Level-2 adjacency verification for the standalone
# traffic-source image (scale1200 / Level-2-only mode, satellite eth5 <-> source eth0).
INTEGRATION_IMAGE="${GROUND_EXT_INTEGRATION_IMAGE:-integration:ground-ext-v3-git-20261226}"
TRAFFIC_IMAGE="${GROUND_EXT_TRAFFIC_IMAGE:-leo-traffic-source:isis-v6-v3-git-20261226}"
TOKEN="l2chk$$"
SAT_C="v3-${TOKEN}-sat"
SRC_C="v3-${TOKEN}-src"
VA="vl2a$$"
VB="vl2b$$"
VA="${VA:0:14}"
VB="${VB:0:14}"

cleanup() {
  docker rm -f "${SRC_C}" "${SAT_C}" >/dev/null 2>&1 || true
  docker run --rm --privileged --net=host --entrypoint /bin/sh "${INTEGRATION_IMAGE}" -c "ip link del '${VA}' 2>/dev/null || true" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "=== Starting 2-container IS-IS Level-2 verification (sat eth5 <-> src eth0) ==="
docker run -d --name "${SAT_C}" --hostname SAT_L2 --network none --privileged \
  --label "v3-level2-verify=${TOKEN}" --entrypoint /bin/sh "${INTEGRATION_IMAGE}" -c "sleep 600" >/dev/null

docker run -d --name "${SRC_C}" --hostname SRC_L2_TEST --network none --privileged \
  --label "v3-level2-verify=${TOKEN}" \
  -e NODE_NAME=SRC_L2_TEST \
  -e TRAFFIC_ISIS_MODE=scale1200 \
  -e TRAFFIC_DETECT_TIMEOUT=20 \
  "${TRAFFIC_IMAGE}" >/dev/null

PID_SAT="$(docker inspect -f '{{.State.Pid}}' "${SAT_C}")"
PID_SRC="$(docker inspect -f '{{.State.Pid}}' "${SRC_C}")"

docker run --rm --privileged --net=host --pid=host --entrypoint /bin/sh "${INTEGRATION_IMAGE}" -c "
set -eu
ip link add '${VA}' type veth peer name '${VB}'
ip link set '${VA}' netns '${PID_SAT}' name eth5
ip link set '${VB}' netns '${PID_SRC}' name eth0
"

# Configure simulated Level-2 satellite on eth5
docker exec "${SAT_C}" /bin/sh -c '
set -eu
sysctl -w net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.all.forwarding=1 net.ipv6.conf.all.accept_ra=0 >/dev/null
ip link set lo up
ip -6 addr replace fc00:10:1::1/128 dev lo nodad
ip link set eth5 up
ip -6 addr replace fd00:100:1::1/64 dev eth5 nodad
sed -i -E "s/^(zebra|isisd)=.*/\1=yes/" /etc/frr/daemons
cat > /etc/frr/frr.conf <<EOF
frr defaults traditional
hostname SAT_L2
log file /var/log/frr/frr.log
!
interface lo
 ipv6 router isis OPENSN
 isis passive
 isis circuit-type level-2-only
!
interface eth5
 ipv6 router isis OPENSN
 isis circuit-type level-2-only
 isis network point-to-point
 isis hello-interval 3
 isis hello-multiplier 3
!
router isis OPENSN
 net 49.0001.0000.0010.0001.00
 is-type level-2-only
 metric-style wide
!
line vty
!
end
EOF
/usr/lib/frr/frrinit.sh start >/dev/null 2>&1
'

# Assign IPv6 addresses to traffic-source container (triggers traffic_source_init.py)
docker exec "${SRC_C}" /bin/sh -c '
set -eu
ip link set lo up
ip -6 addr replace fd00:200:1::1/128 dev lo nodad
ip link set eth0 up
ip -6 addr replace fd00:100:1::2/64 dev eth0 nodad
'

# Wait up to 30s for Level-2 adjacency Up and route learning
READY=0
for _ in $(seq 1 30); do
  if docker exec "${SRC_C}" vtysh -c "show isis neighbor" 2>/dev/null | grep -qE "2\s+Up"; then
    if docker exec "${SAT_C}" ip -6 route show fd00:200:1::1/128 2>/dev/null | grep -q "fd00:200:1::1" && \
       docker exec "${SRC_C}" ip -6 route show fc00:10:1::1/128 2>/dev/null | grep -q "fc00:10:1::1"; then
      READY=1
      break
    fi
  fi
  sleep 1
done

echo "--- Source status.json ---"
docker exec "${SRC_C}" cat /run/traffic-source/status.json 2>/dev/null || true
echo "--- Source show isis neighbor ---"
docker exec "${SRC_C}" vtysh -c "show isis neighbor" 2>/dev/null || true
echo "--- Source overload bit check ---"
docker exec "${SRC_C}" grep -E "is-type|set-overload-bit|circuit-type" /etc/frr/frr.conf || true
echo "--- Satellite route to source tx_ip ---"
docker exec "${SAT_C}" ip -6 route show fd00:200:1::1/128 || true
echo "--- Source route to satellite loopback ---"
docker exec "${SRC_C}" ip -6 route show fc00:10:1::1/128 || true

if [[ "${READY}" -ne 1 ]]; then
  echo "ERROR: IS-IS Level-2 adjacency or route learning did not converge within 30s" >&2
  exit 1
fi

docker exec "${SRC_C}" ping6 -c 2 -W 2 -I fd00:200:1::1 fc00:10:1::1
echo "=== IS-IS LEVEL-2 TRAFFIC-SOURCE VERIFICATION PASSED ==="
