#!/usr/bin/env python3
"""Synchronized IPv4/IPv6 UDP one-second offered-load and receive probe.

The sender pace is anchored to a shared wall-clock epoch.  The receiver counts
UDP payload bytes in exactly consecutive one-second windows and writes a small
JSON evidence file.  Only the Python standard library is used.
"""

import argparse
import json
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from leo_throughput.common import (  # noqa: E402
    add_redis_arguments,
    infer_address_family,
    make_window,
    metadata,
    normalize_family,
    positive_float,
    release_start_file,
    result_envelope,
    wait_for_start,
    wait_until,
    write_final_result,
)

MAX_UDP_PAYLOAD = 65507


def validate_common(args):
    if not 1 <= args.duration <= 86400:
        raise ValueError("duration must be in 1..86400 seconds")
    if not 1 <= args.port <= 65535:
        raise ValueError("port must be in 1..65535")


def server_socket(family, port, bind_address):
    family = normalize_family(family)
    if family == 'auto' and bind_address and ':' not in bind_address:
        family = 'ipv4'
    if family == "ipv4":
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        address = bind_address or "0.0.0.0"
    else:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        if family == "auto":
            # Linux accepts IPv4-mapped packets on a dual-stack IPv6 UDP socket
            # when v6only is false.  Explicit ipv6 remains IPv6-only.
            try:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except OSError:
                pass
        else:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        address = bind_address or "::"
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    sock.bind((address, port))
    return sock


def run_server(args):
    validate_common(args)
    if args.transport == 'tcp':
        from native_tcp import run_server as tcp_server
        return tcp_server(args)
    # Bind before waiting for a release file so a late release close to the
    # epoch cannot make the receiver miss the first packets.
    sock = server_socket(args.family, args.port, args.bind)
    start_at = wait_for_start(args.start_at, args.start_file)
    samples = [0] * args.duration
    packets = [0] * args.duration
    end_at = start_at + args.duration
    try:
        wait_until(start_at)
        while True:
            now = time.time()
            remaining = end_at - now
            if remaining <= 0:
                break
            sock.settimeout(min(0.2, remaining))
            try:
                payload, peer = sock.recvfrom(MAX_UDP_PAYLOAD)
            except socket.timeout:
                continue
            now = time.time()
            index = int(now - start_at)
            if 0 <= index < args.duration:
                samples[index] += len(payload)
                packets[index] += 1
    finally:
        sock.close()

    windows = [
        make_window(i, start_at + i, start_at + i + 1, samples[i], packets=packets[i])
        for i in range(args.duration)
    ]
    result = result_envelope(
        measurement_role="rx",
        measurement_type="udp-probe-payload",
        start_at=start_at,
        duration=args.duration,
        windows=windows,
        flow_id=args.flow_id,
        node_name=args.node_name,
        run_id=args.run_id,
        extra={
            "port": args.port,
            "transport": "udp",
            "family": normalize_family(args.family),
            "bind": args.bind,
            "payload_bytes_received": sum(samples),
            "packets_received": sum(packets),
        },
    )
    write_final_result(result, args.output, args, run_id=args.run_id)
    print(json.dumps({"status": "ok", "output": args.output, "total_bytes": result["total_bytes"]}, separators=(",", ":")))


def resolve_destination(destination, port, family):
    family = normalize_family(family)
    wanted = socket.AF_UNSPEC if family == "auto" else (socket.AF_INET if family == "ipv4" else socket.AF_INET6)
    infos = socket.getaddrinfo(destination, port, wanted, socket.SOCK_DGRAM)
    if not infos:
        raise ValueError(f"cannot resolve UDP destination {destination!r}")
    # Prefer IPv6 in auto mode when both families are available because SRv6
    # field tests normally intend IPv6 when a dual-address name is supplied.
    infos = sorted(infos, key=lambda item: 0 if item[0] == socket.AF_INET6 else 1)
    family0, socktype, proto, _canon, sockaddr = infos[0]
    return family0, sockaddr


def run_client(args):
    validate_common(args)
    rate_kbps = args.rate_mbps * 1000.0 if args.rate_mbps is not None else args.rate_kbps
    rate_kbps = positive_float(rate_kbps, "rate")
    if not 1 <= args.payload_bytes <= MAX_UDP_PAYLOAD:
        raise ValueError(f"payload-bytes must be in 1..{MAX_UDP_PAYLOAD}")
    if not 0 <= args.source_port <= 65535:
        raise ValueError("source-port must be in 0..65535")
    if args.transport == 'tcp':
        from native_tcp import run_client as tcp_client
        return tcp_client(args)

    family0, sockaddr = resolve_destination(args.destination, args.port, args.family)
    sock = socket.socket(family0, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2 * 1024 * 1024)
    if family0 == socket.AF_INET6:
        bind_ip = args.source_ip or "::"
    else:
        bind_ip = args.source_ip or "0.0.0.0"
    sock.bind((bind_ip, args.source_port))

    start_at = wait_for_start(args.start_at, args.start_file)
    payload = bytes(args.payload_bytes)
    packets_per_second = rate_kbps * 1000.0 / (8.0 * len(payload))
    total_packets = int(round(packets_per_second * args.duration))
    # Aim for ten-millisecond bursts.  This keeps scheduler overhead low while
    # preserving the original pacing epoch if a container is briefly descheduled.
    batch = max(1, min(128, int(round(packets_per_second * 0.01))))
    spacing = batch / packets_per_second

    samples = [0] * args.duration
    packets = [0] * args.duration
    send_errors = 0
    sent = 0
    end_at = start_at + args.duration
    next_send = start_at
    try:
        wait_until(start_at)
        while sent < total_packets:
            wait_until(next_send)
            if time.time() >= end_at:
                break
            current_batch = min(batch, total_packets - sent)
            for _ in range(current_batch):
                now = time.time()
                if now >= end_at:
                    break
                try:
                    sock.sendto(payload, sockaddr)
                    sent += 1
                    index = int(now - start_at)
                    if 0 <= index < args.duration:
                        samples[index] += len(payload)
                        packets[index] += 1
                except OSError:
                    send_errors += 1
            next_send += spacing
    finally:
        sock.close()

    windows = [
        make_window(i, start_at + i, start_at + i + 1, samples[i], packets=packets[i])
        for i in range(args.duration)
    ]
    family_name = "ipv6" if family0 == socket.AF_INET6 else "ipv4"
    result = result_envelope(
        measurement_role="tx",
        measurement_type="udp-probe-payload",
        start_at=start_at,
        duration=args.duration,
        windows=windows,
        flow_id=args.flow_id,
        node_name=args.node_name,
        run_id=args.run_id,
        extra={
            "destination": args.destination,
            "transport": "udp",
            "resolved_destination": sockaddr[0],
            "port": args.port,
            "source_ip": args.source_ip,
            "source_port": args.source_port,
            "family": family_name,
            "rate_kbps": rate_kbps,
            "payload_bytes": len(payload),
            "sent_packets": sent,
            "target_packets": total_packets,
            "sent_ratio": sent / total_packets if total_packets else 1.0,
            "send_errors": send_errors,
        },
    )
    if args.output:
        write_final_result(result, args.output, args, run_id=args.run_id)
        print(json.dumps({"status": "ok", "output": args.output, "sent_packets": sent, "send_errors": send_errors}, separators=(",", ":")))
    else:
        print(json.dumps(result, separators=(",", ":")))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="role", required=True)

    def shared_start(p):
        p.add_argument("--start-at", type=float, help="shared Unix epoch start time")
        p.add_argument("--start-file", help="file containing the shared Unix epoch start time")

    def shared_meta(p):
        p.add_argument("--flow-id")
        p.add_argument("--node-name")
        p.add_argument("--run-id")
        add_redis_arguments(p)

    server = subparsers.add_parser("server", help="count received UDP payload bytes per second")
    server.add_argument("--port", type=int, required=True)
    server.add_argument('--transport', choices=('udp','tcp'), default='udp')
    server.add_argument("--bind", help="optional local bind address; default wildcard")
    server.add_argument("--family", default="auto", choices=("auto", "ipv4", "ipv6"))
    server.add_argument("--duration", type=int, required=True)
    server.add_argument("--output", required=True)
    shared_start(server)
    shared_meta(server)

    client = subparsers.add_parser("client", help="send paced UDP payload bytes")
    client.add_argument("--destination", required=True)
    client.add_argument('--transport', choices=('udp','tcp'), default='udp')
    client.add_argument("--port", type=int, required=True)
    client.add_argument("--source-port", type=int, default=0)
    client.add_argument("--source-ip", help="bind this exact local source address before sending")
    client.add_argument("--family", default="auto", choices=("auto", "ipv4", "ipv6"))
    rates = client.add_mutually_exclusive_group(required=True)
    rates.add_argument("--rate-kbps", type=float)
    rates.add_argument("--rate-mbps", type=float)
    client.add_argument("--payload-bytes", type=int, default=1000)
    client.add_argument("--duration", type=int, required=True)
    client.add_argument("--output")
    shared_start(client)
    shared_meta(client)

    release = subparsers.add_parser("release", help="atomically write a shared start epoch file")
    release.add_argument("--start-file", required=True)
    release.add_argument("--start-at", type=float, required=True)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.role == "release":
            release_start_file(args.start_file, args.start_at)
        elif args.role == "server":
            run_server(args)
        else:
            run_client(args)
    except (OSError, ValueError) as exc:
        print(f"udp_probe_dualstack: error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
