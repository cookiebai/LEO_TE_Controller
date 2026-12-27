"""Read the local FRR Level-1 LSDB and normalize the task-1 topology."""

import argparse
import ipaddress
import json
import re
import subprocess
import time
from pathlib import Path


COMMAND = ['vtysh', '-c', 'show isis database detail json']


def read_lsdb(timeout=20):
    result = subprocess.run(COMMAND, capture_output=True, text=True, timeout=timeout, check=True)
    return json.loads(result.stdout)


def node_identity(prefix):
    addr = ipaddress.IPv6Network(prefix)
    groups = [int(x, 16) for x in addr.network_address.exploded.split(':')]
    # configure_node66.py advertises fc00:<ring>:<node>::1/128.
    if (addr.prefixlen != 128 or groups[0] != 0xfc00 or groups[3:7] != [0]*4
            or groups[7] != 1 or not 1 <= groups[1] <= 99 or not 1 <= groups[2] <= 99):
        return None
    ring, node = groups[1:3]
    return f'L{ring:02d}{node:02d}', f'0000.{ring:04x}.{node:04x}', str(addr.network_address)


def lsp_overload(lsp):
    if any(mt.get('overloadBit') for mt in lsp.get('mt', []) if mt.get('mtid') == 2):
        return True
    parts = str(lsp.get('attPOl', '')).split('/')
    return len(parts) == 3 and parts[2] == '1'


def valid_satellite_system_id(value):
    parts = str(value).lower().split('.')
    if len(parts) != 3 or parts[0] != '0000':
        return False
    try:
        ring = int(parts[1], 16)
        node = int(parts[2], 16)
    except ValueError:
        return False
    return 1 <= ring <= 6 and 1 <= node <= 11


def parse_lsdb(raw, area='SRv6', level=1, expected_nodes=None, expected_links=None):
    document = raw.get('lsdb', raw)
    areas = document.get('areas', document.get('area'))
    if not isinstance(areas, list):
        raise ValueError('Expected FRR JSON with areas[]')
    selected = [v for item in areas if item.get('area', {}).get('name') == area
                for v in item.get('levels', []) if int(v['id']) == level]
    if len(selected) != 1:
        raise ValueError(f'Expected exactly one {area} Level-{level} LSDB, found {len(selected)}')

    groups = {}
    warnings = []
    for lsp in selected[0]['lsps']:
        if int(lsp.get('holdtime', 0)) <= 0:
            continue
        match = re.fullmatch(r'(.+)\.([0-9a-f]{2})-([0-9a-f]{2})', lsp['lsp']['id'], re.I)
        if not match:
            raise ValueError(f'Unsupported LSP ID: {lsp["lsp"]["id"]}')
        base, pseudonode, _ = match.groups()
        if pseudonode != '00':
            warnings.append(f'Unsupported non-point-to-point LSP: {lsp["lsp"]["id"]}')
            continue
        groups.setdefault(base.lower(), []).append(lsp)

    nodes, aliases, blocks = {}, {}, {}
    ignored_leaf_bases = set()
    ignored_leaf_lsps = {}
    ignored_leaf_own = False
    for base, lsps in groups.items():
        identities = set()
        prefixes = set()
        hostnames = set()
        overload = any(lsp_overload(v) for v in lsps)
        for lsp in lsps:
            if lsp.get('hostname'):
                hostnames.add(lsp['hostname'])
            for reach in lsp.get('ipv6Reach', []):
                if reach.get('down') or reach.get('external') or reach.get('mtName', 'ipv6-unicast') != 'ipv6-unicast':
                    continue
                prefixes.add(reach['prefix'])
                identity = node_identity(reach['prefix'])
                if identity:
                    identities.add(identity)
        if len(identities) != 1:
            # Method-B business sources are intentionally overload-bit leafs
            # and advertise no fc00:<ring 1..6>:<node 1..11>::1 satellite
            # loopback.  Ignore them silently so they cannot become topology
            # nodes or turn an otherwise clean satellite LSDB into warnings.
            if not identities and overload:
                ignored_leaf_bases.add(base)
                ignored_leaf_lsps[base] = lsps
                ignored_leaf_own = ignored_leaf_own or any(v['lsp'].get('ownLSP') or v['lsp'].get('own') == '*' for v in lsps)
                continue
            warnings.append(f'{base}: expected one configured node /128, found {len(identities)}')
            continue
        name, system_id, address = identities.pop()
        if name in nodes:
            raise ValueError(f'Duplicate node identity: {name}')
        nodes[name] = dict(id=name, system_id=system_id, loopback=address, advertised_prefixes=sorted(prefixes),
                           hostnames=sorted(hostnames), own=any(v['lsp'].get('ownLSP') or v['lsp'].get('own') == '*' for v in lsps),
                           overload=any(lsp_overload(v) for v in lsps))
        blocks[name] = lsps
        # FRR may print the dynamic hostname in LSP IDs but the numeric system ID in extReach.
        for alias in {base, system_id, name.lower(), *(v.lower() for v in hostnames)}:
            previous = aliases.setdefault(alias, name)
            if previous != name:
                raise ValueError(f'Conflicting LSDB identity: {alias}')

    if not nodes:
        raise ValueError('No identifiable live nodes in the selected LSDB')
    leaf_backrefs = set()
    for leaf_lsps in ignored_leaf_lsps.values():
        for lsp in leaf_lsps:
            for reach in lsp.get('extReach', []):
                target = aliases.get(str(reach.get('id', '')).lower().removesuffix('.00'))
                if target:
                    leaf_backrefs.add(target)
    links = {}
    for src, lsps in blocks.items():
        for lsp in lsps:
            for reach in lsp.get('extReach', []):
                if reach.get('mtName', 'ipv6-unicast') != 'ipv6-unicast':
                    continue
                neighbor = reach['id'].lower()
                dst = aliases.get(neighbor.removesuffix('.00'))
                if dst is None:
                    neighbor_base = neighbor.removesuffix('.00')
                    generated_leaf = neighbor_base.startswith('0002.')
                    non_satellite_leaf = not valid_satellite_system_id(neighbor_base) and src in leaf_backrefs
                    if (neighbor_base in ignored_leaf_bases or generated_leaf or non_satellite_leaf):
                        continue
                    warnings.append(f'{src}: unresolved adjacency {neighbor}')
                    continue
                metric = int(reach['metric'])
                if metric < 0:
                    raise ValueError(f'Negative IGP metric for {src}->{dst}')
                if dst == src or metric >= 16777215:
                    continue
                key = (src, dst)
                if key in links:
                    raise ValueError(f'Multiple adjacency advertisements for {src}->{dst}')
                links[key] = dict(src=src, dst=dst, igp_metric=metric)

    own = [n['id'] for n in nodes.values() if n['own']]
    if len(own) != 1 and not (len(own) == 0 and ignored_leaf_own):
        warnings.append(f'Expected exactly one local node, found {len(own)}')
    if expected_nodes is not None and len(nodes) != expected_nodes:
        warnings.append(f'Expected {expected_nodes} nodes, found {len(nodes)}')
    if expected_links is not None and len(links) != expected_links:
        warnings.append(f'Expected {expected_links} directed links, found {len(links)}')
    # Check that the advertised graph is connected in both directions, without adding reverse edges.
    def reachable(reverse=False):
        start = next(iter(nodes)); seen = {start}; pending = [start]
        adjacency = {n: [] for n in nodes}
        for src, dst in links:
            a, b = (dst, src) if reverse else (src, dst)
            adjacency[a].append(b)
        while pending:
            for other in adjacency[pending.pop()]:
                if other not in seen:
                    seen.add(other); pending.append(other)
        return len(seen) == len(nodes)

    connected = reachable() and reachable(True)
    if not connected:
        warnings.append('Advertised directed topology is not strongly connected')
    return dict(source='frr-isis-lsdb', area=area, level=level, read_at=time.time(),
                local_node=own[0] if len(own) == 1 else None, node_count=len(nodes),
                directed_link_count=len(links), expected_nodes=expected_nodes, expected_directed_links=expected_links,
                connected=connected, checks_passed=not warnings,
                complete=(not warnings and expected_nodes is not None and expected_links is not None),
                warnings=sorted(set(warnings)), ignored_leaf_count=len(ignored_leaf_bases),
                ignored_leaf_system_ids=sorted(ignored_leaf_bases), ignored_leaf_own=ignored_leaf_own,
                nodes=[nodes[k] for k in sorted(nodes)], links=[links[k] for k in sorted(links)])


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--area', default='SRv6')
    parser.add_argument('--level', type=int, choices=(1, 2), default=1)
    parser.add_argument('--expected-nodes', type=int)
    parser.add_argument('--expected-links', type=int, help='Expected number of directed links, if known')
    parser.add_argument('--input', type=Path, help='Read a saved FRR JSON snapshot instead of vtysh')
    parser.add_argument('--raw-output', type=Path, help='Optionally save the original FRR JSON')
    parser.add_argument('--output', type=Path, help='Optionally save the normalized topology')
    parser.add_argument('--strict', action='store_true', help='Return nonzero on incomplete topology')
    args = parser.parse_args()
    try:
        raw = json.loads(args.input.read_text()) if args.input else read_lsdb()
        if args.raw_output:
            write_json(args.raw_output, raw)
        result = parse_lsdb(raw, args.area, args.level, args.expected_nodes, args.expected_links)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        result = dict(source='frr-isis-lsdb', area=args.area, level=args.level, read_at=time.time(),
                      node_count=0, directed_link_count=0, local_node=None, nodes=[], links=[],
                      connected=False, complete=False, checks_passed=False, warnings=[str(exc)])
    if args.output:
        write_json(args.output, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.strict and result['warnings']:
        raise SystemExit(2)


if __name__ == '__main__':
    main()
