#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

INTEGRATION_IMAGE="integration:ground-ext-v3-git-20261226"
TRAFFIC_IMAGE="leo-traffic-source:isis-v6-v3-git-20261226"

usage() {
  cat <<'EOF'
Usage: ./deployment/verify-images.sh [OPTIONS]

Verify both candidate Docker images against this Git working tree:
  - Image existence, IDs and sizes
  - Byte-for-byte SHA256 match of shared files across Git tree and both images
  - Required runtime tools (python3, iperf3 with --fq-rate, vtysh, zebra, isisd, ip, tc)
  - Integration & traffic-source module imports plus demands_v3.json/demands_ext12_v3_tcp.json consistency

Options:
  --integration-image <name:tag>  Integration image tag
  --traffic-image <name:tag>      Traffic-source image tag
  -h, --help                      Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --integration-image) INTEGRATION_IMAGE="$2"; shift 2 ;;
    --traffic-image) TRAFFIC_IMAGE="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

for img in "${INTEGRATION_IMAGE}" "${TRAFFIC_IMAGE}"; do
  docker image inspect "${img}" >/dev/null 2>&1 || { echo "ERROR: image not found: ${img}" >&2; exit 1; }
done

echo "=== 1. Image Metadata & Git Revision Check ==="
EXPECTED_REV="$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || true)"
for img in "${INTEGRATION_IMAGE}" "${TRAFFIC_IMAGE}"; do
  id="$(docker image inspect --format '{{.Id}}' "${img}")"
  size="$(docker image inspect --format '{{.Size}}' "${img}")"
  rev="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "${img}")"
  echo "  ${img}: id=${id} size=${size} revision=${rev}"
  if [[ -n "${EXPECTED_REV}" && "${rev}" != "${EXPECTED_REV}" ]]; then
    echo "ERROR: image ${img} revision '${rev}' != git HEAD '${EXPECTED_REV}'. Rebuild after git commit." >&2
    exit 1
  fi
done

echo "=== 2. Shared Core File SHA256 Consistency (Git vs Integration vs Traffic-Source) ==="
shared_files=(
  "throughput/bin/leo_throughput_agent.py"
  "throughput/bin/iperf3_wrap.py"
  "throughput/lib/leo_throughput/redis_source.py"
  "throughput/lib/leo_throughput/redis_client.py"
)

for rel in "${shared_files[@]}"; do
  git_hash="$(sha256sum "${REPO_ROOT}/${rel}" | awk '{print $1}')"
  int_hash="$(docker run --rm --entrypoint /bin/sh "${INTEGRATION_IMAGE}" -c "sha256sum '/LEO_TE_Controller/${rel}' | awk '{print \$1}'")"
  src_hash="$(docker run --rm --entrypoint /bin/sh "${TRAFFIC_IMAGE}" -c "sha256sum '/LEO_TE_Controller/${rel}' | awk '{print \$1}'")"
  if [[ "${git_hash}" != "${int_hash}" || "${git_hash}" != "${src_hash}" ]]; then
    echo "ERROR: SHA256 mismatch on ${rel}" >&2
    echo "  git: ${git_hash}" >&2
    echo "  int: ${int_hash}" >&2
    echo "  src: ${src_hash}" >&2
    exit 1
  fi
  echo "  OK ${rel}: ${git_hash}"
done

echo "=== 3. Integration Image Functional & Tool Check ==="
docker run --rm --entrypoint /bin/sh "${INTEGRATION_IMAGE}" -c '
set -eu
for bin in python3 iperf3 vtysh ip tc; do
  command -v "$bin" >/dev/null 2>&1 || { echo "missing $bin" >&2; exit 1; }
done
iperf3 --help 2>&1 | grep -q -- "--fq-rate" || { echo "iperf3 missing --fq-rate" >&2; exit 1; }
test -x /route_monitor.sh
test -x /clear_srv6.sh
test -x /monitor_6504.sh
test -x /LEO_TE_Controller/run_integrate.sh
sh /clear_srv6.sh --help >/dev/null
sh /monitor_6504.sh --help >/dev/null
grep -q "GROUND_SENDER_PREFIX" /route_monitor.sh || { echo "route_monitor.sh missing GROUND_SENDER_PREFIX" >&2; exit 1; }
PYTHONDONTWRITEBYTECODE=1 python3 -B - <<PY
import json, sys
sys.path.insert(0, "/LEO_TE_Controller")
from integration.benchmark_workflow_integrate import prepare_demands, resolve_endpoint_identity
from integration.node_ops_integrate import is_encap_seg6_line
from integration.queue_agent_integrate import configured_ports
assert is_encap_seg6_line("fc00:2:2::1 encap seg6 mode encap segs 1 [ fc00:1:2::1 ] dev eth1")
assert not is_encap_seg6_line("fc00:1:1::/48 encap seg6local action End dev lo")
d = json.load(open("/demands_ext12_v3_tcp.json", encoding="utf-8"))
d_short = json.load(open("/demands_v3.json", encoding="utf-8"))
assert d_short == d
short_tcp = sum(1 for x in d_short if x.get("protocol") == "tcp")
short_udp = sum(1 for x in d_short if x.get("protocol") == "udp")
assert len(d_short) == 24 and short_tcp == 11 and short_udp == 13
addrs = {f"L{r:02d}{n:02d}": f"fc00:{r}:{n}::1" for r in range(1,7) for n in range(1,12)}
acc, sk = prepare_demands(d, addrs, {"class_1_urllc","class_2_embb","class_3_background"})
assert len(acc) == 24 and not sk
assert configured_ports("interface eth0\n ipv6 router isis SRv6\ninterface eth1\n ipv6 router isis SRv6\ninterface eth5\n ipv6 router isis SRv6\n") == ["eth1"]
neigh = "Area SRv6:\n  System Id           Interface   L  State        Holdtime SNPA\n  0000.0003.0006      eth0        1  Up           28       0000.0000.0000\n"
assert resolve_endpoint_identity(identities=set(), neighbor_text=neigh, status_file="/missing", environ={}) == "SRC_L0306"
print("integration-functional-check-ok")
PY
'

echo "=== 4. Traffic-Source Image Functional & Tool Check ==="
docker run --rm --entrypoint /bin/sh "${TRAFFIC_IMAGE}" -c '
set -eu
for bin in python3 iperf3 vtysh ip tc; do
  command -v "$bin" >/dev/null 2>&1 || { echo "missing $bin" >&2; exit 1; }
done
test -x /usr/lib/frr/zebra
test -x /usr/lib/frr/isisd
grep -q "^isisd=yes" /etc/frr/daemons
test -x /usr/local/bin/traffic_source_init.py
test -x /usr/local/bin/start-traffic-source.sh
test -x /clear_srv6.sh
test -x /monitor_6504.sh
test -x /LEO_TE_Controller/run_integrate.sh
sh /clear_srv6.sh --help >/dev/null
sh /monitor_6504.sh --help >/dev/null
iperf3 --help 2>&1 | grep -q -- "--fq-rate" || { echo "iperf3 missing --fq-rate" >&2; exit 1; }
PYTHONDONTWRITEBYTECODE=1 python3 -B - <<PY
import importlib.util, json, sys, types
import redis, yaml, networkx
sys.path.insert(0, "/LEO_TE_Controller")
from integration.benchmark_workflow_integrate import resolve_endpoint_identity
from integration.node_ops_integrate import is_encap_seg6_line
assert is_encap_seg6_line("fc00:2:2::1 encap seg6 mode encap segs 1 [ fc00:1:2::1 ] dev eth1")
spec = importlib.util.spec_from_file_location("agent", "/LEO_TE_Controller/throughput/bin/leo_throughput_agent.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
d = json.load(open("/demands_ext12_v3_tcp.json", encoding="utf-8"))
d_short = json.load(open("/demands_v3.json", encoding="utf-8"))
assert d_short == d
short_tcp = sum(1 for x in d_short if x.get("protocol") == "tcp")
short_udp = sum(1 for x in d_short if x.get("protocol") == "udp")
assert len(d_short) == 24 and short_tcp == 11 and short_udp == 13
mod.validate_demands(d)
neigh = "Area SRv6:\n  System Id           Interface   L  State        Holdtime SNPA\n  L0306               eth0        1  Up           28       0000.0000.0000\n"
assert resolve_endpoint_identity(identities=set(), neighbor_text=neigh, status_file="/missing", environ={}) == "SRC_L0306"
args = types.SimpleNamespace(node="SRC_L0306", family="ipv6", native=False, transport_mode="mixed",
                             port_base=5201, source_port_base=42001, destination_address_type="loopback", payload_bytes=1200)
nmap = {f"L{r:02d}{n:02d}": {"loopback_ipv6": f"fc00:{r}:{n}::1"} for r in range(1,7) for n in range(1,12)}
flows = mod.prepare_flows(d, args, nmap)
tcp = sum(1 for f in flows if f["transport"] == "tcp")
udp = sum(1 for f in flows if f["transport"] == "udp")
assert len(flows) == 24 and tcp == 11 and udp == 13
print("traffic-source-functional-check-ok", f"tcp={tcp} udp={udp}")
PY
'

echo "=== ALL IMAGE CHECKS PASSED ==="
