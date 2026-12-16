#!/usr/bin/env python3
"""Check whether pre-flow routes hit (or avoid) SRv6 encap seg6 policies."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from leo_throughput.common import atomic_json, infer_address_family, load_json, normalize_family  # noqa: E402
from leo_throughput.endpoints import load_node_map, lookup_node_address  # noqa: E402


class RouteCheckError(RuntimeError):
    pass


def ip_route_get(destination, family="auto", source=None, timeout=5):
    family = normalize_family(family)
    if family == "auto":
        family = infer_address_family(destination)
    flag = "-6" if family == "ipv6" else "-4"
    cmd = ["ip", flag, "route", "get", str(destination)]
    if source:
        cmd += ["from", str(source)]
    completed = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    output = completed.stdout.strip()
    if completed.stderr.strip():
        output += ("\n" if output else "") + completed.stderr.strip()
    return {
        "command": cmd,
        "returncode": completed.returncode,
        "output": output,
        "family": family,
        "seg6_hit": "encap seg6" in output,
    }


def evaluate(destination, family="auto", source=None, expect="seg6", timeout=5):
    result = ip_route_get(destination, family, source, timeout)
    if expect == "seg6":
        passed = result["returncode"] == 0 and result["seg6_hit"]
    elif expect in ("baseline", "no-seg6"):
        passed = result["returncode"] == 0 and not result["seg6_hit"]
    else:
        passed = result["returncode"] == 0
    result.update({"destination": str(destination), "source": source, "expect": expect, "pass": passed})
    return result


def extract_demands(path):
    raw = load_json(path)
    if isinstance(raw, dict) and isinstance(raw.get("demands"), list):
        raw = raw["demands"]
    if not isinstance(raw, list):
        raise RouteCheckError("demands file must contain a JSON list")
    return [dict(item) for item in raw if isinstance(item, dict)]


def demand_destination(demand, node_map, family, address_type):
    rx_node = demand.get("rx_node") or demand.get("dst")
    destination = demand.get("rx_ip")
    if not destination and rx_node:
        destination = lookup_node_address(node_map, rx_node, family=family, address_type=address_type)
    if not destination:
        destination = rx_node
    if not destination:
        raise RouteCheckError(f"demand {demand.get('id', '<unknown>')} has no resolvable destination")
    return destination


def run_batch(args):
    demands = extract_demands(args.demands)
    node_map = load_node_map(args.node_map)
    checks = []
    for demand in demands:
        flow = str(demand.get("id", "<unnamed>"))
        policy_node = demand.get("src")
        if args.node and policy_node != args.node:
            continue
        try:
            destination = demand_destination(demand, node_map, args.family, args.destination_address_type)
            source = demand.get("tx_ip") if args.include_source else None
            result = evaluate(destination, args.family, source, args.expect, args.timeout)
            result.update({"flow_id": flow, "policy_node": policy_node})
            checks.append(result)
        except (OSError, ValueError, subprocess.TimeoutExpired, RouteCheckError) as exc:
            checks.append({"flow_id": flow, "policy_node": policy_node, "pass": False, "error": str(exc)})
    status = "not_involved" if not checks else ("pass" if all(item.get("pass") for item in checks) else "fail")
    return {"status": status, "node": args.node, "expect": args.expect, "checks": checks}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", help="single destination address to test")
    parser.add_argument("--source", help="single optional source address for ip route get ... from")
    parser.add_argument("--family", default="auto", choices=("auto", "ipv4", "ipv6"), help="auto uses ipv6 for IPv6 literals/AAAA and ipv4 for IPv4")
    parser.add_argument("--expect", choices=("seg6", "baseline", "no-seg6", "any"), default="seg6")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--demands", help="demand JSON; checks are executed for flows whose control-plane src is --node")
    parser.add_argument("--node", help="local policy/ingress satellite node name used with --demands")
    parser.add_argument("--node-map", help="JSON mapping node names to loopback/ipv6/ipv4/end_sid addresses")
    parser.add_argument("--destination-address-type", choices=("loopback", "end_sid", "ipv4", "ipv6"), default="loopback")
    parser.add_argument("--include-source", action="store_true", help="include demand tx_ip in route lookup when present")
    parser.add_argument("--output", help="write full JSON result")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.demands:
            result = run_batch(args)
        elif args.destination:
            result = evaluate(args.destination, args.family, args.source, args.expect, args.timeout)
            result = {"status": "pass" if result["pass"] else "fail", "checks": [result]}
        else:
            raise RouteCheckError("either --destination or --demands is required")
        if args.output:
            atomic_json(args.output, result)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        if result["status"] == "fail":
            return 1
    except (RouteCheckError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"route_check: error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
