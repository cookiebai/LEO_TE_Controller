#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

MODE="clean"
TAG="leo-traffic-source:isis-v6-v3-git-20261226"
BASE_IMAGE=""
PYDEPS_IMAGE="integration:latest"
NO_CACHE=0
CHECK_ONLY=0
ALLOW_OVERWRITE=0

PROTECTED_TAGS=(
  "leo-traffic-source:latest"
  "leo-traffic-source:isis-v6-20261218"
  "leo-traffic-source:isis-v6-v3-tcp-20261224"
  "leo-traffic-source:isis-v6-v3-tcp-20261224-v2"
  "leo-traffic-source:isis-v6-v3-tcp-20261226-v3"
)

usage() {
  cat <<'EOF'
Usage: ./deployment/traffic-source/build.sh [OPTIONS]

Build the standalone IS-ISv6 traffic-source Docker image directly from this Git repository.
Supports both clean multi-stage builds (from a base FRR router image) and fast incremental
overlay builds (from an existing leo-traffic-source image).

Options:
  --mode clean|incremental   Build mode (default: clean)
  --incremental              Shortcut for --mode incremental
  --tag <name:tag>           Target image tag (default: leo-traffic-source:isis-v6-v3-git-20261226)
  --base-image <name:tag>    Base image (clean default: auto-detect frr-srv6-node:latest or
                             realssd/satellite-router:scale-controlfix-20261121;
                             incremental default: leo-traffic-source:isis-v6-20261218)
  --pydeps-image <name:tag>  Clean mode only: image providing pure-Python deps (default: integration:latest)
  --no-cache                 Pass --no-cache to docker build
  --check-only               Run pre-build static & environment checks only
  --allow-overwrite          Allow building over a protected image tag
  -h, --help                 Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) MODE="$2"; shift 2 ;;
    --incremental) MODE="incremental"; shift ;;
    --tag) TAG="$2"; shift 2 ;;
    --base-image) BASE_IMAGE="$2"; shift 2 ;;
    --pydeps-image) PYDEPS_IMAGE="$2"; shift 2 ;;
    --no-cache) NO_CACHE=1; shift ;;
    --check-only) CHECK_ONLY=1; shift ;;
    --allow-overwrite) ALLOW_OVERWRITE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ "$MODE" != "clean" && "$MODE" != "incremental" ]]; then
  echo "ERROR: --mode must be 'clean' or 'incremental', got '${MODE}'" >&2
  exit 2
fi

for protected in "${PROTECTED_TAGS[@]}"; do
  if [[ "$TAG" == "$protected" && "$ALLOW_OVERWRITE" -ne 1 ]]; then
    echo "ERROR: refusing to overwrite protected image tag '${TAG}'. Pass --tag <new:tag> or --allow-overwrite." >&2
    exit 1
  fi
done

command -v docker >/dev/null 2>&1 || { echo "ERROR: docker not found in PATH" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 not found in PATH" >&2; exit 1; }

if [[ -z "$BASE_IMAGE" ]]; then
  if [[ "$MODE" == "clean" ]]; then
    if docker image inspect "frr-srv6-node:latest" >/dev/null 2>&1; then
      BASE_IMAGE="frr-srv6-node:latest"
    elif docker image inspect "realssd/satellite-router:scale-controlfix-20261121" >/dev/null 2>&1; then
      BASE_IMAGE="realssd/satellite-router:scale-controlfix-20261121"
    else
      echo "ERROR: no clean FRR base image found locally (tried frr-srv6-node:latest and realssd/satellite-router:scale-controlfix-20261121). Pass --base-image." >&2
      exit 1
    fi
  else
    BASE_IMAGE="leo-traffic-source:isis-v6-20261218"
  fi
fi

DOCKERFILE="${REPO_ROOT}/deployment/traffic-source/Dockerfile"
if [[ "$MODE" == "incremental" ]]; then
  DOCKERFILE="${REPO_ROOT}/deployment/traffic-source/Dockerfile.incremental"
fi

echo "[preflight] repo root: ${REPO_ROOT}"
echo "[preflight] mode: ${MODE}"
echo "[preflight] dockerfile: ${DOCKERFILE}"
echo "[preflight] target tag: ${TAG}"
echo "[preflight] base image: ${BASE_IMAGE}"
if [[ "$MODE" == "clean" ]]; then
  echo "[preflight] pydeps image: ${PYDEPS_IMAGE}"
fi

required_files=(
  "run_integrate.sh"
  "deployment/traffic-source/Dockerfile"
  "deployment/traffic-source/Dockerfile.incremental"
  "deployment/traffic-source/traffic_source_init.py"
  "deployment/traffic-source/start-traffic-source.sh"
  "deployment/node-ops/clear_srv6.sh"
  "deployment/node-ops/monitor_6504.sh"
  "integration/node_ops_integrate.py"
  "throughput/bin/leo_throughput_agent.py"
  "throughput/bin/iperf3_wrap.py"
  "throughput/lib/leo_throughput/redis_client.py"
  "throughput/lib/leo_throughput/redis_source.py"
  "udp_flow_probe.py"
  "tests/fixtures/traffic_source_v3/demands_ext12_v3_tcp.json"
)
for rel in "${required_files[@]}"; do
  if [[ ! -f "${REPO_ROOT}/${rel}" ]]; then
    echo "ERROR: required file missing: ${REPO_ROOT}/${rel}" >&2
    exit 1
  fi
done

echo "[preflight] checking shell & Python syntax..."
bash -n "${REPO_ROOT}/deployment/traffic-source/start-traffic-source.sh"
bash -n "${REPO_ROOT}/deployment/node-ops/clear_srv6.sh"
bash -n "${REPO_ROOT}/deployment/node-ops/monitor_6504.sh"
PYTHONDONTWRITEBYTECODE=1 python3 -B -m py_compile \
  "${REPO_ROOT}/deployment/traffic-source/traffic_source_init.py" \
  "${REPO_ROOT}/integration/node_ops_integrate.py" \
  "${REPO_ROOT}/throughput/bin/leo_throughput_agent.py" \
  "${REPO_ROOT}/throughput/bin/iperf3_wrap.py" \
  "${REPO_ROOT}/throughput/lib/leo_throughput/redis_client.py" \
  "${REPO_ROOT}/throughput/lib/leo_throughput/redis_source.py"

if ! docker image inspect "${BASE_IMAGE}" >/dev/null 2>&1; then
  echo "ERROR: base image '${BASE_IMAGE}' not found locally." >&2
  exit 1
fi
if [[ "$MODE" == "clean" ]] && ! docker image inspect "${PYDEPS_IMAGE}" >/dev/null 2>&1; then
  echo "ERROR: pydeps image '${PYDEPS_IMAGE}' not found locally." >&2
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
  -f "${DOCKERFILE}"
  -t "${TAG}"
  --build-arg "BASE_IMAGE=${BASE_IMAGE}"
  --build-arg "GIT_COMMIT=${GIT_COMMIT}"
  --build-arg "BUILD_DATE=${BUILD_DATE}"
)
if [[ "$MODE" == "clean" ]]; then
  build_cmd+=(--build-arg "PYDEPS_IMAGE=${PYDEPS_IMAGE}")
fi
if [[ "$NO_CACHE" -eq 1 ]]; then
  build_cmd+=(--no-cache)
fi
build_cmd+=("${REPO_ROOT}")

echo "[build] running: ${build_cmd[*]}"
"${build_cmd[@]}"

IMG_ID="$(docker image inspect --format '{{.Id}}' "${TAG}")"
IMG_SIZE="$(docker image inspect --format '{{.Size}}' "${TAG}")"
echo "[done] mode=${MODE} image=${TAG} id=${IMG_ID} size=${IMG_SIZE} bytes"
