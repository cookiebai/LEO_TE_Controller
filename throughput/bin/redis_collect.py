#!/usr/bin/env python3
"""Collect raw throughput evidence objects appended to the optional queue Redis list."""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from leo_throughput.common import atomic_json  # noqa: E402
from leo_throughput.redis_client import RedisError, read_json_list, safe_redis_url  # noqa: E402


def clean_token(value, default):
    value = str(value or default)
    value = re.sub(r"[^A-Za-z0-9_.-]+", "_", value)
    return value[:96] or default


def run(args):
    items = read_json_list(args.redis_url, args.key, timeout=args.timeout)
    root = Path(args.output_dir)
    root.mkdir(parents=True, exist_ok=True)
    written = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        flow = clean_token(item.get("flow_id"), "flow")
        node = clean_token(item.get("node"), "node")
        role = clean_token(item.get("measurement_role"), "evidence")
        kind = clean_token(item.get("measurement_type"), "unknown")
        target_dir = root / node
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"{flow}.{role}.{kind}.{index}.json"
        atomic_json(target, item)
        written.append({"index": index, "path": str(target), "flow_id": item.get("flow_id"), "node": item.get("node"), "role": item.get("measurement_role")})
    manifest = {"status": "ok", "redis_url": safe_redis_url(args.redis_url), "key": args.key, "entries": len(items), "evidence_written": len(written), "files": written}
    atomic_json(root / "collect-manifest.json", manifest)
    print(json.dumps({"status": "ok", "entries": len(items), "evidence_written": len(written), "output_dir": str(root)}, separators=(",", ":")))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-url", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--timeout", type=float, default=5.0)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        run(args)
    except (RedisError, OSError, ValueError) as exc:
        print(f"redis_collect: error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
