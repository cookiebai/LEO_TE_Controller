"""Independent topology evidence from the local interfaces of reporting nodes."""

import ipaddress
import math
import time
from collections import defaultdict

if __package__:
    from .lsdb_integrate import node_identity
else:
    from lsdb_integrate import node_identity


def local_interface_report(node, interface_rows, address_rows, expected_ports=()):
    """Collect actual IPv6 endpoint addresses without requiring FRR or LSDB."""
    expected = set(expected_ports)
    interfaces = {row['ifname']: row for row in interface_rows if 'ifname' in row}
    loopback = None
    ports = []
    for row in address_rows:
        iface = row.get('ifname')
        for addr in row.get('addr_info', []):
            if addr.get('family') != 'inet6' or addr.get('tentative') or addr.get('dadfailed'):
                continue
            try:
                address = ipaddress.IPv6Interface(f'{addr["local"]}/{addr["prefixlen"]}')
            except (ValueError, KeyError):
                continue
            if iface == 'lo':
                identity = node_identity(str(address))
                if identity and identity[0] == node:
                    loopback = identity[2]
                continue
            if iface == 'eth0' or not iface or expected and iface not in expected:
                continue
            # Current integration's business links use unique fc00 /64s.
            if address.network.prefixlen != 64 or address.ip not in ipaddress.IPv6Network('fc00::/16'):
                continue
            link = interfaces.get(iface, {})
            flags = link.get('flags', [])
            ports.append(dict(interface=iface, address=str(address.ip), prefix=str(address.network),
                              carrier='up' if 'UP' in flags and 'LOWER_UP' in flags else 'down',
                              ifindex=link.get('ifindex'), peer_ifindex=link.get('link_index')))
    return dict(node=node, loopback=loopback, interfaces=ports)


def reconstruct_topology(snapshots, max_age=5, now=None):
    now = time.time() if now is None else now
    nodes, subnets, warnings = {}, defaultdict(list), []
    for node, snapshot in snapshots.items():
        if not isinstance(snapshot, dict) or snapshot.get('node') != node:
            continue
        try:
            age = now-float(snapshot['timestamp'])
            if not math.isfinite(age) or not -5 <= age <= max_age:
                continue
            report = snapshot['local_topology']
            identity = node_identity(str(report['loopback'])+'/128')
            if report['node'] != node or not identity or identity[0] != node:
                raise ValueError('missing or mismatched live loopback')
        except (KeyError, TypeError, ValueError) as exc:
            warnings.append(f'{node}: independent topology unavailable ({exc})')
            continue
        nodes[node] = dict(id=node, system_id=identity[1], loopback=identity[2])
        for endpoint in report.get('interfaces', []) if isinstance(report.get('interfaces'), list) else []:
            if not isinstance(endpoint, dict) or endpoint.get('carrier') != 'up':
                continue
            try:
                prefix = ipaddress.IPv6Network(endpoint['prefix'])
                address = ipaddress.IPv6Address(endpoint['address'])
                if prefix.prefixlen != 64 or address not in prefix or not endpoint.get('interface'):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            subnets[str(prefix)].append(dict(endpoint, node=node))
    links, ambiguous = {}, set()
    for prefix, endpoints in subnets.items():
        # Require both reported endpoints; do not construct a grid from names.
        if len(endpoints) != 2 or endpoints[0]['node'] == endpoints[1]['node'] or endpoints[0]['address'] == endpoints[1]['address']:
            if len(endpoints) > 1:
                warnings.append(f'{prefix}: ambiguous endpoint reports')
            continue
        a, b = endpoints
        reciprocal = (a.get('ifindex') is not None and b.get('ifindex') is not None and
                      a.get('peer_ifindex') == b['ifindex'] and b.get('peer_ifindex') == a['ifindex'])
        for left, right in ((a,b),(b,a)):
            key = (left['node'], right['node'])
            if key in links:
                ambiguous.add(key)
            links[key] = dict(src=key[0], dst=key[1], local_iface=left['interface'],
                              peer_iface=right['interface'], prefix=prefix, igp_metric=None,
                              evidence='reciprocal-veth-and-subnet' if reciprocal else 'two-live-endpoints-same-subnet')
    for key in ambiguous:
        links.pop(key, None)
        warnings.append(f'{key[0]}->{key[1]}: multiple business links')
    return dict(source='node-interface-reports', read_at=now, node_count=len(nodes),
                directed_link_count=len(links), nodes=[nodes[n] for n in sorted(nodes)],
                links=[links[e] for e in sorted(links)], warnings=warnings,
                complete=False, checks_passed=bool(links) and not ambiguous)


def compare_and_select(primary, independent):
    """Prefer the live LSDB and retain independently confirmed differences."""
    primary = primary or {'nodes':[], 'links':[], 'warnings':[]}
    pnodes = {n['id'] for n in primary['nodes']}
    inodes = {n['id'] for n in independent['nodes']}
    p = {(e['src'],e['dst']):e for e in primary['links']}
    i = {(e['src'],e['dst']):e for e in independent['links']}
    report = dict(primary_nodes=len(pnodes), independent_nodes=len(inodes),
                  primary_links=len(p), independent_links=len(i), matching_links=len(p.keys() & i.keys()),
                  lsdb_only_nodes=sorted(pnodes-inodes), independent_only_nodes=sorted(inodes-pnodes),
                  lsdb_only_links=sorted(p.keys()-i.keys()), independent_only_links=sorted(i.keys()-p.keys()),
                  independent_warnings=independent['warnings'])
    # A complete LSDB remains authoritative. If unavailable or visibly partial,
    # use independently observed links when that view provides more coverage.
    if (not pnodes and inodes) or (i and (not p or not primary.get('checks_passed') and len(i) >= len(p) or len(p.keys()-i.keys())==0 and len(i)>len(p))):
        selected = independent
    else:
        selected = primary
    selected = dict(selected)
    # For common links, keep the LSDB's metric and the observed source interface.
    selected['links'] = [dict(e, **{k:i[(e['src'],e['dst'])][k] for k in ('local_iface','peer_iface','evidence')})
                         if (e['src'],e['dst']) in i else dict(e) for e in selected['links']]
    report['selected_source'] = selected.get('source', 'unavailable')
    report['verified_link_count'] = len(p.keys() & i.keys())
    return selected, report
