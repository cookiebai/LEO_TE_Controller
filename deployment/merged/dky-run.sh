#!/bin/sh
# Keep task-3's original programs unchanged; load its private dependencies.
set -eu
home=$(dirname "$(readlink -f "$0")")
export PATH="$home/bin:$PATH"
export PYTHONPATH="$home/vendor/python${PYTHONPATH:+:$PYTHONPATH}"
case "${1:-help}" in
    boot) shift; exec "$home/dky-cs-boot.sh" "$@" ;;
    status) shift; exec "$home/dky-cs-status.sh" "$@" ;;
    stop) shift; exec "$home/dky-cs-stop.sh" "$@" ;;
    mac) shift; exec "$home/dky-cs-mac.sh" "$@" ;;
    timeslice) shift; exec "$home/dky-timeslice.sh" "$@" ;;
    export) shift; exec python3 "$home/scripts/redis_export.py" "$@" ;;
    help|-h|--help)
        printf '%s\n' 'Usage: /dky-cs/run.sh {boot|status|stop|mac|timeslice|export} [arguments...]'
        exit 0 ;;
    *) printf 'Unknown command: %s\n' "$1" >&2; exit 2 ;;
esac
