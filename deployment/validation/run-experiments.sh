#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

if [[ -n "${PYTHON_BIN:-}" ]]; then
  PY="${PYTHON_BIN}"
elif [[ -x "${REPO_ROOT}/../.venv/bin/python" ]]; then
  PY="${REPO_ROOT}/../.venv/bin/python"
else
  PY="$(command -v python3)"
fi

PLAN="${1:-both}"
OUT_DIR="${2:-${REPO_ROOT}/results/validation-git-$(date +%Y%m%d-%H%M%S)}"
INTEGRATION_IMAGE="${GROUND_EXT_INTEGRATION_IMAGE:-integration:ground-ext-v3-git-20261226}"
TRAFFIC_IMAGE="${GROUND_EXT_TRAFFIC_IMAGE:-leo-traffic-source:isis-v6-v3-git-20261226}"
DEMANDS_FILE="${DEMANDS_FILE:-${REPO_ROOT}/tests/fixtures/traffic_source_v3/demands_ext12_v3_tcp.json}"

mkdir -p "${OUT_DIR}"
export GROUND_EXT_INTEGRATION_IMAGE="${INTEGRATION_IMAGE}"
export GROUND_EXT_TRAFFIC_IMAGE="${TRAFFIC_IMAGE}"
export GROUND_EXT_HOST_PYTHON="${PY}"
export LEO_TE_CONTROLLER_ROOT="${REPO_ROOT}"

run_plan1() {
  echo "=== Running Plan 1 (150s online switch, --fq-rate, eth0=feeder, eth5=traffic-source) ==="
  "${PY}" "${SCRIPT_DIR}/lab66_ext_v3_git.py" all \
    --token gitp1 \
    --demands-file "${DEMANDS_FILE}" \
    --evidence-dir "${OUT_DIR}/validation-plan1-fqrate" \
    --workdir "${OUT_DIR}/work-plan1" \
    --cleanup-after 2>&1 | tee "${OUT_DIR}/plan1-console.log"

  "${PY}" "${SCRIPT_DIR}/analyze_mixed_results.py" \
    --evidence-dir "${OUT_DIR}/validation-plan1-fqrate"
  rm -rf "${OUT_DIR}/work-plan1"
}

run_plan2() {
  echo "=== Running Plan 2 (Two-phase split Baseline & TE, eth0=feeder, eth5=traffic-source) ==="
  "${PY}" "${SCRIPT_DIR}/lab66_ext_v3_git.py" split \
    --token gitp2 \
    --demands-file "${DEMANDS_FILE}" \
    --evidence-dir "${OUT_DIR}/validation-plan2-split" \
    --workdir "${OUT_DIR}/work-plan2" \
    --cleanup-after 2>&1 | tee "${OUT_DIR}/plan2-console.log"

  "${PY}" "${SCRIPT_DIR}/analyze_mixed_results.py" \
    --evidence-dir "${OUT_DIR}/validation-plan2-split" \
    --split-mode

  "${PY}" "${SCRIPT_DIR}/validate_plan2_split.py" \
    --evidence-dir "${OUT_DIR}/validation-plan2-split" \
    --output-json "${OUT_DIR}/validation-plan2-split/acceptance-checks.json"
  rm -rf "${OUT_DIR}/work-plan2"
}

case "${PLAN}" in
  plan1) run_plan1 ;;
  plan2) run_plan2 ;;
  both)  run_plan1; run_plan2 ;;
  *) echo "Usage: $0 [plan1|plan2|both] [output_dir]" >&2; exit 2 ;;
esac
