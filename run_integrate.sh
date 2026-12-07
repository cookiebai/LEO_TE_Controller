#!/bin/sh
# Run one integration module relative to this launcher's actual location.
set -eu
ROOT=$(dirname "$(readlink -f "$0")")

case "${1:-help}" in
    root) printf '%s\n' "$ROOT"; exit 0 ;;
    lsdb) module=lsdb_integrate ;;
    queue) module=queue_agent_integrate ;;
    db) module=queue_db_integrate ;;
    solve) module=lyapunov_solver_integrate ;;
    publish) module=sr_policy_sender_integrate ;;
    workflow) module=workflow_integrate ;;
    help|-h|--help)
        printf '%s\n' 'Usage: run_integrate.sh {root|lsdb|queue|db|solve|publish|workflow} [arguments...]'
        exit 0 ;;
    *) printf 'Unknown command: %s\n' "$1" >&2; exit 2 ;;
esac
shift
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
exec python3 "$ROOT/integration/$module.py" "$@"
