#!/usr/bin/env python3
"""Native 1200-node IPv6+IS-IS + 16-source (6784 flows) + IPv6-over-SRv6 0-1 MILP TE runner."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import ipaddress
import math
import os
from pathlib import Path
from statistics import mean, stdev
import subprocess
import sys
import time
from zipfile import ZipFile

import networkx as nx
import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import lil_matrix


LAB = Path("/home/lenovo/bxr_lab")
if not LAB.exists():
    LAB = Path(__file__).resolve().parents[3]
CTRL = LAB / "LEO_TE_Controller"
ARCHIVE = LAB / "16个业务源.zip"
SOURCE_IMAGE = "leo-te-udp-probe:20261130"
SOURCES = tuple(f"SRC{i:02}" for i in range(1, 17))
LEGACY_BANDWIDTH_VERIFIED_RUNS = {"20261206_001808_3921362": (100.0, 1200.0)}
EXCLUDED_RESULT_RUNS = {"20261206_193453_648145"}
SECOND = 1_000_000_000

IPV6_SETNS_WORKER = r'''
import ctypes, heapq, json, os, resource, selectors, socket, sys, time
from struct import Struct

HEADER = Struct("!4sII")
MAGIC = b"OSN4"
SECOND = 1_000_000_000
CLONE_NEWNET = 0x40000000
libc = ctypes.CDLL("libc.so.6", use_errno=True)

def enter_netns(fd):
    if libc.setns(fd, CLONE_NEWNET) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))

def main():
    job = json.loads(sys.stdin.readline())
    seconds = job["seconds"]
    nodes = job["nodes"]  # list of {name, pid, send, receive}
    total_socks = sum(len(n["send"]) + len({(r["destination"], r["port"]) for r in n["receive"]}) for n in nodes) + 64
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and total_socks > soft:
        target_fd = min(max(total_socks, soft), hard if hard != resource.RLIM_INFINITY else total_socks)
        resource.setrlimit(resource.RLIMIT_NOFILE, (target_fd, hard))

    orig_ns = os.open("/proc/self/ns/net", os.O_RDONLY)
    listeners = {}
    inbound_by_sock = {}
    received = {}
    senders = {}
    outgoing = {}
    sent = {}
    errors = {}
    all_socks = []
    try:
        with selectors.DefaultSelector() as wait:
            for n in nodes:
                ns_fd = os.open(f"/proc/{n['pid']}/ns/net", os.O_RDONLY)
                try:
                    enter_netns(ns_fd)
                    node_listeners = {}
                    for row in n["receive"]:
                        ident = row["id"]
                        received[ident] = set()
                        ep = (row["destination"], row["port"])
                        if ep not in node_listeners:
                            conn = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4194304)
                            conn.bind(ep)
                            conn.setblocking(False)
                            node_listeners[ep] = conn
                            all_socks.append(conn)
                            inbound_by_sock[conn] = {}
                            wait.register(conn, selectors.EVENT_READ)
                        inbound_by_sock[node_listeners[ep]][ident] = row
                    for row in n["send"]:
                        ident = row["id"]
                        sent[ident] = 0
                        outgoing[ident] = row
                        conn = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                        conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2097152)
                        conn.bind((row["source"], 18000 + (ident % 40000)))
                        conn.setblocking(False)
                        senders[ident] = conn
                        all_socks.append(conn)
                finally:
                    enter_netns(orig_ns)
                    os.close(ns_fd)

            print("READY", flush=True)
            start = int(sys.stdin.readline())
            duration = seconds * SECOND
            end = start + duration
            schedule = []
            for ident, row in outgoing.items():
                step = max(1, duration // row["packets"])
                offset = (ident * 2654435761) % step
                heapq.heappush(schedule, (start + offset, ident, 0, step))

            while time.monotonic_ns() < end + 2 * SECOND:
                now = time.monotonic_ns()
                for _ in range(512):
                    if not schedule or schedule[0][0] > now:
                        break
                    due, ident, seq, step = heapq.heappop(schedule)
                    row = outgoing[ident]
                    if now < end:
                        packet = HEADER.pack(MAGIC, ident, seq).ljust(row["bytes"], b"x")
                        try:
                            senders[ident].sendto(packet, (row["destination"], row["port"]))
                            sent[ident] += 1
                        except OSError as exc:
                            k = str(exc.errno)
                            errors[k] = errors.get(k, 0) + 1
                    if seq + 1 < row["packets"]:
                        heapq.heappush(schedule, (due + step, ident, seq + 1, step))
                until = max(0.0, min(0.01, (schedule[0][0] - now) / SECOND)) if schedule else 0.01
                for selected, _ in wait.select(until):
                    sock = selected.fileobj
                    rmap = inbound_by_sock[sock]
                    for _ in range(128):
                        try:
                            data, peer = sock.recvfrom(2048)
                        except BlockingIOError:
                            break
                        if len(data) < HEADER.size:
                            continue
                        magic, ident, seq = HEADER.unpack_from(data)
                        row = rmap.get(ident)
                        if magic == MAGIC and row and len(data) == row["bytes"] and peer[0] == row["source"]:
                            received[ident].add(seq)
    finally:
        for conn in all_socks:
            conn.close()
        os.close(orig_ns)
    print(json.dumps({"sent": sent, "received": {ident: len(seqs) for ident, seqs in received.items()}, "errors": errors}), flush=True)

if __name__ == "__main__":
    main()
'''


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def run_cmd(argv, *, input_text=None, timeout=60, check=True):
    p = subprocess.run([str(x) for x in argv], input=input_text, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"Command failed {argv[:6]}: {p.stderr[-800:]}")
    return p


def docker_exec(container, *args, input_text=None, timeout=60, check=True):
    argv = ["docker", "exec"] + (["-i"] if input_text is not None else []) + [container, *args]
    return run_cmd(argv, input_text=input_text, timeout=timeout, check=check)


def host_nsenter(*args, timeout=60):
    argv = [
        "docker", "run", "--rm", "--privileged", "--pid", "host", "--network", "host",
        "--entrypoint", "nsenter", "ubuntu:22.04", "-t", "1", "-m", "-p", "--", *args,
    ]
    return run_cmd(argv, timeout=timeout)


def load_trial_topology(trial_dir: Path):
    models = json.loads((trial_dir / "instance-models.json").read_text())
    topo = json.loads((trial_dir / "topology-fixed.json").read_text())
    admission = json.loads((trial_dir / "resource-admission.json").read_text())

    sats = sorted(
        [v for v in models.values() if v["type"] == "Satellite"],
        key=lambda i: (int(i["extra"]["OrbitIndex"]), int(i["extra"]["SatelliteIndex"])),
    )
    grounds = sorted(
        [v for v in models.values() if v["type"] == "GroundStation"],
        key=lambda i: int(i["extra"]["GroundStationIndex"]),
    )
    ground_instance_map = {int(g["extra"]["GroundStationIndex"]): g["instance_id"] for g in grounds}
    assert len(sats) == 1200 and len(grounds) == 2 and sorted(ground_instance_map) == [0, 1]
    idx_to_container = {}
    for idx, s in enumerate(sats):
        idx_to_container[idx] = f"Satellite_{s['instance_id']}"
    for offset, g in enumerate(grounds):
        idx_to_container[1200 + offset] = f"GroundStation_{g['instance_id']}"

    # Match link bandwidth/delay by IPv6 address pair from topology-fixed.json
    ip_to_params = {}
    for link in topo["links"]:
        ip_a = link["address_infos"][0]["IPV6"].split("/")[0]
        ip_b = link["address_infos"][1]["IPV6"].split("/")[0]
        bw_mbps = float(link["init_parameter"]["bandwidth"]) * 8.0 / 1e6
        delay_ms = max(0.1, float(link["init_parameter"]["delay"]) / 1000.0)
        ip_to_params[ip_a] = (bw_mbps, delay_ms, ip_b)
        ip_to_params[ip_b] = (bw_mbps, delay_ms, ip_a)

    # Build graph and per-node IPv6 directly from /share/topo/<instance_id>
    node_ipv6 = {}
    graph = nx.DiGraph()
    topo_dir = trial_dir / "runtime/share/topo"
    for idx, cname in idx_to_container.items():
        iid = cname.split("_", 1)[1]
        tdata = json.loads((topo_dir / iid).read_text())
        for lid, end_info in tdata.get("end_infos", {}).items():
            peer_name = f"{end_info['type']}_{end_info['instance_id']}"
            local_ip = tdata["link_infos"][lid]["IPV6"].split("/")[0]
            node_ipv6.setdefault(idx, local_ip)
            bw_mbps, delay_ms, peer_ip = ip_to_params[local_ip]
            graph.add_edge(cname, peer_name, capacity=bw_mbps, delay=delay_ms, local_iface=lid, peer_ip=peer_ip)

    return idx_to_container, node_ipv6, graph, admission, ground_instance_map


def parse_16_sources(archive: Path):
    with ZipFile(archive) as zf:
        files = [json.loads(zf.read(m)) for m in zf.infolist() if not m.is_dir()]
    docs = {f["_meta"]["source_node"]["node_id"]: f for f in files}
    if set(docs) != set(SOURCES):
        raise ValueError(f"Expected SRC01-SRC16, got {sorted(docs)}")
    access = {
        name: int(docs[name]["_meta"]["source_node"]["access_candidates_at_reference_snapshot"][0]["satellite_index"])
        for name in SOURCES
    }
    raw_flows = []
    for doc in docs.values():
        for row in doc["auto_flows"]["pairs"]:
            if row["protocol"] != "udp":
                raise ValueError("only UDP supported")
            def ep(k):
                idx = row[k]
                if isinstance(idx, int) and 0 <= idx < 1200:
                    return idx
                return row[k + "_node_id"]
            raw_flows.append((ep("sender"), ep("receiver"), float(row["offered_bps"]), int(row["port"])))
    return raw_flows, access


def attach_16_sources(trial_dir: Path, idx_to_container, graph, access, admission):
    token = trial_dir.name[-8:]
    trial_label = f"opensn.trial={trial_dir.name}"
    slice_name = None
    setup_sh = trial_dir / "setup_host.sh"
    if setup_sh.exists():
        for tok in setup_sh.read_text().split():
            if tok.startswith("--slice="):
                slice_name = tok.split("=", 1)[1]
                break
    cpuset = admission.get("cpu_layout", {}).get("experiment", "8-31")
    source_bindings = {}
    created_containers = []

    for num, name in enumerate(SOURCES, 1):
        sat_idx = access[name]
        sat_c = idx_to_container[sat_idx]
        cname = f"src16-{token}-u{num:02}"
        # Never remove a pre-existing container by a shortened trial name.
        if run_cmd(["docker", "inspect", cname], check=False).returncode == 0:
            raise RuntimeError(f"Source container name already exists: {cname}")
        argv = [
            "docker", "run", "-d", "--rm", "--name", cname,
            "--network", "none", "--cpuset-cpus", cpuset, "--memory", "256m",
            "--ulimit", "nofile=16384:16384",
            "--label", trial_label, "--label", "opensn.role=business-source",
        ]
        if slice_name:
            argv += ["--cgroup-parent", slice_name]
        argv += ["--entrypoint", "/bin/sleep", SOURCE_IMAGE, "infinity"]
        run_cmd(argv)
        created_containers.append(cname)

        src_pid = run_cmd(["docker", "inspect", "-f", "{{.State.Pid}}", cname]).stdout.strip()
        sat_pid = run_cmd(["docker", "inspect", "-f", "{{.State.Pid}}", sat_c]).stdout.strip()
        host_ip = f"fd30:{num:x}::2"
        gw_ip = f"fd30:{num:x}::1"
        subnet = f"fd30:{num:x}::/64"
        r_if = f"acc{num:02}"
        h_if = f"eth0"
        tmp_a = f"va{token[:4]}{num:02}"
        tmp_b = f"vb{token[:4]}{num:02}"
        shell = (
            f"nsenter -t {sat_pid} -n sh -c 'ip link del {r_if} 2>/dev/null || true' && "
            f"ip link add {tmp_a} type veth peer name {tmp_b} && "
            f"ip link set {tmp_a} netns {sat_pid} name {r_if} && "
            f"ip link set {tmp_b} netns {src_pid} name {h_if} && "
            f"nsenter -t {sat_pid} -n sh -ec 'ip link set {r_if} up && ip -6 addr replace {gw_ip}/64 dev {r_if}' && "
            f"nsenter -t {src_pid} -n sh -ec 'ip link set lo up && ip link set {h_if} up && ip -6 addr replace {host_ip}/64 dev {h_if} && ip -6 route replace default via {gw_ip} dev {h_if}'"
        )
        host_nsenter("/bin/sh", "-ec", shell)
        docker_exec(
            sat_c, "vtysh", "-d", "isisd",
            "-c", "configure terminal",
            "-c", "router isis OPENSN",
            "-c", "redistribute ipv6 connected level-2 route-map OPENSN_CONNECTED",
            "-c", "end",
        )
        source_bindings[name] = {
            "container": cname, "router": sat_c, "address": host_ip,
            "gateway": gw_ip, "subnet": subnet, "iface": r_if,
        }

    # Bind DST01..DST09 on GroundStation_0 / GroundStation_1 and advertise via their access satellites into IS-IS
    g0, g1 = idx_to_container[1200], idx_to_container[1201]
    g_sat = {g: next(iter(graph.neighbors(g))) for g in (g0, g1)}
    dst_bindings = {}
    for num in (1, 3, 4, 5, 6, 7, 8, 9):
        name = f"DST{num:02}"
        gnode = g0 if num in (1, 3, 5, 6) else g1
        sat_gw = g_sat[gnode]
        edge = graph[sat_gw][gnode]
        ip = f"fd31::{num:x}"
        docker_exec(gnode, "ip", "-6", "addr", "replace", f"{ip}/128", "dev", "lo")
        docker_exec(sat_gw, "ip", "-6", "route", "replace", f"{ip}/128", "via", edge["peer_ip"], "dev", edge["local_iface"])
        dst_bindings[name] = {"container": gnode, "router": gnode, "address": ip}
    for sat_gw in set(g_sat.values()):
        docker_exec(
            sat_gw, "vtysh", "-d", "isisd",
            "-c", "configure terminal",
            "-c", "ipv6 prefix-list OPENSN_GROUND seq 10 permit fd31::/16 le 128",
            "-c", "route-map OPENSN_GROUND permit 10",
            "-c", "match ipv6 address prefix-list OPENSN_GROUND",
            "-c", "exit",
            "-c", "router isis OPENSN",
            "-c", "redistribute ipv6 kernel level-2 route-map OPENSN_GROUND",
            "-c", "end",
        )

    log(f"16 source containers attached & IS-IS advertised; waiting for IS-IS propagation...")
    expected_prefixes = {ipaddress.IPv6Network(v["subnet"]) for v in source_bindings.values()} | {ipaddress.IPv6Network(v["address"] + "/128") for v in dst_bindings.values()}
    deadline = time.monotonic() + 90
    check_nodes = [g_sat[g0], g_sat[g1], source_bindings["SRC15"]["router"]]
    while True:
        all_ok = True
        for node in check_nodes:
            routes = json.loads(docker_exec(node, "ip", "-j", "-6", "route", "show").stdout)
            prefixes = {ipaddress.IPv6Network(row["dst"], strict=False) for row in routes if row.get("dst") not in (None, "default") and row.get("type", "unicast") == "unicast" and "linkdown" not in row.get("flags", [])}
            if not expected_prefixes.issubset(prefixes):
                all_ok = False
                break
        if all_ok:
            break
        if time.monotonic() > deadline:
            raise RuntimeError("Timed out waiting for IS-IS propagation of 16 source / DST prefixes")
        time.sleep(3)
    log("IS-IS propagation of all 16 source subnets and DST01-DST09 verified")
    return source_bindings, dst_bindings, created_containers


def build_packet_plan(raw_flows, idx_to_container, node_ipv6, source_bindings, dst_bindings, seconds, cap_mbps):
    total = sum(r[2] for r in raw_flows)
    ratio = min(1.0, cap_mbps * 1e6 / total)
    plan = []
    for ident, (src, dst, rate, port) in enumerate(raw_flows, 1):
        def resolve(ep):
            if isinstance(ep, int):
                c = idx_to_container[ep]
                return c, c, node_ipv6[ep]
            if ep in source_bindings:
                b = source_bindings[ep]
                return b["container"], b["router"], b["address"]
            b = dst_bindings[ep]
            return b["container"], b["router"], b["address"]

        sc, sr, sip = resolve(src)
        dc, dr, dip = resolve(dst)
        bits = rate * seconds * ratio
        packets = max(1, round(bits / 8000))
        size = min(1000, max(16, round(bits / (8 * packets))))
        plan.append({
            "id": ident, "sender": sc, "receiver": dc,
            "src_router": sr, "dst_router": dr,
            "source": sip, "destination": dip, "port": port,
            "packets": packets, "bytes": size,
            "mbps": packets * size * 8.0 / seconds / 1e6,
        })
    return plan


def run_udp_phase(label, plan, seconds, work_dir: Path, cpuset="8-31"):
    jobs = defaultdict(lambda: {"send": [], "receive": []})
    for row in plan:
        jobs[row["sender"]]["send"].append(row)
        jobs[row["receiver"]]["receive"].append(row)

    # Fetch container PIDs in a single docker inspect call
    node_names = sorted(jobs.keys())
    inspect_out = run_cmd(["docker", "inspect", "-f", "{{.Name}} {{.State.Pid}}", *node_names], timeout=60).stdout
    pids = {}
    for line in inspect_out.splitlines():
        parts = line.strip().split()
        if len(parts) == 2:
            pids[parts[0].lstrip("/")] = int(parts[1])

    # Partition nodes across 8 balanced setns workers by total flow weight (keeps heavy nodes isolated)
    num_workers = min(8, len(node_names))
    ordered = sorted(node_names, key=lambda n: len(jobs[n]["send"]) + len(jobs[n]["receive"]), reverse=True)
    buckets = [[] for _ in range(num_workers)]
    loads = [0] * num_workers
    for n in ordered:
        bi = min(range(num_workers), key=lambda i: loads[i])
        buckets[bi].append({"name": n, "pid": pids[n], "send": jobs[n]["send"], "receive": jobs[n]["receive"]})
        loads[bi] += len(jobs[n]["send"]) + len(jobs[n]["receive"])

    capture = work_dir / f"{label}-workers"
    capture.mkdir(parents=True, exist_ok=True)
    workers = {}
    for wi, bnodes in enumerate(buckets):
        out_p = capture / f"worker-{wi}.jsonl"
        err_p = capture / f"worker-{wi}.stderr"
        with out_p.open("w") as out, err_p.open("w") as err:
            proc = subprocess.Popen(
                [
                    "docker", "run", "--rm", "-i", "--user", "0:0", "--privileged", "--pid", "host", "--network", "host",
                    "--cpuset-cpus", cpuset, "--ulimit", "nofile=65536:65536",
                    "--entrypoint", "python3", SOURCE_IMAGE, "-B", "-c", IPV6_SETNS_WORKER,
                ],
                stdin=subprocess.PIPE, stdout=out, stderr=err, text=True,
            )
        workers[f"worker-{wi}"] = (proc, out_p, err_p)
        proc.stdin.write(json.dumps({"seconds": seconds, "nodes": bnodes}) + "\n")
        proc.stdin.flush()

    pending = set(workers)
    deadline = time.monotonic() + 120
    while pending:
        for wname in list(pending):
            proc, out_p, err_p = workers[wname]
            with out_p.open() as f:
                if f.readline().strip() == "READY":
                    pending.remove(wname)
                    continue
            if proc.poll() is not None:
                raise RuntimeError(f"{wname} failed before READY: {err_p.read_text()[-1000:]}")
        if pending and time.monotonic() > deadline:
            raise RuntimeError(f"Workers timed out waiting for READY: {sorted(pending)}")
        if pending:
            time.sleep(0.2)

    start = time.monotonic_ns() + 3 * SECOND
    for proc, _, _ in workers.values():
        proc.stdin.write(str(start) + "\n")
        proc.stdin.close()
        proc.stdin = None

    results = {}
    pending = set(workers)
    res_deadline = time.monotonic() + seconds + 180
    while pending:
        for wname in list(pending):
            proc, out_p, err_p = workers[wname]
            with out_p.open() as f:
                f.readline()
                payload = f.readline()
            if payload.endswith("\n"):
                results[wname] = json.loads(payload)
                pending.remove(wname)
            elif proc.poll() is not None:
                raise RuntimeError(f"{wname} exited early: {err_p.read_text()[-1000:]}")
        if pending and time.monotonic() > res_deadline:
            raise RuntimeError(f"{label} workers timed out: {sorted(pending)}")
        if pending:
            time.sleep(0.25)

    for wname, (proc, _, err_p) in workers.items():
        rc = proc.wait(timeout=max(5, res_deadline - time.monotonic()))
        if rc != 0:
            raise RuntimeError(f"{label} {wname} exited {rc}: {err_p.read_text()[-800:]}")

    tx = {int(k): v for r in results.values() for k, v in r["sent"].items()}
    rx = {int(k): v for r in results.values() for k, v in r["received"].items()}
    target = sum(r["packets"] * r["bytes"] for r in plan)
    sent = sum(tx[r["id"]] * r["bytes"] for r in plan)
    received = sum(rx[r["id"]] * r["bytes"] for r in plan)
    summary = {
        "target_mbps": target * 8.0 / seconds / 1e6,
        "sent_mbps": sent * 8.0 / seconds / 1e6,
        "received_mbps": received * 8.0 / seconds / 1e6,
        "loss": 1.0 - received / sent if sent else 1.0,
        "sending_errors": {n: r["errors"] for n, r in results.items() if r["errors"]},
    }
    log(f"[{label}] sent={summary['sent_mbps']:.2f}/{summary['target_mbps']:.2f} Mbps, recv={summary['received_mbps']:.2f} Mbps, loss={summary['loss']*100:.2f}%")
    return summary


def solve_ipv6_srv6_te(graph: nx.DiGraph, plan, k_paths=10):
    od_flows = defaultdict(list)
    for f in plan:
        od_flows[(f["src_router"], f["dst_router"])].append(f)

    igp_path = {}
    base_load = defaultdict(float)
    for (u, v), flist in od_flows.items():
        if u == v:
            igp_path[(u, v)] = [u]
            continue
        p0 = nx.shortest_path(graph, u, v, weight="delay")
        igp_path[(u, v)] = p0
        tot = sum(f["mbps"] for f in flist)
        for a, b in zip(p0, p0[1:]):
            base_load[(a, b)] += tot

    base_peak = max((l / graph[a][b]["capacity"] for (a, b), l in base_load.items()), default=0.0)

    od_cands = {}
    for (u, v), flist in od_flows.items():
        if u == v:
            continue
        base = igp_path[(u, v)]
        touches_hot = any(base_load[(a, b)] / graph[a][b]["capacity"] > 0.65 for a, b in zip(base, base[1:]))
        if not touches_hot:
            od_cands[(u, v)] = [base]
            continue
        gtmp = graph.copy()
        paths = [base]
        seen = {tuple(base)}
        for _ in range(k_paths - 1):
            for a, b in zip(paths[-1], paths[-1][1:]):
                if not (a.startswith("GroundStation_") or b.startswith("GroundStation_")):
                    gtmp[a][b]["delay"] *= 3.0
            try:
                cand = nx.shortest_path(gtmp, u, v, weight="delay")
            except nx.NetworkXNoPath:
                break
            if tuple(cand) not in seen:
                seen.add(tuple(cand))
                paths.append(cand)
        od_cands[(u, v)] = paths

    active_flows = []
    bg_load = defaultdict(float)
    for f in plan:
        u, v = f["src_router"], f["dst_router"]
        if u == v:
            continue
        cands = od_cands[(u, v)]
        if len(cands) <= 1:
            for a, b in zip(cands[0], cands[0][1:]):
                bg_load[(a, b)] += f["mbps"] * (f["bytes"] + 28.0) / f["bytes"]
        else:
            active_flows.append((f, cands))

    used_edges = sorted({(a, b) for _, cands in active_flows for cp in cands for a, b in zip(cp, cp[1:])})
    edge_idx = {e: i for i, e in enumerate(used_edges)}
    nf = len(active_flows)
    nv = sum(len(cs) for _, cs in active_flows) + 1

    mat = lil_matrix((nf + len(used_edges), nv))
    lb = np.full(nf + len(used_edges), -np.inf)
    ub = np.zeros(nf + len(used_edges))
    lb[:nf] = ub[:nf] = 1.0
    for i, (a, b) in enumerate(used_edges):
        ub[nf + i] = -bg_load[(a, b)] / graph[a][b]["capacity"]
        mat[nf + i, -1] = -1.0

    obj = np.zeros(nv)
    obj[-1] = 1_000_000.0
    integ = np.ones(nv)
    integ[-1] = 0

    col = 0
    flow_cols = []
    for fi, (f, cands) in enumerate(active_flows):
        cols = []
        # All active flows get explicit 1-SID SRv6 path so ECMP cannot collide with MILP!
        wire_mbps = f["mbps"] * (f["bytes"] + 28.0 + 40.0 + 8.0 + 16.0) / f["bytes"]
        for ci, cp in enumerate(cands):
            mat[fi, col] = 1.0
            for a, b in zip(cp, cp[1:]):
                mat[nf + edge_idx[(a, b)], col] = wire_mbps / graph[a][b]["capacity"]
            obj[col] = len(cp) * 1.0
            cols.append(col)
            col += 1
        flow_cols.append(cols)

    t0 = time.monotonic()
    sol = milp(
        c=obj, integrality=integ,
        bounds=Bounds(np.zeros(nv), np.r_[np.ones(nv - 1), np.inf]),
        constraints=LinearConstraint(mat.tocsr(), lb, ub),
        options={"time_limit": 25.0, "mip_rel_gap": 0.01},
    )
    solve_s = time.monotonic() - t0
    if sol.x is None:
        raise RuntimeError(f"IPv6-over-SRv6 MILP failed: {sol.message}")

    # Assign unique fd02:<hi>:<lo>::1 SID per unique chosen path
    path_sids = {}
    hop_routes = defaultdict(set)   # node -> {(sid, dev)}
    tail_addrs = defaultdict(set)   # tail_node -> {sid}
    headends = {}
    table_ids = defaultdict(dict)

    for (f, cands), cols in zip(active_flows, flow_cols):
        best_ci = max(range(len(cols)), key=lambda ci: sol.x[cols[ci]])
        cp = tuple(cands[best_ci])
        if cp not in path_sids:
            pid = len(path_sids) + 1
            sid = f"fd02:{pid >> 8:x}:{pid & 255:x}::1"
            path_sids[cp] = sid
            tail_addrs[cp[-1]].add(sid)
            for a, b in zip(cp, cp[1:]):
                dev = graph[a][b]["local_iface"]
                peer_dev = graph[b][a]["local_iface"]
                hop_routes[a].add((sid, dev, b, peer_dev))
        sid = path_sids[cp]
        headend = f["src_router"]
        key = (cp, f["destination"])
        if key not in table_ids[headend]:
            tid = 1000 + len(table_ids[headend])
            table_ids[headend][key] = tid
            egress = graph[cp[0]][cp[1]]["local_iface"]
            headends.setdefault(headend, {"tables": [], "rules": []})["tables"].append({
                "table": tid, "dst": f["destination"], "sid": sid, "egress": egress,
            })
        tid = table_ids[headend][key]
        headends[headend]["rules"].append({
            "priority": 12100, "src": f["source"], "dst": f["destination"], "dport": f["port"], "table": tid,
        })

    info = {
        "status": int(sol.status), "message": sol.message, "solve_seconds": round(solve_s, 3),
        "baseline_peak_util": round(base_peak, 4), "te_peak_util_wire": round(float(sol.x[-1]), 4),
        "active_flows": nf, "unique_paths": len(path_sids),
        "headends": len(headends), "transit_nodes": len(hop_routes),
    }
    log(f"IPv6-over-SRv6 MILP solved: {info}")
    return {
        "milp": info, "hop_routes": dict(hop_routes),
        "tail_addrs": dict(tail_addrs), "headends": headends,
    }


def apply_ipv6_srv6(solution):
    # Enable IPv6 + seg6 and read per-interface fe80 link-local addresses on transit/tail nodes
    def enable_and_read_fe80(node):
        cmd = (
            "sysctl -w net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.default.disable_ipv6=0 "
            "net.ipv6.conf.all.forwarding=1 net.ipv6.conf.all.seg6_enabled=1 net.ipv6.conf.default.seg6_enabled=1 "
            ">/dev/null 2>&1 || true; "
            'for f in /proc/sys/net/ipv6/conf/*/disable_ipv6; do echo 0 > "$f" 2>/dev/null || true; done; '
            'for f in /proc/sys/net/ipv6/conf/*/seg6_enabled; do echo 1 > "$f" 2>/dev/null || true; done; '
            "ip -6 -o addr show scope link"
        )
        out = docker_exec(node, "sh", "-c", cmd).stdout
        res = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[2] == "inet6":
                res[parts[1]] = parts[3].split("/")[0]
        return node, res

    all_nodes = sorted(set(solution["hop_routes"]) | set(solution["tail_addrs"]) | set(solution["headends"]))
    with ThreadPoolExecutor(max_workers=24) as pool:
        fe80_map = dict(pool.map(enable_and_read_fe80, all_nodes))

    # Retry once after 1.5s if any peer interface was still completing DAD
    missing_nodes = [n for n, m in fe80_map.items() if not m]
    if missing_nodes:
        time.sleep(1.5)
        with ThreadPoolExecutor(max_workers=24) as pool:
            fe80_map.update(dict(pool.map(enable_and_read_fe80, missing_nodes)))

    def install_underlay(node):
        lines = []
        if node in solution["headends"]:
            lines.append("addr replace fd00::1/128 dev lo nodad")
        for sid in solution["tail_addrs"].get(node, ()):
            lines.append(f"addr replace {sid}/128 dev lo")
        for sid, dev, peer_node, peer_dev in solution["hop_routes"].get(node, ()):
            peer_fe80 = fe80_map.get(peer_node, {}).get(peer_dev)
            if not peer_fe80:
                raise RuntimeError(f"Missing peer fe80 for {node}({dev}) -> {peer_node}({peer_dev})")
            lines.append(f"route replace {sid}/128 via {peer_fe80} dev {dev}")
        if lines:
            docker_exec(node, "ip", "-6", "-batch", "-", input_text="\n".join(lines) + "\n")
        if node in solution["headends"]:
            docker_exec(node, "ip", "sr", "tunsrc", "set", "fd00::1")

    with ThreadPoolExecutor(max_workers=24) as pool:
        list(pool.map(install_underlay, all_nodes))

    # 2. Install IPv6 encap seg6 routes + per-flow ip -6 rules on headends
    def install_headend(headend):
        spec = solution["headends"][headend]
        lines = []
        for t in spec["tables"]:
            lines.append(
                f"route replace {t['dst']}/128 table {t['table']} proto static "
                f"encap seg6 mode encap segs {t['sid']} dev {t['egress']}"
            )
        for r in spec["rules"]:
            lines.append(
                f"rule add priority {r['priority']} from {r['src']}/128 to {r['dst']}/128 "
                f"ipproto 17 dport {r['dport']} lookup {r['table']} protocol static"
            )
        docker_exec(headend, "ip", "-6", "-batch", "-", input_text="\n".join(lines) + "\n")

    with ThreadPoolExecutor(max_workers=24) as pool:
        list(pool.map(install_headend, list(solution["headends"])))
    log(f"Installed IPv6-over-SRv6 (with via fe80 + per-iface seg6) on {len(solution['headends'])} headends, {len(all_nodes)} transit/tail nodes")


def clear_ipv6_srv6(solution):
    def clear_headend(headend):
        spec = solution["headends"][headend]
        lines = []
        for r in spec["rules"]:
            lines.append(
                f"rule del priority {r['priority']} from {r['src']}/128 to {r['dst']}/128 "
                f"ipproto 17 dport {r['dport']} lookup {r['table']} protocol static"
            )
        for t in spec["tables"]:
            lines.append(f"route flush table {t['table']}")
        docker_exec(headend, "ip", "-6", "-batch", "-", input_text="\n".join(lines) + "\n", check=False)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(clear_headend, list(solution["headends"])))

    all_nodes = sorted(set(solution["hop_routes"]) | set(solution["tail_addrs"]) | set(solution["headends"]))

    def clear_underlay(node):
        lines = []
        for sid, dev, _, _ in solution["hop_routes"].get(node, ()):
            lines.append(f"route del {sid}/128 dev {dev}")
        for sid in solution["tail_addrs"].get(node, ()):
            lines.append(f"addr del {sid}/128 dev lo")
        if node in solution["headends"]:
            lines.append("addr del fd00::1/128 dev lo")
        if lines:
            docker_exec(node, "ip", "-6", "-batch", "-", input_text="\n".join(lines) + "\n", check=False)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(clear_underlay, all_nodes))
    log("Cleared all IPv6-over-SRv6 policies and transit SIDs")


def admission_link_mbps(admission, key):
    value = admission.get(key)
    if value is None:
        return None
    return float(value) * 8.0 / 1e6


def inferred_cycle_target_mbps(cycle):
    targets = []
    for phase in ("baseline", "te"):
        value = cycle.get(phase, {}).get("target_mbps")
        if isinstance(value, (int, float)):
            targets.append(float(value))
    return mean(targets) if targets else None


def result_matches_effective_config(data, load_mbps, isl_mbps=None, ground_mbps=None, run_id=None):
    if data.get("status") != "completed":
        return False
    if data.get("workload") != "16-sources-6784-flows":
        return False
    if data.get("scale") != "60x20":
        return False
    if data.get("paired_load_valid") is not True:
        return False
    cycles = data.get("cycles")
    if not isinstance(cycles, list) or not cycles:
        return False
    if int(data.get("completed_cycles", 0)) != len(cycles):
        return False

    nominal_load = int(round(float(load_mbps)))
    explicit_load = data.get("load_mbps")
    if explicit_load is not None:
        if abs(float(explicit_load) - float(load_mbps)) > 1e-9:
            return False
    else:
        targets = [inferred_cycle_target_mbps(c) for c in cycles]
        if any(t is None or int(round(t)) != nominal_load for t in targets):
            return False

    legacy_bandwidth = LEGACY_BANDWIDTH_VERIFIED_RUNS.get(run_id)
    for index, (key, expected) in enumerate((("isl_mbps", isl_mbps), ("ground_mbps", ground_mbps))):
        actual = data.get(key)
        if actual is not None:
            if expected is not None and abs(float(actual) - float(expected)) > 1e-6:
                return False
        elif legacy_bandwidth is not None and expected is not None:
            if abs(legacy_bandwidth[index] - float(expected)) > 1e-6:
                return False
        elif expected is not None:
            return False
    return True


def collect_matching_runs(load_mbps, isl_mbps=None, ground_mbps=None):
    rows = []
    for result_path in sorted((CTRL / "results/runs").glob("*/result.json")):
        try:
            data = json.loads(result_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if result_path.parent.name not in EXCLUDED_RESULT_RUNS and result_matches_effective_config(data, load_mbps, isl_mbps, ground_mbps, run_id=result_path.parent.name):
            rows.append((result_path.parent.name, result_path.resolve(), data))
    rows.sort(key=lambda row: row[0])
    return rows


def write_combined_load_summary(load_mbps, admission):
    isl_mbps = admission_link_mbps(admission, "isl_bandwidth_bps")
    ground_mbps = admission_link_mbps(admission, "ground_bandwidth_bps")
    runs = collect_matching_runs(load_mbps, isl_mbps, ground_mbps)
    cycle_rows = []
    for run_id, result_path, data in runs:
        for cycle in sorted(data["cycles"], key=lambda row: row.get("cycle", 0)):
            cycle_rows.append((run_id, result_path, cycle))

    paired_valid = bool(runs) and all(data.get("paired_load_valid") is True for _, _, data in runs)
    if cycle_rows:
        imps = [float(c["improvement_percent"]) for _, _, c in cycle_rows]
        mean_imp = mean(imps)
        std_imp = stdev(imps) if len(imps) > 1 else 0.0
        status = "completed" if all(data.get("status") == "completed" for _, _, data in runs) else "mixed"
    else:
        mean_imp = 0.0
        std_imp = 0.0
        status = "no_matching_completed_runs"

    nominal_load = int(round(float(load_mbps)))
    lines = [
        "",
        f"========== 实验结果汇总 (1200星 IPv6+IS-IS + 16业务源 IPv6-over-SRv6 TE, {nominal_load} Mbps) ==========",
        f"总状态: {status}",
        f"累计实验次数: {len(runs)}",
        f"累计已完成周期: {len(cycle_rows)}",
        f"全部周期平均提升: {mean_imp:.4f}%",
        f"全部周期提升标准差: {std_imp:.4f}%",
        f"配对负载有效: {paired_valid}",
        "",
    ]
    for index, (run_id, result_path, cycle) in enumerate(cycle_rows, 1):
        base = cycle["baseline"]
        te = cycle["te"]
        lines.append(
            f"周期 {index}: Baseline={base['received_mbps']:.3f} Mbps (loss={base['loss']*100:.2f}%) "
            f"| TE={te['received_mbps']:.3f} Mbps (loss={te['loss']*100:.2f}%) "
            f"| 提升={cycle['improvement_percent']:+.3f}% "
            f"| run_id={run_id} | 原周期={cycle.get('cycle', '?')} | result.json={result_path}"
        )
    lines.append(
        f"\n汇总口径: scale=60x20, workload=16-sources-6784-flows, ISL={isl_mbps:.1f} Mbps, "
        f"Ground={ground_mbps:.1f} Mbps, 目标负载={float(load_mbps):.1f} Mbps"
    )
    output = CTRL / "results" / f"{nominal_load}mbps_all_summary.txt"
    output.write_text("\n".join(lines) + "\n")
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--trial-dir", type=Path, required=True)
    parser.add_argument("--load-mbps", type=float, default=750.0)
    parser.add_argument("--cycles", type=int, default=3)
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_") + str(os.getpid())
    out_dir = CTRL / "results/runs" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    log(f"本次运行目录：{out_dir}")

    idx_to_container, node_ipv6, graph, admission, ground_instance_map = load_trial_topology(args.trial_dir)
    raw_flows, access = parse_16_sources(ARCHIVE)
    source_bindings, dst_bindings, created_containers = attach_16_sources(
        args.trial_dir, idx_to_container, graph, access, admission,
    )
    experiment_cpuset = admission.get("cpu_layout", {}).get("experiment", "8-31")
    plan = build_packet_plan(raw_flows, idx_to_container, node_ipv6, source_bindings, dst_bindings, args.seconds, args.load_mbps)
    log(f"Prepared 16-source workload: {len(plan)} flows, target={args.load_mbps:.1f} Mbps, {args.cycles} cycles x {args.seconds}s")

    solution = None
    cycles = []
    try:
        for cyc in range(1, args.cycles + 1):
            base = run_udp_phase(f"baseline_{cyc}", plan, args.seconds, out_dir, cpuset=experiment_cpuset)
            if solution is None:
                solution = solve_ipv6_srv6_te(graph, plan)
                (out_dir / "milp-plan.json").write_text(json.dumps(solution["milp"], indent=2))
            apply_ipv6_srv6(solution)
            try:
                te = run_udp_phase(f"te_{cyc}", plan, args.seconds, out_dir, cpuset=experiment_cpuset)
            finally:
                clear_ipv6_srv6(solution)
            imp = (te["received_mbps"] / base["received_mbps"] - 1.0) * 100.0 if base["received_mbps"] else 0.0
            cycles.append({"cycle": cyc, "baseline": base, "te": te, "improvement_percent": imp})
            log(f"[cycle {cyc}] baseline={base['received_mbps']:.2f} TE={te['received_mbps']:.2f} Mbps improvement={imp:+.2f}%")
    finally:
        if created_containers:
            run_cmd(["docker", "rm", "-f", *created_containers], check=False, timeout=90)

    imps = [c["improvement_percent"] for c in cycles]
    mean_imp = mean(imps)
    std_imp = stdev(imps) if len(imps) > 1 else 0.0
    paired_valid = all(
        abs(c["baseline"]["sent_mbps"] - c["te"]["sent_mbps"]) / max(1e-6, c["baseline"]["sent_mbps"]) < 0.05
        for c in cycles
    )
    result = {
        "status": "completed",
        "workload": "16-sources-6784-flows",
        "scale": admission.get("scale", "60x20"),
        "load_mbps": float(args.load_mbps),
        "isl_mbps": admission_link_mbps(admission, "isl_bandwidth_bps"),
        "ground_mbps": admission_link_mbps(admission, "ground_bandwidth_bps"),
        "ground_station_instances": ground_instance_map,
        "completed_cycles": len(cycles),
        "mean_improvement_percent": mean_imp,
        "improvement_stddev_percent": std_imp,
        # This workload records aggregate phase counters, not per-second stability samples.
        "phase_stable": None,
        "paired_load_valid": paired_valid,
        "target_met": None,
        "positive_improvement": mean_imp > 0.0,
        "milp": solution["milp"] if solution else None,
        "cycles": cycles,
    }
    (out_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    lines = [
        "",
        "========== 实验结果 (1200星 IPv6+IS-IS + 16业务源 IPv6-over-SRv6 TE) ==========",
        f"状态: {result['status']}",
        f"已完成周期: {result['completed_cycles']}",
        f"平均提升: {mean_imp:.4f}%",
        f"提升标准差: {std_imp:.4f}%",
        f"配对负载有效: {paired_valid}",
        "",
    ]
    for c in cycles:
        lines.append(
            f"周期 {c['cycle']}: Baseline={c['baseline']['received_mbps']:.3f} Mbps (loss={c['baseline']['loss']*100:.2f}%) "
            f"| TE={c['te']['received_mbps']:.3f} Mbps (loss={c['te']['loss']*100:.2f}%) | 提升={c['improvement_percent']:+.3f}%"
        )
    lines.append(f"\n完整 JSON: {out_dir / 'result.json'}")
    summary_text = "\n".join(lines) + "\n"
    (out_dir / "summary.txt").write_text(summary_text)
    combined_summary = write_combined_load_summary(args.load_mbps, admission)
    print(summary_text, flush=True)
    log(f"同档位累计汇总已更新：{combined_summary}")


if __name__ == "__main__":
    main()
