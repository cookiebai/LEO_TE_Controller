#!/bin/sh
# Run one integration module relative to this launcher's actual location.
set -eu
ROOT=$(dirname "$(readlink -f "$0")")

nodeop=
case "${1:-help}" in
    root) printf '%s\n' "$ROOT"; exit 0 ;;
    clear-srv6) module=node_ops_integrate; nodeop=clear-srv6 ;;
    monitor) module=node_ops_integrate; nodeop=monitor ;;
    lsdb) module=lsdb_integrate ;;
    feeder-lsdb) module=feeder_lsdb_integrate ;;
    network) module=network_fallback_integrate ;;
    queue) module=queue_agent_integrate ;;
    db) module=queue_db_integrate ;;
    throughput) module=throughput_store_integrate ;;
    traffic) shift; exec python3 "$ROOT/throughput/bin/leo_throughput_agent.py" "$@" ;;
    solve) module=lyapunov_solver_integrate ;;
    publish) module=sr_policy_sender_integrate ;;
    workflow) module=workflow_integrate ;;
    benchmark) module=benchmark_workflow_integrate ;;
    benchmark-prepare) module=benchmark_prepare_integrate ;;
    manual) module=manual_integrate ;;
    help|-h|--help)
        printf '%s\n' 'Usage: run_integrate.sh {root|clear-srv6|monitor|lsdb|feeder-lsdb|network|queue|db|throughput|traffic|solve|publish|workflow|benchmark|benchmark-prepare|manual} [arguments...]'
        exit 0 ;;
    *) printf 'Unknown command: %s\n' "$1" >&2; exit 2 ;;
esac
shift
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
if [ -n "$nodeop" ]; then
    exec python3 "$ROOT/integration/$module.py" "$nodeop" "$@"
fi
exec python3 "$ROOT/integration/$module.py" "$@"
