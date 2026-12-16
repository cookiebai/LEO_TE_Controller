"""Endpoint and node-map helpers shared by the throughput agent and route checker."""

import json
import math
from pathlib import Path


def load_node_map(path):
    if not path:
        return {}
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("nodes"), dict):
        raw = raw["nodes"]
    if not isinstance(raw, dict):
        raise ValueError("node map must be a JSON object or an object containing a nodes object")
    return raw


def lookup_node_address(node_map, node, *, family="auto", address_type="loopback"):
    """Return an address for node from a flexible map, or None.

    Accepted entries are either a plain string or an object with keys such as
    loopback, ipv6, ipv4, end_sid, address/ip.  The end_sid choice is only used
    when explicitly requested; loopback remains the default because data-plane
    probes normally test reachability of the node rather than a service SID.
    """
    entry = node_map.get(node)
    if entry is None:
        return None
    if isinstance(entry, str):
        return entry
    if not isinstance(entry, dict):
        return None
    if address_type == "end_sid":
        keys = ("end_sid", "end-sid", "sid")
    elif family == "ipv4" or address_type == "ipv4":
        keys = ("ipv4", "loopback_ipv4", "loopback4", "address_ipv4", "ip", "address")
    elif family == "ipv6" or address_type == "ipv6":
        keys = ("ipv6", "loopback_ipv6", "loopback6", "loopback", "address_ipv6", "ip", "address")
    else:
        keys = ("loopback", "ipv6", "loopback_ipv6", "loopback6", "ipv4", "loopback_ipv4", "loopback4", "ip", "address")
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def demand_rate_kbps(demand):
    # The controller's demand field is authoritative. Legacy aliases must
    # never override the bandwidth used by the optimization algorithm.
    value = demand.get('demand')
    if value is None or isinstance(value,bool):
        raise ValueError(f"demand {demand.get('id', '<unknown>')} requires demand in kbit/s")
    try:
        rate=float(value)
    except (ValueError,TypeError) as exc:
        raise ValueError('Invalid demand in kbit/s') from exc
    if not math.isfinite(rate) or rate<1e-9:
        raise ValueError('Demand must be finite and positive')
    return rate


def measurement_mode(demand):
    value = str(
        demand.get("measurement")
        or demand.get("rx_measurement")
        or demand.get("mode")
        or "auto"
    ).lower()
    aliases = {"probe": "probe", "udp": "probe", "udp-probe": "probe", "iperf": "iperf3", "iperf3": "iperf3", "iface": "iface", "interface": "iface", "nic": "iface", "auto": "auto"}
    if value not in aliases:
        raise ValueError(f"unsupported measurement mode {value!r}")
    mode = aliases[value]
    if mode == "auto":
        mode = "iface" if demand.get("rx_iface") else "probe"
    return mode
