#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

TAG="integration:ground-ext-v3-git-20261226"
BASE_IMAGE="integration:latest"
NO_CACHE=0
CHECK_ONLY=0
ALLOW_OVERWRITE=0

PROTECTED_TAGS=(
  "integration:latest"
  "integration:ground-ext-udp-20261223"
  "integration:ground-ext-v3-tcp-20261224"
  "integration:ground-ext-v3-tcp-20261224-v2"
  "integration:ground-ext-v3-tcp-20261226-v3"
)

usage() {
  cat <<'EOF'
Usage: ./deployment/integration/build.sh [OPTIONS]

Build the LEO TE integration Docker image directly from this Git repository.

Options:
  --tag <name:tag>         Target image tag (default: integration:ground-ext-v3-git-20261226)
  --base-image <name:tag>  Base integration image (default: integration:latest)
  --no-cache               Pass --no-cache to docker build
  --check-only             Run pre-build static & environment checks only
  --allow-overwrite        Allow building over a protected image tag
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tag) TAG="$2"; shift 2 ;;
    --base-image) BASE_IMAGE="$2"; shift 2 ;;
    --no-cache) NO_CACHE=1; shift ;;
    --check-only) CHECK_ONLY=1; shift ;;
    --allow-overwrite) ALLOW_OVERWRITE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

for protected in "${PROTECTED_TAGS[@]}"; do
  if [[ "$TAG" == "$protected" && "$ALLOW_OVERWRITE" -ne 1 ]]; then
    echo "ERROR: refusing to overwrite protected image tag '${TAG}'. Pass --tag <new:tag> or --allow-overwrite." >&2
    exit 1
  fi
done

echo "[preflight] repo root: ${REPO_ROOT}"
echo "[preflight] target tag: ${TAG}"
echo "[preflight] base image: ${BASE_IMAGE}"

command -v docker >/dev/null 2>&1 || { echo "ERROR: docker not found in PATH" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 not found in PATH" >&2; exit 1; }

required_files=(
  "run_integrate.sh"
  "deployment/integration/Dockerfile"
  "deployment/integration/route_monitor.sh"
  "deployment/node-ops/clear_srv6.sh"
  "deployment/node-ops/monitor_6504.sh"
  "integration/node_ops_integrate.py"
  "integration/benchmark_workflow_integrate.py"
  "integration/lsdb_integrate.py"
  "integration/manual_integrate.py"
  "integration/policy_apply_integrate.py"
  "integration/queue_agent_integrate.py"
  "throughput/bin/leo_throughput_agent.py"
  "throughput/bin/iperf3_wrap.py"
  "throughput/lib/leo_throughput/redis_client.py"
  "throughput/lib/leo_throughput/redis_source.py"
  "config/controller.yaml"
  "config/controller_integrate.yaml"
  "tests/fixtures/traffic_source_v3/demands_ext12.json"
  "tests/fixtures/traffic_source_v3/demands_ext12_v3_tcp.json"
)
for rel in "${required_files[@]}"; do
  if [[ ! -f "${REPO_ROOT}/${rel}" ]]; then
    echo "ERROR: required file missing: ${REPO_ROOT}/${rel}" >&2
    exit 1
  fi
done

echo "[preflight] checking shell & Python syntax..."
bash -n "${REPO_ROOT}/deployment/integration/route_monitor.sh"
bash -n "${REPO_ROOT}/deployment/node-ops/clear_srv6.sh"
bash -n "${REPO_ROOT}/deployment/node-ops/monitor_6504.sh"
PYTHONDONTWRITEBYTECODE=1 python3 -B -m py_compile \
  "${REPO_ROOT}/integration/node_ops_integrate.py" \
  "${REPO_ROOT}/integration/benchmark_prepare_integrate.py" \
  "${REPO_ROOT}/integration/benchmark_workflow_integrate.py" \
  "${REPO_ROOT}/integration/lsdb_integrate.py" \
  "${REPO_ROOT}/integration/lyapunov_solver_integrate.py" \
  "${REPO_ROOT}/integration/manual_integrate.py" \
  "${REPO_ROOT}/integration/network_fallback_integrate.py" \
  "${REPO_ROOT}/integration/policy_apply_integrate.py" \
  "${REPO_ROOT}/integration/queue_agent_integrate.py" \
  "${REPO_ROOT}/integration/queue_db_integrate.py" \
  "${REPO_ROOT}/integration/throughput_store_integrate.py" \
  "${REPO_ROOT}/throughput/bin/leo_throughput_agent.py" \
  "${REPO_ROOT}/throughput/bin/iperf3_wrap.py" \
  "${REPO_ROOT}/throughput/lib/leo_throughput/redis_client.py" \
  "${REPO_ROOT}/throughput/lib/leo_throughput/redis_source.py"

if ! docker image inspect "${BASE_IMAGE}" >/dev/null 2>&1; then
  echo "ERROR: base image '${BASE_IMAGE}' not found locally. Load it first or pass --base-image." >&2
  exit 1
fi

if [[ "$CHECK_ONLY" -eq 1 ]]; then
  echo "[preflight] OK (--check-only mode, skipping docker build)"
  exit 0
fi

GIT_COMMIT="$(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null || echo unknown)"
BUILD_DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

build_cmd=(
  docker build
  -f "${REPO_ROOT}/deployment/integration/Dockerfile"
  -t "${TAG}"
  --build-arg "BASE_IMAGE=${BASE_IMAGE}"
  --build-arg "GIT_COMMIT=${GIT_COMMIT}"
  --build-arg "BUILD_DATE=${BUILD_DATE}"
)
if [[ "$NO_CACHE" -eq 1 ]]; then
  build_cmd+=(--no-cache)
fi
build_cmd+=("${REPO_ROOT}")

echo "[build] running: ${build_cmd[*]}"
"${build_cmd[@]}"

IMG_ID="$(docker image inspect --format '{{.Id}}' "${TAG}")"
IMG_SIZE="$(docker image inspect --format '{{.Size}}' "${TAG}")"
echo "[done] image=${TAG} id=${IMG_ID} size=${IMG_SIZE} bytes"
