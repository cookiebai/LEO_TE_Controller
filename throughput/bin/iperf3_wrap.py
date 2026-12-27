#!/usr/bin/env python3
"""Small iperf3 UDP wrapper and JSON evidence normalizer.

iperf3's server-side JSON contains receive-side one-second intervals
(streams[].sender == false), while client-side JSON contains offered-load
intervals.  This wrapper preserves the raw JSON and converts either side into
this toolkit's common evidence envelope.
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from leo_throughput.common import (  # noqa: E402
    add_redis_arguments,
    atomic_json,
    load_json,
    make_window,
    normalize_family,
    positive_float,
    result_envelope,
    wait_for_start,
    wait_until,
    write_final_result,
)

DEFAULT_TCP_MSS_BYTES = 1200
DEFAULT_TCP_RATE_MODE = "fq-rate"


def family_flag(family):
    family = normalize_family(family)
    if family == "ipv4":
        return ["-4"]
    if family == "ipv6":
        return ["-6"]
    return []


def infer_role(raw):
    sender_values = []
    for interval in raw.get("intervals", []):
        for stream in interval.get("streams", []):
            if "sender" in stream:
                sender_values.append(bool(stream["sender"]))
    if sender_values and not any(sender_values):
        return "rx"
    return "tx"


def normalize_iperf(raw, *, flow_id=None, node_name=None, run_id=None, role=None, source_path=None, epoch=None, transport=None):
    try:
        iperf_epoch = float(raw["start"]["timestamp"]["timesecs"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("iperf3 JSON does not contain start.timestamp.timesecs") from exc
    # iperf3 3.x emits only whole-second Unix timestamps.  Wrapper-driven
    # measurements therefore carry the intended epoch explicitly; without it,
    # fractional start time is irretrievably truncated and mixed evidence can
    # be shifted by a bogus whole second.
    timestamp_source = "iperf-whole-second" if epoch is None else "scheduled-start-epoch"
    epoch = iperf_epoch if epoch is None else float(epoch)
    inferred = infer_role(raw)
    role = role or inferred
    if role not in ("tx", "rx"):
        raise ValueError("role must be tx or rx")
    windows = []
    for index, interval in enumerate(raw.get("intervals", [])):
        summary = interval.get("sum")
        if not isinstance(summary, dict):
            continue
        start = epoch + float(summary.get("start", index))
        end = epoch + float(summary.get("end", index + 1))
        seconds = float(summary.get("seconds") or max(end - start, 1e-9))
        if seconds < 0.5:
            # iperf3 appends a short trailing interval after the nominal test
            # duration on the receiver side.  It is not a one-second sample and
            # would corrupt the canonical window series.
            continue
        byte_count = int(round(float(summary.get("bytes", 0))))
        if summary.get("bits_per_second") is not None:
            mbps = float(summary["bits_per_second"]) / 1_000_000.0
        else:
            mbps = byte_count * 8.0 / seconds / 1_000_000.0
        packets = 0
        have_packets = False
        omitted = False
        for stream in interval.get("streams", []):
            if stream.get("packets") is not None:
                packets += int(stream.get("packets") or 0)
                have_packets = True
            omitted = omitted or bool(stream.get("omitted"))
        window = make_window(index, start, end, byte_count, packets=packets if have_packets else None, mbps=mbps, seconds=seconds)
        if omitted:
            window["omitted"] = True
        windows.append(window)
    if not windows:
        raise ValueError("iperf3 JSON contains no intervals")
    test = raw.get("start", {}).get("test_start", {})
    if transport and str(test.get('protocol', '')).lower() != transport:
        raise ValueError('iperf3 reported a different transport than requested')
    connected = raw.get("start", {}).get("connected") or []
    endpoint_text = ""
    if connected and isinstance(connected[0], dict):
        endpoint_text = str(connected[0].get("remote_host") or connected[0].get("local_host") or "")
    family = "ipv6" if ":" in endpoint_text else ("ipv4" if endpoint_text else None)
    result = result_envelope(
        measurement_role=role,
        measurement_type="iperf3",
        start_at=windows[0]["start"],
        duration=len(windows),
        windows=windows,
        flow_id=flow_id,
        node_name=node_name,
        run_id=run_id,
        extra={
            "protocol": test.get("protocol"),
            "transport": str(test.get('protocol', '')).lower(),
            "family": family,
            "target_bitrate": raw.get("start", {}).get("target_bitrate"),
            "inferred_iperf_role": inferred,
            "source_iperf_json": str(source_path) if source_path else None,
            "timestamp_source": timestamp_source,
            "iperf_whole_second_epoch": iperf_epoch,
            "iperf_epoch_difference_seconds": iperf_epoch-epoch,
            "iperf_timestamp_resolution_seconds": 1.0,
            "iperf_end": raw.get("end", {}),
        },
    )
    return result


def write_normalized(result, output, args):
    write_final_result(result, output, args, run_id=args.run_id)
    print(json.dumps({"status": "ok", "output": output, "role": result["measurement_role"], "windows": len(result["windows"])}, separators=(",", ":")))


def run_server(args):
    if not 1 <= args.port <= 65535:
        raise ValueError("port must be in 1..65535")
    raw_path = Path(args.raw_output)
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["iperf3", "-s", "-1", "-J", "-i", "1", "-p", str(args.port), "--logfile", str(raw_path)]
    cmd += family_flag(args.family)
    if args.bind:
        cmd += ["-B", args.bind]
    completed = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=args.timeout)
    if completed.stdout:
        Path(str(args.raw_output) + ".stdout").write_text(completed.stdout, encoding="utf-8")
    if completed.stderr:
        Path(str(args.raw_output) + ".stderr").write_text(completed.stderr, encoding="utf-8")
    if completed.returncode != 0:
        raise ValueError(f"iperf3 server exited with {completed.returncode}: {completed.stderr.strip()}")
    raw = load_json(raw_path)
    result = normalize_iperf(raw, flow_id=args.flow_id, node_name=args.node_name, run_id=args.run_id, role="rx", source_path=raw_path, epoch=args.epoch, transport=args.transport)
    write_normalized(result, args.output, args)


def run_client(args):
    rate_kbps = args.rate_mbps * 1000.0 if args.rate_mbps is not None else args.rate_kbps
    rate_kbps = positive_float(rate_kbps, "rate")
    if not 1 <= args.duration <= 86400:
        raise ValueError("duration must be in 1..86400 seconds")
    start_at = wait_for_start(args.start_at, args.start_file) if (args.start_at is not None or args.start_file) else time.time()
    wait_until(start_at)
    bitrate = str(int(round(rate_kbps * 1000.0)))
    tcp_rate_mode = getattr(args, 'tcp_rate_mode', DEFAULT_TCP_RATE_MODE)
    if tcp_rate_mode not in ("fq-rate", "bitrate"):
        raise ValueError("tcp-rate-mode must be fq-rate or bitrate")
    rate_args = ["-b", bitrate] if args.transport == 'udp' or tcp_rate_mode == 'bitrate' else ["--fq-rate", bitrate]
    cmd = [
        "iperf3", "-c", args.destination, *rate_args, "-t", str(args.duration),
        "-i", "1", "-J", "-p", str(args.port), "-l", str(args.payload_bytes),
    ]
    if args.transport == 'udp':
        cmd.append('-u')
    else:
        tcp_mss = int(getattr(args, 'tcp_mss_bytes', DEFAULT_TCP_MSS_BYTES))
        if not 1 <= tcp_mss <= 65535:
            raise ValueError("tcp-mss-bytes must be in 1..65535")
        cmd += ["-M", str(tcp_mss)]
    cmd += family_flag(args.family)
    if args.source_ip:
        cmd += ["-B", args.source_ip]
    if args.source_port:
        cmd += ["--cport", str(args.source_port)]
    completed = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=args.duration + args.timeout_margin)
    if completed.returncode != 0:
        raise ValueError(f"iperf3 client exited with {completed.returncode}: {completed.stderr.strip() or completed.stdout.strip()[:400]}")
    raw_path = Path(args.raw_output) if args.raw_output else None
    if raw_path:
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(completed.stdout, encoding="utf-8")
    try:
        raw = json.loads(completed.stdout)
    except ValueError as exc:
        raise ValueError("iperf3 client did not produce JSON") from exc
    result = normalize_iperf(raw, flow_id=args.flow_id, node_name=args.node_name, run_id=args.run_id, role="tx", source_path=raw_path, epoch=(args.epoch if args.epoch is not None else start_at), transport=args.transport)
    write_normalized(result, args.output, args)


def run_normalize(args):
    raw_path = Path(args.input)
    raw = load_json(raw_path)
    result = normalize_iperf(raw, flow_id=args.flow_id, node_name=args.node_name, run_id=args.run_id, role=args.role, source_path=raw_path, epoch=args.epoch)
    write_normalized(result, args.output, args)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def meta(p):
        p.add_argument("--flow-id")
        p.add_argument("--node-name")
        p.add_argument("--run-id")
        p.add_argument("--epoch", type=float, help="authoritative shared measurement epoch; avoids iperf3 whole-second timestamp truncation")
        add_redis_arguments(p)

    server = sub.add_parser("server", help="run one-shot iperf3 UDP server and normalize receiver evidence")
    server.add_argument("--port", type=int, required=True)
    server.add_argument('--transport', choices=('udp','tcp'), default='udp')
    server.add_argument("--bind")
    server.add_argument("--family", default="auto", choices=("auto", "ipv4", "ipv6"))
    server.add_argument("--timeout", type=float, default=120.0)
    server.add_argument("--raw-output", required=True)
    server.add_argument("--output", required=True)
    meta(server)

    client = sub.add_parser("client", help="run iperf3 UDP client and normalize offered-load evidence")
    client.add_argument("--destination", required=True)
    client.add_argument('--transport', choices=('udp','tcp'), default='udp')
    client.add_argument("--port", type=int, required=True)
    client.add_argument("--source-ip")
    client.add_argument("--source-port", type=int)
    client.add_argument("--family", default="auto", choices=("auto", "ipv4", "ipv6"))
    rates = client.add_mutually_exclusive_group(required=True)
    rates.add_argument("--rate-kbps", type=float)
    rates.add_argument("--rate-mbps", type=float)
    client.add_argument("--payload-bytes", type=int, default=1000)
    client.add_argument("--tcp-mss-bytes", type=int, default=DEFAULT_TCP_MSS_BYTES,
                        help="TCP maximum segment size passed to iperf3 -M; keeps SRv6-encapsulated packets within the 1500-byte lab MTU")
    client.add_argument("--tcp-rate-mode", choices=("fq-rate", "bitrate"), default=DEFAULT_TCP_RATE_MODE,
                        help="TCP rate control: Linux SO_MAX_PACING_RATE via iperf3 --fq-rate by default; use bitrate for the legacy application-layer -b behavior")
    client.add_argument("--duration", type=int, required=True)
    client.add_argument("--start-at", type=float)
    client.add_argument("--start-file")
    client.add_argument("--timeout-margin", type=float, default=20.0)
    client.add_argument("--raw-output")
    client.add_argument("--output", required=True)
    meta(client)

    normalize = sub.add_parser("normalize", help="normalize an existing iperf3 -J client/server JSON file")
    normalize.add_argument("--input", required=True)
    normalize.add_argument("--role", choices=("tx", "rx"), help="override inference from streams[].sender")
    normalize.add_argument("--output", required=True)
    meta(normalize)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.command == "server":
            run_server(args)
        elif args.command == "client":
            run_client(args)
        else:
            run_normalize(args)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"iperf3_wrap: error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
