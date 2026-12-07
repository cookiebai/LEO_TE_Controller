#!/bin/sh
set -eu
home=$(dirname "$(dirname "$(readlink -f "$0")")")
tool=$(basename "$0")
export LD_LIBRARY_PATH="$home/vendor/redis/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
exec "$home/vendor/redis/bin/$tool" "$@"
