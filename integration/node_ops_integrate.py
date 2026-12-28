#!/usr/bin/env python3
"""Node-local operations exposed through run_integrate.sh."""

import argparse
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

MONITOR_PORT = 6504
TABLE_6004 = "6004"
ROUTE_MONITOR_PATH = "/route_monitor.sh"
MONITOR_LOG = "/var/log/leo-policy-udp-receiver.log"
NODE_RE = re.compile(r"L([0-9]{2})([0-9]{2})\Z")
PYTHON3_RE = re.compile(r"python3(?:\.[0-9]+)?\Z")
SEGS_SHOW_RE = re.compile(r"\bsegs\s+\d+\s*\[\s*([^\]]*)\]")


class NodeOpsError(Exception):
    pass


def default_runner(argv, timeout=10):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def normalize_route_line(line):
    collapsed = re.sub(r"\s+", " ", line.strip())

    def replace_segments(match):
        items = [item for item in re.split(r"[\s,]+", match.group(1).strip()) if item]
        return "segs " + ",".join(items)

    return SEGS_SHOW_RE.sub(replace_segments, collapsed)


def route_tokens(line):
    return normalize_route_line(line).split()


def is_encap_seg6_line(line):
    tokens = route_tokens(line)
    return any(
        tokens[index] == "encap" and index + 1 < len(tokens) and tokens[index + 1] == "seg6"
        for index in range(len(tokens))
    )


def route_delete_args(line, table=None):
    tokens = route_tokens(line)
    if not tokens or not is_encap_seg6_line(line):
        raise ValueError("not an exact 'encap seg6' route line")

    encap_index = next(
        index for index in range(len(tokens) - 1)
        if tokens[index] == "encap" and tokens[index + 1] == "seg6"
    )
    attribute_names = {"dev", "via", "proto", "metric", "scope", "pref", "expires", "table"}
    output_flags = {"linkdown", "dead", "offload", "trap", "notify"}
    encap_end = len(tokens)
    for index in range(encap_index + 1, len(tokens)):
        if tokens[index] in attribute_names or tokens[index] in output_flags:
            encap_end = index
            break

    args = [tokens[0]]
    if table is not None:
        args.extend(["table", str(table)])
    args.extend(tokens[encap_index:encap_end])

    for attribute in ("via", "dev", "metric"):
        try:
            index = tokens.index(attribute, encap_end)
        except ValueError:
            continue
        if index + 1 < len(tokens):
            args.extend([attribute, tokens[index + 1]])
    return args


def ip_route_show_lines(table=None, runner=default_runner):
    command = ["ip", "-6", "route", "show"]
    if table is not None:
        command.extend(["table", str(table)])
    result = runner(command, timeout=10)
    if result.returncode != 0:
        if table == TABLE_6004:
            return []
        raise NodeOpsError((result.stderr or result.stdout or "ip route show failed").strip())
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def clear_srv6(runner=default_runner):
    removed = {"main": 0, TABLE_6004: 0}
    failures = []

    for label, table in (("main", None), (TABLE_6004, TABLE_6004)):
        try:
            lines = ip_route_show_lines(table=table, runner=runner)
        except NodeOpsError as exc:
            failures.append({"table": label, "error": str(exc)})
            continue

        seen = set()
        for line in lines:
            if not is_encap_seg6_line(line):
                continue
            normalized = normalize_route_line(line)
            if normalized in seen:
                continue
            seen.add(normalized)
            try:
                delete_args = route_delete_args(line, table=table)
            except ValueError as exc:
                failures.append({"table": label, "route": normalized, "error": str(exc)})
                continue
            result = runner(["ip", "-6", "route", "del"] + delete_args, timeout=10)
            if result.returncode == 0:
                removed[label] += 1
            else:
                failures.append({
                    "table": label,
                    "route": normalized,
                    "error": (result.stderr or result.stdout or "ip route del failed").strip(),
                })

    payload = {
        "status": "ok" if not failures else "error",
        "removed_main": removed["main"],
        "removed_table_6004": removed[TABLE_6004],
    }
    if failures:
        payload["failures"] = failures
    return payload, 0 if not failures else 1


def decode_cmdline(data):
    if not data:
        return ()
    return tuple(
        part.decode("utf-8", errors="replace")
        for part in data.rstrip(b"\0").split(b"\0")
        if part
    )


def read_cmdline(proc_root, pid):
    try:
        data = (Path(proc_root) / str(pid) / "cmdline").read_bytes()
    except OSError:
        return ()
    return decode_cmdline(data)


def valid_node_name(value):
    match = NODE_RE.fullmatch(value or "")
    if not match:
        return False
    ring, node = map(int, match.groups())
    return 1 <= ring <= 6 and 1 <= node <= 11


def is_route_monitor_shell(argv):
    if len(argv) < 2:
        return False
    executable = os.path.basename(argv[0])
    if executable not in {"sh", "bash", "dash"}:
        return False
    return any(argument == ROUTE_MONITOR_PATH for argument in argv[1:])


def is_route_monitor_python(argv, port=MONITOR_PORT):
    if len(argv) != 5:
        return False
    executable = os.path.basename(argv[0])
    if not PYTHON3_RE.fullmatch(executable):
        return False
    if argv[1] != "-" or not valid_node_name(argv[2]) or argv[4] != str(port):
        return False
    try:
        ipaddress.IPv6Address(argv[3])
    except ValueError:
        return False
    return True


def classify_monitor_argv(argv, port=MONITOR_PORT):
    if is_route_monitor_python(argv, port=port):
        return "python"
    if is_route_monitor_shell(argv):
        return "shell"
    return None


def iter_process_cmdlines(proc_root):
    root = Path(proc_root)
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        pid = int(entry.name)
        yield pid, read_cmdline(root, pid)


def scan_monitor_processes(proc_root="/proc", port=MONITOR_PORT, exclude_own=True):
    rows = []
    for pid, argv in iter_process_cmdlines(proc_root):
        if exclude_own and pid == os.getpid():
            continue
        kind = classify_monitor_argv(argv, port=port)
        if kind:
            rows.append({"pid": pid, "kind": kind, "argv": list(argv)})
    rows.sort(key=lambda row: row["pid"])
    return rows


def scan_udp_port_entries(proc_root="/proc", port=MONITOR_PORT):
    root = Path(proc_root)
    entries = []
    for family, filename in (("udp6", "udp6"), ("udp", "udp")):
        try:
            lines = (root / "net" / filename).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 10 or ":" not in parts[1]:
                continue
            try:
                local_port = int(parts[1].rsplit(":", 1)[1], 16)
                inode = int(parts[9])
            except ValueError:
                continue
            if local_port != port:
                continue
            entries.append({
                "family": family,
                "local": parts[1],
                "state": parts[3],
                "inode": inode,
            })
    return entries


def socket_owners_by_inode(proc_root, inodes):
    wanted = {f"socket:[{inode}]": inode for inode in inodes if inode}
    owners = {inode: set() for inode in wanted.values()}
    if not wanted:
        return owners
    root = Path(proc_root)
    try:
        processes = list(os.scandir(root))
    except OSError:
        return owners
    for process in processes:
        if not process.name.isdigit():
            continue
        fd_dir = root / process.name / "fd"
        try:
            fds = list(os.scandir(fd_dir))
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd.path)
            except OSError:
                continue
            if target in wanted:
                owners[wanted[target]].add(int(process.name))
    return owners


def monitor_status(proc_root="/proc", port=MONITOR_PORT):
    entries = scan_udp_port_entries(proc_root=proc_root, port=port)
    owners = socket_owners_by_inode(proc_root, [entry["inode"] for entry in entries])
    socket_pids = sorted(set().union(*owners.values()))
    monitor_rows = scan_monitor_processes(proc_root=proc_root, port=port)
    monitor_pids = [row["pid"] for row in monitor_rows]
    # The launcher execs the IPv6 Python receiver. Verify every socket owner
    # so a stale shell or a second, unrelated socket cannot imply readiness.
    receivers = {row["pid"] for row in monitor_rows if row["kind"] == "python"}
    state = "stopped"
    if entries:
        state = "running"
        for entry in entries:
            pids = owners.get(entry["inode"])
            if entry["family"] != "udp6" or not pids or not pids.issubset(receivers):
                state = "occupied"
                break
    all_pids = sorted(set(socket_pids) | set(monitor_pids))
    return {
        "status": state,
        "action": "status",
        "port": port,
        "pids": all_pids,
        "socket_pids": socket_pids,
        "monitor_pids": monitor_pids,
        "socket_count": len(entries),
    }


def port_in_use(proc_root="/proc", port=MONITOR_PORT):
    return bool(scan_udp_port_entries(proc_root=proc_root, port=port))


def process_alive(proc_root, pid):
    process_dir = Path(proc_root) / str(pid)
    if not process_dir.exists():
        return False
    try:
        stat = (process_dir / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    closing = stat.rfind(")")
    if closing >= 0 and len(stat) > closing + 2:
        state = stat[closing + 2:].split()[0]
        return state != "Z"
    return True


def stop_monitor(timeout=8.0, proc_root="/proc", port=MONITOR_PORT, killer=None, sleeper=time.sleep):
    killer = killer or os.kill
    rows = scan_monitor_processes(proc_root=proc_root, port=port)
    pids = [row["pid"] for row in rows]
    signaled = []
    signal_errors = []

    if not rows:
        free = not port_in_use(proc_root=proc_root, port=port)
        payload = {
            "status": "ok" if free else "error",
            "action": "stop",
            "port": port,
            "port_free": free,
            "already_stopped": free,
            "signaled": [],
        }
        if not free:
            payload["error"] = "UDP port is occupied by a non-route_monitor process; refusing to kill it"
            return payload, 1
        return payload, 0

    for pid in pids:
        try:
            killer(pid, signal.SIGTERM)
            signaled.append(pid)
        except ProcessLookupError:
            pass
        except OSError as exc:
            signal_errors.append({"pid": pid, "error": str(exc)})

    started = time.monotonic()
    deadline = started + timeout
    grace_deadline = started + min(2.0, max(0.2, timeout / 2.0))
    kill_sent = False
    while time.monotonic() < deadline:
        alive = [pid for pid in pids if process_alive(proc_root, pid)]
        occupied = port_in_use(proc_root=proc_root, port=port)
        if not alive and not occupied and not signal_errors:
            return {
                "status": "ok",
                "action": "stop",
                "port": port,
                "port_free": True,
                "already_stopped": False,
                "signaled": signaled,
            }, 0
        if not kill_sent and time.monotonic() >= grace_deadline:
            for pid in alive:
                try:
                    killer(pid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
            kill_sent = True
        sleeper(0.05)

    remaining = [pid for pid in pids if process_alive(proc_root, pid)]
    occupied = port_in_use(proc_root=proc_root, port=port)
    payload = {
        "status": "error",
        "action": "stop",
        "port": port,
        "port_free": not occupied,
        "already_stopped": False,
        "signaled": signaled,
        "remaining_pids": remaining,
    }
    if signal_errors:
        payload["signal_errors"] = signal_errors
    payload["error"] = "timed out waiting for route_monitor processes and UDP port release"
    return payload, 1


def log_has_listen_since(log_path, offset):
    path = Path(log_path)
    try:
        size = path.stat().st_size
        if size < offset:
            offset = 0
        with path.open("rb") as handle:
            handle.seek(offset)
            return b"LISTEN " in handle.read()
    except OSError:
        return False


def wait_for_monitor_ready(log_path, offset, timeout, proc_root="/proc", port=MONITOR_PORT, sleeper=time.sleep):
    deadline = time.monotonic() + timeout
    while True:
        if log_has_listen_since(log_path, offset):
            status = monitor_status(proc_root=proc_root, port=port)
            if status["status"] == "running":
                return status
        if time.monotonic() >= deadline:
            return None
        sleeper(0.05)


def start_monitor(timeout=8.0, proc_root="/proc", port=MONITOR_PORT,
                  route_monitor_path=ROUTE_MONITOR_PATH, log_path=None,
                  popen_factory=subprocess.Popen, sleeper=time.sleep):
    log_path = log_path or os.environ.get("LOG", MONITOR_LOG)
    current = monitor_status(proc_root=proc_root, port=port)
    if current["status"] == "running":
        current.update({"action": "start", "already_running": True, "started": False})
        return current, 0
    if current["status"] == "occupied":
        current.update({
            "status": "error",
            "action": "start",
            "started": False,
            "error": "UDP port owner is unrelated or unverified; refusing to replace it",
        })
        return current, 1

    if current["monitor_pids"]:
        status = wait_for_monitor_ready(log_path, 0, timeout, proc_root=proc_root, port=port, sleeper=sleeper)
        if status:
            status.update({"action": "start", "already_running": True, "started": False})
            return status, 0
        return {
            "status": "error",
            "action": "start",
            "port": port,
            "monitor_pids": current["monitor_pids"],
            "error": "route_monitor process exists but UDP port did not become ready",
        }, 1

    if not os.path.exists(route_monitor_path):
        return {
            "status": "skipped",
            "action": "start",
            "port": port,
            "running": False,
            "reason": "route_monitor_missing",
            "route_monitor_path": route_monitor_path,
        }, 0

    try:
        offset = os.path.getsize(log_path)
    except OSError:
        offset = 0
    try:
        process = popen_factory(
            [route_monitor_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        return {
            "status": "error",
            "action": "start",
            "port": port,
            "error": str(exc),
        }, 1

    status = wait_for_monitor_ready(log_path, offset, timeout, proc_root=proc_root, port=port, sleeper=sleeper)
    if status:
        status.update({
            "action": "start",
            "already_running": False,
            "started": True,
            "launcher_pid": process.pid,
        })
        return status, 0

    returncode = process.poll()
    if returncode is None:
        try:
            os.kill(process.pid, signal.SIGTERM)
        except OSError:
            pass
    return {
        "status": "error",
        "action": "start",
        "port": port,
        "started": False,
        "launcher_pid": process.pid,
        "process_returncode": returncode,
        "error": "timed out waiting for LISTEN log and UDP port readiness",
    }, 1


def monitor_operation(action, timeout=8.0):
    if action == "status":
        return monitor_status(), 0
    if action == "stop":
        return stop_monitor(timeout=timeout)
    if action == "start":
        return start_monitor(timeout=timeout)
    raise NodeOpsError(f"unknown monitor action: {action}")


def print_payload(payload):
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def build_parser():
    parser = argparse.ArgumentParser(description="Node-local SRv6 and UDP 6504 operations")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("clear-srv6", help="delete only exact encap seg6 routes from main and table 6004")
    monitor = subparsers.add_parser("monitor", help="inspect, stop, or start the UDP 6504 route monitor")
    monitor.add_argument("action", choices=("status", "stop", "start"))
    monitor.add_argument("--timeout", type=float, default=8.0)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == "clear-srv6":
            payload, rc = clear_srv6()
        else:
            payload, rc = monitor_operation(args.action, timeout=args.timeout)
    except (NodeOpsError, OSError, subprocess.SubprocessError) as exc:
        payload, rc = {"status": "error", "error": str(exc)}, 1
    print_payload(payload)
    return rc


if __name__ == "__main__":
    sys.exit(main())
