#!/usr/bin/env python3
"""Node-local demand-driven throughput agent.

The same agent runs unchanged on every participating satellite or controllable
independent endpoint.  It inspects demands.json, starts only the sender,
receiver or interface-sampler roles belonging to this node, and leaves all
control-plane files untouched.
"""

import argparse
import ipaddress
import json
import os
import re
import socket
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from leo_throughput.common import atomic_json, infer_address_family, load_json, sanitize_run_id, wait_for_start  # noqa: E402
from leo_throughput.endpoints import demand_rate_kbps, load_node_map, lookup_node_address, measurement_mode  # noqa: E402
from leo_throughput.clock_sync import read_schedule
from leo_throughput.redis_client import RedisError

FLOW_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
SAT_NODE_RE = re.compile(r"L\d{4}")
BIN_DIR = Path(__file__).resolve().parent


class AgentError(RuntimeError):
    pass


def load_demands(path):
    raw = load_json(path)
    if isinstance(raw, dict) and isinstance(raw.get("demands"), list):
        raw = raw["demands"]
    if not isinstance(raw, list):
        raise AgentError("demands must be a JSON list or an object containing a demands list")
    demands = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise AgentError(f"demand {index} is not an object")
        demand = dict(item)
        demand["id"] = str(demand.get("id", ""))
        demands.append(demand)
    return demands


def validate_demands(demands, allow_duplicate_pairs=False):
    ids = set()
    pairs = set()
    for demand in demands:
        flow = demand.get("id")
        if not FLOW_ID_RE.fullmatch(flow or ""):
            raise AgentError(f"invalid or missing business id {flow!r}")
        if flow in ids:
            raise AgentError(f"duplicate business id {flow}")
        ids.add(flow)
        src, dst = demand.get("src"), demand.get("dst")
        if not SAT_NODE_RE.fullmatch(str(src or "")) or not SAT_NODE_RE.fullmatch(str(dst or "")) or src == dst:
            raise AgentError(f"{flow}: src/dst must be distinct satellite names L0101-style")
        pair = (src, dst)
        if pair in pairs and not allow_duplicate_pairs:
            raise AgentError(f"{flow}: duplicate control-plane source/destination pair {pair}; the path.cmd interface allows one route per pair")
        pairs.add(pair)
        try:
            rate = demand_rate_kbps(demand)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
        if rate <= 0:
            raise AgentError(f"{flow}: rate must be positive")
        if demand.get("port") is not None and not 1 <= int(demand["port"]) <= 65535:
            raise AgentError(f"{flow}: port must be in 1..65535")
        raw_proto = demand.get("protocol") if demand.get("protocol") is not None else demand.get("transport")
        if raw_proto is not None and str(raw_proto).strip().lower() not in ("udp", "tcp"):
            raise AgentError(f"{flow}: protocol must be 'udp' or 'tcp', got {raw_proto!r}")
        try:
            mode = measurement_mode(demand)
        except ValueError as exc:
            raise AgentError(f"{flow}: {exc}") from exc
        if mode == "iface" and not demand.get("rx_iface"):
            raise AgentError(f"{flow}: iface measurement requires rx_iface on the egress satellite")
    return demands



def is_ip_literal(value):
    try:
        ipaddress.ip_address(str(value).split("%", 1)[0])
        return True
    except ValueError:
        return False

def detect_loopback_address(family):
    """Best-effort local non-loopback address assigned to lo."""
    flag = "-6" if family == "ipv6" else "-4"
    try:
        completed = subprocess.run(["ip", "-o", flag, "addr", "show", "dev", "lo"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in completed.stdout.splitlines():
        parts = line.split()
        for index, token in enumerate(parts):
            if token in ("inet", "inet6") and index + 1 < len(parts):
                address = parts[index + 1].split("/", 1)[0]
                if address not in ("127.0.0.1", "::1"):
                    return address
    return None


def prepare_flows(demands, args, node_map):
    prepared = []
    # Stable assignment across nodes and phases, independent of input ordering.
    protocol_by_id = {flow_id: ('udp' if i % 2 == 0 else 'tcp')
                      for i, flow_id in enumerate(sorted(d['id'] for d in demands))}
    for index, demand in enumerate(demands):
        flow = dict(demand)
        flow_id = flow["id"]
        family = str(flow.get("family") or args.family).lower()
        if measurement_mode(flow) == 'iface':
            raise AgentError(f'{flow_id}: endpoint traffic modes require endpoint evidence; iface sampling is a separate tool')
        mode = 'probe' if args.native else 'iperf3'
        raw_proto = flow.get("protocol") if flow.get("protocol") is not None else flow.get("transport")
        flow_proto = str(raw_proto).strip().lower() if raw_proto is not None else ""
        if args.transport_mode == 'mixed':
            transport = flow_proto if flow_proto in ('udp', 'tcp') else protocol_by_id[flow_id]
        else:
            transport = args.transport_mode
        tx_node = str(flow.get("tx_node") or flow["src"])
        rx_node = str(flow.get("rx_node") or flow["dst"])
        sampler_node = str(flow.get("sampler_node") or flow["dst"])
        port = int(flow.get("port") or args.port_base + index)
        source_port = int(flow.get("source_port") or args.source_port_base + index)
        rx_ip = flow.get("rx_ip") or lookup_node_address(node_map, rx_node, family=family, address_type=args.destination_address_type) or rx_node
        tx_ip = flow.get("tx_ip")
        if not tx_ip and tx_node == flow["src"]:
            tx_ip = lookup_node_address(node_map, tx_node, family=family, address_type="loopback")
        if not tx_ip and tx_node == args.node and tx_node == flow["src"]:
            bind_family = family
            if bind_family == "auto":
                try:
                    bind_family = infer_address_family(rx_ip)
                except (OSError, ValueError):
                    bind_family = "ipv6"
            tx_ip = detect_loopback_address(bind_family)
        flow.update({
            "flow_id": flow_id,
            "family": family,
            "measurement_mode": mode,
            "transport": transport,
            "tx_node": tx_node,
            "rx_node": rx_node,
            "sampler_node": sampler_node,
            "port": port,
            "source_port": source_port,
            "rate_kbps": demand_rate_kbps(flow),
            "payload_bytes": int(flow.get("payload_bytes") or args.payload_bytes),
            "rx_ip": str(rx_ip),
            "tx_ip": tx_ip,
        })
        prepared.append(flow)
    return prepared


def meta_args(flow, args):
    return ["--flow-id", flow["flow_id"], "--node-name", args.node, "--run-id", args.run_id]


def redis_args(args):
    result = []
    if args.redis_key:
        result += ["--redis-key", args.redis_key]
    if args.redis_mode:
        result += ["--redis-mode", args.redis_mode]
    if args.redis_maxlen:
        result += ["--redis-maxlen", str(args.redis_maxlen)]
    return result


def build_jobs(prepared, args, total_duration, start_at):
    jobs = []
    root = Path(args.output_dir) / args.run_id / args.node
    for flow in prepared:
        mode = flow["measurement_mode"]
        common = meta_args(flow, args) + redis_args(args)
        common += ['--transport', flow['transport']]
        if mode in ("probe", "iperf3") and flow["rx_node"] == args.node:
            output = root / f"{flow['flow_id']}.rx.json"
            if mode == "probe":
                cmd = [
                    sys.executable, str(BIN_DIR / "udp_probe_dualstack.py"), "server",
                    "--port", str(flow["port"]), "--family", flow["family"],
                    "--duration", str(total_duration), "--start-at", str(start_at),
                    "--output", str(output),
                ] + common
                if is_ip_literal(flow["rx_ip"]):
                    cmd += ["--bind", flow["rx_ip"]]
                jobs.append({"role": "rx", "tool": "udp-probe", "flow_id": flow["flow_id"], "cmd": cmd, "output": output, "listen_port": flow["port"]})
            else:
                raw = root / f"{flow['flow_id']}.iperf3-rx.raw"
                lead = max(0.0, start_at - time.time())
                cmd = [
                    sys.executable, str(BIN_DIR / "iperf3_wrap.py"), "server",
                    "--port", str(flow["port"]), "--family", flow["family"],
                    "--timeout", str(lead + total_duration + args.finish_grace + 10),
                    "--raw-output", str(raw), "--output", str(output), "--epoch", str(start_at),
                ] + common
                if is_ip_literal(flow["rx_ip"]):
                    cmd += ["--bind", flow["rx_ip"]]
                jobs.append({"role": "rx", "tool": "iperf3", "flow_id": flow["flow_id"], "cmd": cmd, "output": output, "listen_port": flow["port"]})
        if flow["tx_node"] == args.node:
            output = root / f"{flow['flow_id']}.tx.json"
            if mode == "iperf3":
                raw = root / f"{flow['flow_id']}.iperf3-tx.raw"
                cmd = [
                    sys.executable, str(BIN_DIR / "iperf3_wrap.py"), "client",
                    "--destination", flow["rx_ip"], "--port", str(flow["port"]),
                    "--family", flow["family"], "--rate-kbps", str(flow["rate_kbps"]),
                    "--payload-bytes", str(flow["payload_bytes"]), "--duration", str(total_duration),
                    "--start-at", str(start_at), "--source-port", str(flow["source_port"]),
                    "--raw-output", str(raw), "--output", str(output), "--timeout-margin", str(args.finish_grace + 10),
                ] + common
            else:
                cmd = [
                    sys.executable, str(BIN_DIR / "udp_probe_dualstack.py"), "client",
                    "--destination", flow["rx_ip"], "--port", str(flow["port"]),
                    "--family", flow["family"], "--rate-kbps", str(flow["rate_kbps"]),
                    "--payload-bytes", str(flow["payload_bytes"]), "--duration", str(total_duration),
                    "--start-at", str(start_at), "--source-port", str(flow["source_port"]),
                    "--output", str(output),
                ] + common
            if flow.get("tx_ip"):
                cmd += ["--source-ip", str(flow["tx_ip"])]
            jobs.append({"role": "tx", "tool": mode, "flow_id": flow["flow_id"], "cmd": cmd, "output": output, "source_port": flow["source_port"]})
        if mode == "iface" and flow["sampler_node"] == args.node:
            output = root / f"{flow['flow_id']}.rx.json"
            cmd = [
                sys.executable, str(BIN_DIR / "iface_sampler.py"),
                "--interface", str(flow["rx_iface"]), "--counter", str(flow.get("rx_counter") or "tx"),
                "--duration", str(total_duration), "--start-at", str(start_at),
                "--output", str(output),
            ] + common
            jobs.append({"role": "rx", "tool": "iface-sampler", "flow_id": flow["flow_id"], "cmd": cmd, "output": output, "interface": flow["rx_iface"]})

    local_bound = []
    for job in jobs:
        for key in ("listen_port", "source_port"):
            if key in job:
                local_bound.append((key, job[key], job["flow_id"]))
    seen = {}
    for kind, port, flow in local_bound:
        if port in seen:
            raise AgentError(f"local UDP port collision: {seen[port]} and {flow}/{kind} both use {port}; assign explicit ports")
        seen[port] = f"{flow}/{kind}"
    return jobs, root


def public_job(job):
    result = {key: (str(value) if isinstance(value, Path) else value) for key, value in job.items() if key not in ("cmd", "process", "log", "log_path")}
    result["cmd"] = [str(part) for part in job.get("cmd", [])]
    if job.get("log_path"):
        result["log"] = str(job["log_path"])
    return result


def resource_issue(args):
    try:
        available=next(int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:'))/1024
        if available<args.min_host_available_mib:
            return f'Host available memory below {args.min_host_available_mib} MiB'
    except (OSError,ValueError,StopIteration):
        pass
    try:
        limit=Path('/sys/fs/cgroup/memory.max').read_text().strip()
        if limit!='max' and int(limit)>0:
            current=int(Path('/sys/fs/cgroup/memory.current').read_text())
            if 100*current/int(limit)>=args.max_cgroup_memory_percent:
                return 'Container memory limit nearly reached'
    except (OSError,ValueError):
        pass
    return None


def stop_owned_jobs(processes):
    active=[p for p in processes if p.poll() is None]
    for process in active:
        try:os.killpg(process.pid,signal.SIGTERM)
        except ProcessLookupError:pass
    deadline=time.monotonic()+3
    for process in active:
        try:process.wait(timeout=max(0,deadline-time.monotonic()))
        except subprocess.TimeoutExpired:
            try:os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError:pass
    for process in active:process.wait()


def stop_owned_job(process):
    stop_owned_jobs([process])


def run_jobs(jobs, root, args, total_duration, start_at, prepared):
    root.mkdir(parents=True, exist_ok=True)
    child_env = os.environ.copy()
    child_env.pop('TE_THROUGHPUT_CLOCK_SYNC',None)
    if args.clock_sync:
        child_env['TE_THROUGHPUT_CLOCK_SYNC']=json.dumps(args.clock_sync)
    if args.redis_url:
        child_env["TE_THROUGHPUT_REDIS_URL"] = args.redis_url
    if args.redis_key:
        child_env["TE_THROUGHPUT_REDIS_KEY"] = args.redis_key
    failures = []
    running = []
    guard_error=None
    try:
        # Receivers and samplers are started before senders so sockets/counters
        # exist before the shared epoch.
        for job in sorted(jobs, key=lambda item: 0 if item["role"] == "rx" else 1):
            log_path = root / f"{job['flow_id']}.{job['role']}.{job['tool']}.log"
            log = log_path.open("w", encoding="utf-8")
            guard_error=resource_issue(args)
            if guard_error:
                log.close();break
            process = subprocess.Popen(job["cmd"], stdout=log, stderr=subprocess.STDOUT, env=child_env,start_new_session=True)
            job["process"] = process
            job["log"] = log
            job["log_path"] = log_path
            running.append(job)
        deadline = start_at + total_duration + args.finish_grace
        # Check resources while traffic is active; a fixed deadline also bounds
        # wrapper subprocesses. Stop only the groups started by this agent.
        while not guard_error and any(job['process'].poll() is None for job in running):
            if time.time()>=deadline:
                guard_error='Measurement deadline exceeded';break
            guard_error=resource_issue(args)
            if not guard_error:time.sleep(.2)
        if guard_error:
            failures.append({'error':guard_error})
            stop_owned_jobs([job['process'] for job in running])
        for job in running:
            process = job["process"]
            if process.returncode != 0:
                failures.append({"flow_id": job["flow_id"], "role": job["role"], "error": f"process exited with {process.returncode}", "log": str(job["log_path"])})
            elif not job["output"].is_file():
                failures.append({"flow_id": job["flow_id"], "role": job["role"], "error": "process did not write evidence", "log": str(job["log_path"])})
    finally:
        stop_owned_jobs([job["process"] for job in running])
        for job in running:
            if job.get("log"):
                job["log"].close()
    manifest = {
        "format": "leo-throughput-agent-manifest-v1",
        "status": "failed" if failures else "ok",
        "run_id": args.run_id,
        "node": args.node,
        "start_at": start_at,
        "clock_sync": args.clock_sync,
        "warmup_seconds": args.warmup,
        "measurement_seconds": args.duration,
        "total_probe_seconds": total_duration,
        "resource_guard":guard_error,
        "jobs": [public_job(job) for job in jobs],
        "failures": failures,
        "flows": [
            {key: flow.get(key) for key in ("flow_id", "src", "dst", "tx_node", "rx_node", "sampler_node", "tx_ip", "rx_ip", "port", "rx_iface", "measurement_mode", "transport", "rate_kbps")}
            for flow in prepared
        ],
    }
    atomic_json(root / "agent-manifest.json", manifest)
    print(json.dumps({"status": manifest["status"], "output_dir": str(root), "jobs": len(jobs), "failures": len(failures)}, separators=(",", ":")))
    return manifest


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default=os.environ.get("NODE_NAME") or socket.gethostname(), help="local node/container name; default NODE_NAME or hostname")
    parser.add_argument("--demands", required=True)
    parser.add_argument("--node-map", help="JSON node-to-loopback/ipv6/ipv4/end_sid map")
    parser.add_argument("--run-id", help="shared run identifier; default UTC timestamp")
    parser.add_argument("--output-dir", default="/run/leo-te/throughput")
    parser.add_argument("--start-at", type=float, help="shared Unix epoch; use the same value on every node")
    parser.add_argument("--start-file", help="shared file containing the Unix epoch")
    parser.add_argument('--shared-time',action='store_true',help='Read shared epoch and duration from controller Redis')
    parser.add_argument("--start-delay", type=float, default=5.0, help="used only when neither start-at nor start-file is supplied")
    parser.add_argument("--min-lead-time", type=float, default=1.0)
    parser.add_argument("--warmup", type=int, help="warmup seconds included in probe runtime but discarded by summary")
    parser.add_argument("--duration", type=int, help="K measurement seconds after warmup")
    parser.add_argument("--finish-grace", type=float, default=15.0)
    parser.add_argument('--min-host-available-mib',type=float,default=512)
    parser.add_argument('--max-cgroup-memory-percent',type=float,default=95)
    parser.add_argument("--family", default="auto", choices=("auto", "ipv4", "ipv6"))
    parser.add_argument("--destination-address-type", choices=("loopback", "end_sid", "ipv4", "ipv6"), default="loopback")
    parser.add_argument("--port-base", type=int, default=31000)
    parser.add_argument("--source-port-base", type=int, default=32000)
    parser.add_argument("--payload-bytes", type=int, default=1000)
    parser.add_argument('-native', '--native', action='store_true', help='Use Python sockets instead of iperf3')
    protocols = parser.add_mutually_exclusive_group()
    protocols.add_argument('-u', dest='transport_mode', action='store_const', const='udp', help='UDP only')
    protocols.add_argument('-t', dest='transport_mode', action='store_const', const='tcp', help='TCP only')
    parser.set_defaults(transport_mode='mixed')
    parser.add_argument("--allow-duplicate-pairs", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--redis-url", help="optional queue Redis URL; passed to children through environment, not command line")
    parser.add_argument("--redis-key")
    parser.add_argument("--redis-mode", choices=("rpush", "set"), default="rpush")
    parser.add_argument("--redis-maxlen", type=int, default=10000)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        if not 0<=args.min_host_available_mib<1e9 or not 1<=args.max_cgroup_memory_percent<=100:
            raise AgentError('Invalid memory guard thresholds')
        args.clock_sync=None
        if not args.dry_run and not args.run_id:
            raise AgentError('Provide a shared --run-id for every node')
        url=args.redis_url or os.getenv('TE_THROUGHPUT_REDIS_URL') or os.getenv('TE_QUEUE_REDIS_URL')
        shared=args.shared_time or (url and not args.dry_run and args.start_at is None and not args.start_file)
        if shared:
            if not args.run_id or not url or args.start_at is not None or args.start_file:
                raise AgentError('Shared time requires explicit run ID and Redis URL; do not supply a separate epoch')
            args.clock_sync=read_schedule(url,args.run_id)
            for name in ('duration','warmup'):
                value=getattr(args,name)
                if value is not None and value!=args.clock_sync[name]:
                    raise AgentError(f'{name} differs from shared clock schedule')
                setattr(args,name,args.clock_sync[name])
            args.redis_url=url
        else:
            if args.duration is None:
                raise AgentError('Provide --duration or --shared-time')
            args.warmup=0 if args.warmup is None else args.warmup
            if not args.dry_run and args.start_at is None and not args.start_file:
                raise AgentError('Use shared Redis time or an explicitly coordinated start epoch')
        args.run_id = sanitize_run_id(args.run_id or time.strftime("run-%Y%m%dT%H%M%SZ", time.gmtime()))
        if args.warmup < 0 or args.duration < 1:
            raise AgentError("warmup must be nonnegative and duration must be positive")
        demands = validate_demands(load_demands(args.demands), args.allow_duplicate_pairs)
        node_map = load_node_map(args.node_map)
        prepared = prepare_flows(demands, args, node_map)
        if args.clock_sync:
            start_at=args.clock_sync['local_start_at']
        elif args.start_file:
            start_at = wait_for_start(args.start_at, args.start_file)
        elif args.start_at is not None:
            start_at = float(args.start_at)
        else:
            start_at = time.time() + args.start_delay
        lead = start_at - time.time()
        if lead < args.min_lead_time and not args.dry_run:
            raise AgentError(f"start time has only {lead:.3f}s lead time; use a future synchronized epoch")
        total_duration = args.warmup + args.duration
        jobs, root = build_jobs(prepared, args, total_duration, start_at)
        if args.dry_run:
            print(json.dumps({"run_id": args.run_id, "node": args.node, "output_dir": str(root), "start_at": start_at, "clock_sync":args.clock_sync, "jobs": [public_job(job) for job in jobs]}, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if not jobs:
            root.mkdir(parents=True, exist_ok=True)
            manifest = {"format": "leo-throughput-agent-manifest-v1", "status": "not_involved", "run_id": args.run_id, "node": args.node, "jobs": [], "failures": []}
            atomic_json(root / "agent-manifest.json", manifest)
            print(json.dumps({"status": "not_involved", "output_dir": str(root), "jobs": 0}, separators=(",", ":")))
            return 0
        manifest = run_jobs(jobs, root, args, total_duration, start_at, prepared)
        return 0 if manifest["status"] == "ok" else 1
    except (AgentError, RedisError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"leo_throughput_agent: error: {exc}", file=sys.stderr)
        return 2


def handle_termination(signum, frame):
    raise InterruptedError("Traffic agent stopped")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, handle_termination)
    raise SystemExit(main())
