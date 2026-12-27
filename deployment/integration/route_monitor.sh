#!/usr/bin/env bash
# Receive leo-policy-v1 UDP requests, install the local source route, and reply.
set -Eeuo pipefail

CFG=${CFG:-/cfg.sh}
PORT=6504
LOG=${LOG:-/var/log/leo-policy-udp-receiver.log}
NAME=
RING=
NODE=
LOOPBACK=
LOCATOR_PREFIX=

mkdir -p "$(dirname "$LOG")" || exit 1
touch "$LOG" || exit 1
exec >>"$LOG" 2>&1

timestamp() { date '+%Y-%m-%d %H:%M:%S,%3N'; }
log() { printf '%s %s\n' "$(timestamp)" "$*"; }
quote_cmd() { local output; printf -v output '%q ' "$@"; printf '%s' "${output% }"; }

on_error() {
  local status=$1 line=$2 command=$3
  log "ERR status=$status line=$line command=$command"
}
on_exit() {
  local status=$?
  log "EXIT status=$status node=${NAME:-unknown} pid=$$"
}
trap 'on_error "$?" "$LINENO" "$BASH_COMMAND"' ERR
trap on_exit EXIT

fail() { log "FATAL $*"; exit 1; }

[[ -r "$CFG" ]] || fail "cannot read cfg file: $CFG"
command -v ip >/dev/null 2>&1 || fail "ip command is missing"
command -v python3 >/dev/null 2>&1 || fail "python3 is required for UDP receive and JSON parsing"

# Match the name field in either pretty-printed or compact cfg JSON.
while IFS= read -r line || [[ -n ${line:-} ]]; do
  if [[ "$line" =~ \"name\"[[:space:]]*:[[:space:]]*\"([^\"]*)\" ]]; then
    NAME=${BASH_REMATCH[1]}
    break
  fi
done < "$CFG"
[[ "$NAME" =~ ^L([0-9]{2})([0-9]{2})$ ]] || fail "invalid cfg name: '${NAME:-}'"
RING=$((10#${BASH_REMATCH[1]}))
NODE=$((10#${BASH_REMATCH[2]}))
((RING >= 1 && RING <= 6 && NODE >= 1 && NODE <= 11)) || fail "node out of range: $NAME"

printf -v ring_hex '%04x' "$RING"
printf -v node_hex '%04x' "$NODE"
LOOPBACK="fc00:${ring_hex}:${node_hex}::1"
LOCATOR_PREFIX="fc00:${ring_hex}:${node_hex}::/48"

log "START node=$NAME loopback=$LOOPBACK port=$PORT pid=$$ ppid=$PPID"

run_logged() {
  local output rc=0 line
  log "RUN $(quote_cmd "$@")"
  if output=$("$@" 2>&1); then rc=0; else rc=$?; fi
  while IFS= read -r line; do [[ -n "$line" ]] && log "OUT $line"; done <<< "$output"
  log "EXIT $rc"
  return "$rc"
}

# SRv6 End processing is controlled per interface on Linux. Enable it on every
# ingress interface present in this container; edge nodes may lack some links.
run_logged sysctl -w net.ipv6.conf.all.seg6_enabled=1 || fail "cannot enable global seg6"
run_logged sysctl -w net.ipv6.conf.default.seg6_enabled=1 || fail "cannot enable default seg6"
run_logged sysctl -w net.ipv6.conf.all.forwarding=1 || fail "cannot enable IPv6 forwarding"
for iface in eth1 eth2 eth3 eth4; do
  if [[ ! -e "/sys/class/net/$iface" ]]; then
    log "SKIP missing interface=$iface; no link exists in this container"
    continue
  fi
  run_logged sysctl -w "net.ipv6.conf.${iface}.seg6_enabled=1" || fail "cannot enable seg6 on $iface"
done

end_route=(ip -6 route replace "$LOCATOR_PREFIX" encap seg6local action End dev lo)
if run_logged "${end_route[@]}"; then
  log "END_ROUTE_ADDED node=$NAME prefix=$LOCATOR_PREFIX"
else
  route_state=$(ip -6 route show exact "$LOCATOR_PREFIX" 2>&1 || true)
  if [[ "$route_state" == *"encap seg6local action End"* && "$route_state" == *"dev lo"* ]]; then
    log "END_ROUTE_ALREADY_PRESENT node=$NAME prefix=$LOCATOR_PREFIX"
  else
    log "OUT $route_state"
    fail "could not add the local End behavior for $LOCATOR_PREFIX"
  fi
fi

log "READY node=$NAME; starting UDP receiver (the shell hands off to Python stdlib socket/json worker)"
exec python3 - "$NAME" "$LOOPBACK" "$PORT" <<'PY'
import hashlib
import ipaddress
import json
import math
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time

VERSION = "leo-policy-v1"
LIMIT = 1200
RINGS = 6
NODES_PER_RING = 11
node, local_address, port_text = sys.argv[1:]
port = int(port_text)
node_re = re.compile(r"L([0-9]{2})([0-9]{2})\Z")
business_re = re.compile(r"leo_te_[A-Za-z0-9_-]{1,80}\Z")
batch_re = re.compile(r"[0-9a-f]{32}\Z")


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S") + " " + message, flush=True)


stopping = False


def stop_receiver(signum, _frame):
    global stopping
    stopping = True
    log(f"SIGNAL signal={signum} node={node}")


def node_parts(value):
    match = node_re.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError("node name must be LXXYY")
    ring, number = map(int, match.groups())
    if not 1 <= ring <= RINGS or not 1 <= number <= NODES_PER_RING:
        raise ValueError("node name outside the 6x11 topology")
    return ring, number


def node_address(value):
    ring, number = node_parts(value)
    return ipaddress.IPv6Address(f"fc00:{ring:04x}:{number:04x}::1")


def split_env(name, default):
    raw = os.environ.get(name)
    if raw is None:
        raw = default
    return [item.strip() for item in raw.split(",") if item.strip()]


def valid_ground_name(value):
    return (re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", value or "") is not None and
            node_re.fullmatch(value or "") is None)


# Ground controllers are not satellites and therefore cannot use the LXXYY
# identity proof above.  The default exact address is the local reference
# deployment.  The default fc00:100::/32 prefix is the dedicated leaf-access
# range used by the field harness; sites pinning one ground address can clear
# GROUND_SENDER_PREFIX, while sites with another address can set
# GROUND_SENDER_IP or both variables explicitly.
GROUND_SENDER_NAME = os.environ.get("GROUND_SENDER_NAME", "GROUND_CTRL").strip()
if not valid_ground_name(GROUND_SENDER_NAME):
    raise ValueError("GROUND_SENDER_NAME must be a non-satellite endpoint token")
try:
    GROUND_SENDER_IPS = {ipaddress.IPv6Address(item)
                         for item in split_env("GROUND_SENDER_IP", "fc00:100:63::2")}
    GROUND_SENDER_PREFIXES = tuple(ipaddress.IPv6Network(item, strict=False)
                                   for item in split_env("GROUND_SENDER_PREFIX", "fc00:100::/32"))
except ValueError as exc:
    raise ValueError(f"invalid ground sender address whitelist: {exc}") from exc
for address in GROUND_SENDER_IPS:
    if address.is_multicast or address.is_unspecified or address.is_loopback or address.is_link_local:
        raise ValueError("GROUND_SENDER_IP must be a routable unicast IPv6 address")
for network in GROUND_SENDER_PREFIXES:
    if network.is_multicast or network.is_loopback or network.is_link_local or network.is_unspecified:
        raise ValueError("GROUND_SENDER_PREFIX must be a routable unicast IPv6 prefix")


def ground_source_allowed(sender, peer_address):
    try:
        source = ipaddress.IPv6Address(peer_address)
    except ValueError:
        return False
    if not (source in GROUND_SENDER_IPS or any(source in network for network in GROUND_SENDER_PREFIXES)):
        return False
    if sender == GROUND_SENDER_NAME:
        return True
    try:
        claimed = ipaddress.IPv6Address(sender)
    except ValueError:
        return False
    return claimed == source


def adjacent(a, b):
    ar, an = node_parts(a)
    br, bn = node_parts(b)
    if ar == br:
        return bn in (((an) % NODES_PER_RING) + 1, ((an + 9) % NODES_PER_RING) + 1)
    return an == bn and abs(ar - br) == 1


def first_hop_device(src, first):
    sr, sn = node_parts(src)
    fr, fn = node_parts(first)
    if sr == fr:
        if fn == (sn % NODES_PER_RING) + 1:
            return "eth1"
        if fn == (sn + 9) % NODES_PER_RING + 1:
            return "eth2"
    if sn == fn:
        if fr == sr - 1:
            return "eth3"
        if fr == sr + 1:
            return "eth4"
    raise ValueError("first via node is not adjacent to the source")


def validate(request, peer):
    if not isinstance(request, dict):
        raise ValueError("request must be a JSON object")
    if request.get("version") != VERSION or request.get("type") != "install":
        raise ValueError("unsupported version or request type")
    sender = request.get("sender")
    if not isinstance(sender, str) or not sender:
        raise ValueError("invalid sender identity")
    if node_re.fullmatch(sender):
        # Preserve the original satellite rule byte-for-byte in effect: the
        # sender must be a different LXXYY node and its claimed identity must
        # exactly equal the packet source loopback.
        if sender == node:
            raise ValueError("invalid sender identity")
        if node_address(sender) != ipaddress.IPv6Address(peer[0]):
            raise ValueError("sender identity does not match packet source address")
    elif not ground_source_allowed(sender, peer[0]):
        raise ValueError("sender identity does not match an allowed ground source")
    if request.get("node") != node:
        raise ValueError("request is not addressed to this node")
    run_id = request.get("run_id")
    if not isinstance(run_id, str) or not run_id or len(run_id) > 128:
        raise ValueError("invalid run_id")
    batch = request.get("batch")
    if not isinstance(batch, str) or not batch_re.fullmatch(batch):
        raise ValueError("batch must be 32 lowercase hexadecimal characters")
    part = request.get("part")
    if type(part) is not int or part < 0:
        raise ValueError("part must be a nonnegative integer")
    expiry = request.get("expires_at")
    if (isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or
            not math.isfinite(expiry) or expiry <= time.time()):
        raise ValueError("request is expired or has invalid expires_at")
    if not isinstance(request.get("segments"), dict):
        raise ValueError("segments must be an object")
    policies = request.get("policies")
    if not isinstance(policies, list) or len(policies) != 1:
        raise ValueError("UDP request must contain exactly one policy")
    policy = policies[0]
    if not isinstance(policy, dict):
        raise ValueError("policy must be an object")
    biz = policy.get("biz_id")
    src, dst = policy.get("src"), policy.get("dst")
    if not isinstance(biz, str) or not business_re.fullmatch(biz):
        raise ValueError("invalid biz_id")
    if policy.get("mode") != "end":
        raise ValueError("mode must be end")
    if type(policy.get("priority")) is not int:
        raise ValueError("priority must be an integer")
    if src != node or request.get("node") != src:
        raise ValueError("policy src and request node must both be this node")
    node_parts(src)
    node_parts(dst)
    if dst == src:
        raise ValueError("route destination must differ from source")
    via = policy.get("via")
    if (not isinstance(via, list) or not via or len(via) > 66 or
            any(not isinstance(item, str) for item in via)):
        raise ValueError("via must be a nonempty node list")
    if via[-1] != dst:
        raise ValueError("via must end with dst")
    path = [src] + via
    if len(set(path)) != len(path):
        raise ValueError("route path contains a repeated node")
    for left, right in zip(path, path[1:]):
        if not adjacent(left, right):
            raise ValueError(f"nonadjacent path hop: {left}->{right}")
    device = first_hop_device(src, via[0])
    return {
        "sender": sender,
        "run_id": run_id,
        "node": node,
        "batch": batch,
        "part": part,
        "expires_at": expiry,
        "biz_id": biz,
        "dst": dst,
        "via": via,
        "device": device,
    }


def route_command(policy):
    dr, dn = node_parts(policy["dst"])
    destination = f"fc00:{dr:04x}:{dn:04x}::1/128"
    segments = ",".join(str(node_address(item)) for item in policy["via"])
    return ["ip", "-6", "route", "replace", destination, "encap", "seg6",
            "mode", "encap", "segs", segments, "dev", policy["device"]]


def make_receipt(policy, installed, error=None):
    result = {
        "version": VERSION,
        "type": "receipt",
        "run_id": policy["run_id"],
        "node": policy["node"],
        "batch": policy["batch"],
        "part": policy["part"],
        "installed": [policy["biz_id"]] if installed else [],
        "failed": [] if installed else [{"biz_id": policy["biz_id"], "error": error}],
    }
    return json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
sock.bind((local_address, port))
sock.settimeout(1.0)
signal.signal(signal.SIGTERM, stop_receiver)
signal.signal(signal.SIGINT, stop_receiver)
log(f"LISTEN node={node} address={local_address} port={port} transport=udp")
log("GROUND_SENDER name={} exact={} prefixes={}".format(
    GROUND_SENDER_NAME,
    ",".join(str(item) for item in sorted(GROUND_SENDER_IPS)) or "none",
    ",".join(str(item) for item in GROUND_SENDER_PREFIXES) or "none"))
receipts = {}
while not stopping:
    try:
        data, peer = sock.recvfrom(LIMIT + 1)
    except socket.timeout:
        continue
    peer_text = f"[{peer[0]}]:{peer[1]}"
    if len(data) > LIMIT:
        log(f"DROP oversized datagram bytes={len(data)} peer={peer_text}")
        continue
    digest = hashlib.sha256(data).digest()
    request = None
    try:
        request = json.loads(data.decode("utf-8"))
        policy = validate(request, peer)
        cache_key = (policy["batch"], policy["part"])
        if cache_key in receipts:
            previous_digest, previous_receipt = receipts[cache_key]
            if previous_digest != digest:
                raise ValueError("batch/part reused with different content")
            sock.sendto(previous_receipt, peer)
            log(f"DUPLICATE batch={policy['batch']} part={policy['part']} receipt=replayed")
            continue
        command = route_command(policy)
        log("REQUEST " + json.dumps({key: policy[key] for key in
            ("sender", "node", "biz_id", "dst", "via", "device", "run_id", "batch", "part")},
            separators=(",", ":"), ensure_ascii=False))
        log("RUN " + shlex.join(command))
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=15)
            for line in result.stdout.splitlines():
                log("OUT " + line)
            for line in result.stderr.splitlines():
                log("ERR_OUT " + line)
            log(f"EXIT {result.returncode}")
            installed = result.returncode == 0
            error = None if installed else f"ip route command failed (status={result.returncode})"
        except (OSError, subprocess.TimeoutExpired) as exc:
            installed = False
            error = str(exc)[:160]
            log("ERROR route command: " + error)
        receipt = make_receipt(policy, installed, error)
        receipts[cache_key] = (digest, receipt)
        if len(receipts) > 4096:
            receipts.pop(next(iter(receipts)))
        sock.sendto(receipt, peer)
        log(f"APPLIED biz_id={policy['biz_id']} result={'installed' if installed else 'failed'} receipt_bytes={len(receipt)}")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
        log(f"DROP invalid_request peer={peer_text} reason={exc}")
sock.close()
log(f"STOP node={node}")
PY
