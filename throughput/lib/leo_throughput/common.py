"""Shared helpers for the dependency-free LEO TE throughput toolkit."""

import json
import math
import os
import re
import socket
import tempfile
import time
from pathlib import Path

FORMAT_VERSION = "leo-throughput-sample-v1"
DEFAULT_REDIS_PREFIX = "leo:throughput"


def wait_until(timestamp):
    while True:
        remaining = timestamp - time.time()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.02))


def wait_for_start(start_at=None, start_file=None):
    if start_file:
        path = Path(start_file)
        while True:
            try:
                return float(path.read_text(encoding="utf-8").strip())
            except (FileNotFoundError, ValueError):
                time.sleep(0.02)
    if start_at is None:
        raise ValueError("either start_at or start_file is required")
    return float(start_at)


def atomic_write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix="." + path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_json(path, payload):
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def release_start_file(path, start_at):
    atomic_write_text(path, f"{float(start_at):.6f}\n")


def sanitize_run_id(value):
    value = str(value or time.strftime("run-%Y%m%dT%H%M%SZ", time.gmtime()))
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", value):
        raise ValueError("run id may contain only letters, digits, dot, underscore and dash")
    return value


def metadata(flow_id=None, node_name=None, run_id=None):
    result = {}
    if flow_id is not None:
        result["flow_id"] = str(flow_id)
    if node_name is not None:
        result["node"] = str(node_name)
    if run_id is not None:
        result["run_id"] = sanitize_run_id(run_id)
    return result


def make_window(index, start, end, byte_count, packets=None, mbps=None, seconds=None):
    seconds = float(seconds if seconds is not None else end - start)
    if seconds <= 0:
        raise ValueError("window length must be positive")
    if mbps is None:
        mbps = float(byte_count) * 8.0 / seconds / 1_000_000.0
    window = {
        "index": int(index),
        "start": float(start),
        "end": float(end),
        "seconds": seconds,
        "bytes": int(byte_count),
        "mbps": float(mbps),
    }
    if packets is not None:
        window["packets"] = int(packets)
    return window


def result_envelope(
    *,
    measurement_role,
    measurement_type,
    start_at,
    duration,
    windows,
    flow_id=None,
    node_name=None,
    run_id=None,
    extra=None,
):
    result = {
        "format": FORMAT_VERSION,
        "measurement_role": measurement_role,
        "measurement_type": measurement_type,
        "start_at": float(start_at),
        "duration": int(duration),
        "windows": windows,
        "total_bytes": sum(int(w.get("bytes", 0)) for w in windows),
    }
    result.update(metadata(flow_id, node_name, run_id))
    if extra:
        result.update(extra)
    return result


def infer_address_family(address):
    text = str(address).split("%", 1)[0]
    if ":" in text:
        return "ipv6"
    if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", text):
        return "ipv4"
    infos = socket.getaddrinfo(text, None, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    for family, *_ in infos:
        if family == socket.AF_INET6:
            return "ipv6"
        if family == socket.AF_INET:
            return "ipv4"
    raise ValueError(f"cannot resolve address family for {address!r}")


def normalize_family(family):
    value = str(family or "auto").lower()
    aliases = {"4": "ipv4", "inet": "ipv4", "ipv4": "ipv4", "6": "ipv6", "inet6": "ipv6", "ipv6": "ipv6", "auto": "auto", "dual": "auto"}
    if value not in aliases:
        raise ValueError("family must be auto, ipv4 or ipv6")
    return aliases[value]


def add_redis_arguments(parser):
    parser.add_argument("--redis-url", help="optional redis://[:password@]host:6380/db URL; TE_THROUGHPUT_REDIS_URL is also honored")
    parser.add_argument("--redis-key", help="Redis key for this evidence; default leo:throughput:<run-id>:raw or leo:throughput:raw")
    parser.add_argument("--redis-mode", choices=("rpush", "set"), default="rpush", help="append evidence to a list or overwrite one string key")
    parser.add_argument("--redis-maxlen", type=int, default=10000, help="maximum retained list entries when --redis-mode=rpush")


def redis_settings(args, run_id=None):
    url = getattr(args, "redis_url", None) or os.environ.get("TE_THROUGHPUT_REDIS_URL")
    key = getattr(args, "redis_key", None) or os.environ.get("TE_THROUGHPUT_REDIS_KEY")
    if run_id and not key:
        key = f"{DEFAULT_REDIS_PREFIX}:{run_id}:raw"
    elif not key:
        key = f"{DEFAULT_REDIS_PREFIX}:raw"
    return url, key, getattr(args, "redis_mode", "rpush"), getattr(args, "redis_maxlen", 10000)


def attach_redis_write(result, args, run_id=None):
    url, key, mode, maxlen = redis_settings(args, run_id)
    if not url:
        return result
    from .redis_client import RedisError, safe_redis_url, write_json

    try:
        write_json(url, key, result, mode=mode, maxlen=maxlen)
        result["redis"] = {"ok": True, "url": safe_redis_url(url), "key": key, "mode": mode}
    except (RedisError, OSError, ValueError) as exc:
        result["redis"] = {"ok": False, "url": safe_redis_url(url), "key": key, "mode": mode, "error": str(exc)}
    return result


def write_final_result(result, output, args=None, run_id=None):
    clock = os.environ.get('TE_THROUGHPUT_CLOCK_SYNC')
    if clock:
        from .clock_sync import to_shared_time
        result = to_shared_time(result, json.loads(clock))
    if args is not None:
        result = attach_redis_write(result, args, run_id=run_id)
    atomic_json(output, result)
    return result


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def positive_float(value, name):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be positive")
    return number
