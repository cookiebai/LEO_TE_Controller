#!/usr/bin/env python3
"""One-second Linux interface byte-counter sampler.

This is the fallback for an independently attached receiver that cannot export
per-flow evidence.  The usual field usage is to sample the egress satellite's
downlink interface connected to that receiver and use tx_bytes deltas.
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from leo_throughput.common import (  # noqa: E402
    add_redis_arguments,
    make_window,
    result_envelope,
    wait_for_start,
    wait_until,
    write_final_result,
)


def read_counter(interface, counter):
    path = Path("/sys/class/net") / interface / "statistics" / f"{counter}_bytes"
    try:
        return int(path.read_text(encoding="ascii").strip())
    except FileNotFoundError as exc:
        raise ValueError(f"interface counter does not exist: {path}") from exc
    except ValueError as exc:
        raise ValueError(f"interface counter is not numeric: {path}") from exc


def run(args):
    if not 1 <= args.duration <= 86400:
        raise ValueError("duration must be in 1..86400 seconds")
    if args.counter not in ("tx", "rx"):
        raise ValueError("counter must be tx or rx")
    start_at = wait_for_start(args.start_at, args.start_file)
    wait_until(start_at)
    previous_time = time.time()
    previous_value = read_counter(args.interface, args.counter)
    windows = []
    errors = []
    for index in range(args.duration):
        boundary = start_at + index + 1
        wait_until(boundary)
        now = time.time()
        value = read_counter(args.interface, args.counter)
        delta = value - previous_value
        if delta < 0:
            errors.append({"index": index, "error": "counter decreased", "previous": previous_value, "current": value})
            delta = 0
        elapsed = now - previous_time
        windows.append(make_window(index, previous_time, now, delta, seconds=elapsed))
        previous_time, previous_value = now, value

    result = result_envelope(
        measurement_role="rx",
        measurement_type=f"iface-{args.counter}-bytes",
        start_at=start_at,
        duration=args.duration,
        windows=windows,
        flow_id=args.flow_id,
        node_name=args.node_name,
        run_id=args.run_id,
        extra={
            "interface": args.interface,
            "counter": args.counter,
            "counter_errors": errors,
            "note": "interface counters include all traffic on this interface; use an otherwise quiet downlink or account for background traffic externally",
        },
    )
    write_final_result(result, args.output, args, run_id=args.run_id)
    print(json.dumps({"status": "ok", "output": args.output, "interface": args.interface, "total_bytes": result["total_bytes"]}, separators=(",", ":")))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", "-i", required=True)
    parser.add_argument("--counter", choices=("tx", "rx"), default="tx", help="tx is the egress satellite downlink direction toward an attached receiver")
    parser.add_argument("--duration", type=int, required=True)
    parser.add_argument("--start-at", type=float)
    parser.add_argument("--start-file")
    parser.add_argument("--output", required=True)
    parser.add_argument("--flow-id")
    parser.add_argument("--node-name")
    parser.add_argument("--run-id")
    add_redis_arguments(parser)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        run(args)
    except (OSError, ValueError) as exc:
        print(f"iface_sampler: error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
