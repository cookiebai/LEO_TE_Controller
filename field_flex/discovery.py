from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import re
import time
import os

import networkx as nx

from .common import call, inside, jinside, put, short


def levels(document):
    """Inspect any explicitly supplied FRR Level-1/Level-2 arrays, without changing them."""
    result = []
    def visit(value):
        if isinstance(value, dict):
            if isinstance(value.get('levels'), list):
                result.extend(v for v in value['levels'] if isinstance(v, dict))
                return
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(document)
    return result


def snapshot(node, full=False):
    data = dict(node)
    data['interfaces'] = jinside(node, ['ip', '-j', 'addr', 'show'], [])
    if not data['interfaces'] and node.get('backend', 'docker') == 'docker':
        try:
            image = os.environ.get('FLEX_TOOL_IMAGE', 'leo-te-flex-controller:20261118')
            text = call(['docker', 'run', '--rm', '--network', 'container:'+node['container_id'],
                         '--entrypoint', 'ip', image, '-j', 'addr', 'show'])
            data['interfaces'] = json.loads(text)
            data['address_reader'] = 'temporary shared-netns tool container'
        except Exception:
            pass
    if not data['interfaces']:
        raise ValueError('No readable interfaces (ip -j addr show)')
    data['config'] = jinside(node, ['cat', '/cfg.sh'], {}, original=True)
    data['document'] = jinside(node, ['cat', '/lsdb.json'], {}, original=True)
    for key in ('config', 'document'):
        if not isinstance(data[key], dict):
            data[key+'_unparsed'] = data[key]
            data[key] = {}
    data['frr_json'] = jinside(node, ['vtysh', '-c', 'show isis database detail json'], {}, timeout=8, original=True)
    data['routes6'] = jinside(node, ['ip', '-j', '-6', 'route', 'show', 'table', 'all'], [])
    data['routes4'] = jinside(node, ['ip', '-j', '-4', 'route', 'show', 'table', 'all'], [])
    data['logical_name'] = data['config'].get('name') or data['document'].get('self') or node['key']
    data['levels_seen'] = sorted({str(v.get('id')) for v in levels(data['frr_json'] or data['document'])})
    data['addresses'] = []
    for interface in data['interfaces']:
        for address in interface.get('addr_info', []):
            try:
                ip = ipaddress.ip_address(address['local'])
                if ip.is_multicast or ip.is_unspecified or ip.is_link_local:
                    continue
                flags = address.get('flags', [])
                if 'tentative' in flags or 'dadfailed' in flags:
                    continue
                data['addresses'].append(dict(ip=str(ip), family=ip.version,
                    interface=interface['ifname'].split('@')[0], prefixlen=address['prefixlen'],
                    loopback=ip.is_loopback))
            except (ValueError, KeyError):
                continue
    data['addresses'].sort(key=lambda a: (a['loopback'], a['family'] != 6,
        a['interface'] != 'lo', a['interface'] == 'eth0', a['ip']))
    data['netns_inode'] = inside(node, ['stat', '-Lc', '%i', '/proc/self/ns/net']).strip()
    data['sampled_at'] = time.time()
    if full:
        commands = {
            'running-config': ['vtysh', '-c', 'show running-config'],
            'neighbors': ['vtysh', '-c', 'show isis neighbor'],
            'qdisc-json': ['tc', '-j', '-s', 'qdisc', 'show'],
            'qdisc-text': ['tc', '-s', 'qdisc', 'show'],
            'processes': ['ps', '-ef'],
            'helper-processes': ['ps', '-ef'],
            'udp-sockets': ['ss', '-H', '-lunp'],
            'path-commands': ['sh', '-c', 'for f in /path.cmd/*.json; do [ -f "$f" ] || continue; echo "$f"; cat "$f"; echo; done'],
        }
        raw = {}
        for label, command in commands.items():
            try:
                r = inside(node, command, check=False, timeout=10, original=label in ('running-config', 'neighbors', 'processes', 'path-commands'))
                raw[label] = dict(returncode=r.returncode, stdout=r.stdout, stderr=r.stderr)
            except Exception as exc:
                raw[label] = dict(error=str(exc))
        for filename in ['/node66-frr-setup.log', '/node66-frr-start.log', '/auto-debug.log',
                         '/path-tuner.status', '/etc/frr/frr.conf', '/etc/frr/daemons',
                         '/var/log/frr/frr.log', '/var/log/frr/auto66-lite.log', '/auto66.state']:
            try:
                r = inside(node, ['tail', '-c', '131072', filename], check=False, timeout=8, original=True)
                raw[filename] = dict(returncode=r.returncode, stdout=r.stdout, stderr=r.stderr)
            except Exception as exc:
                raw[filename] = dict(error=str(exc))
        data['raw'] = raw
    return data


def scan(names=None, prefix=None, local=False, full=False, preset=None):
    absent = []
    if preset is not None:
        candidates = preset
    elif local:
        candidates = [dict(key='self', container='self', backend='local')]
    else:
        entries = [json.loads(line) for line in call(['docker', 'ps', '--format', '{{json .}}']).splitlines()]
        if names:
            missing = set(names) - {v['Names'] for v in entries}
            if missing:
                absent = [dict(node=name, reason='requested container is not running; other selected nodes remain usable')
                          for name in sorted(missing)]
        candidates = []
        for row in entries:
            name = row['Names']
            if names and name not in names or prefix and not name.startswith(prefix):
                continue
            info = json.loads(call(['docker', 'inspect', name]))[0]
            candidates.append(dict(key=name, container=name, container_id=info['Id'], backend='docker',
                                   tool_owner=(info['Config'].get('Labels') or {}).get('leo-flex.owner')))
    def inspect(node):
        try:
            if not names and preset is None and not local:
                if node.get('tool_owner'):
                    return None, dict(node=node['key'], reason='owned network-tool helper')
                marker = inside(node, ['cat', '/run/leo-te-role'], check=False, timeout=4)
                if marker.returncode == 0 and marker.stdout.strip() == 'control':
                    # The full image also serves as a node image. A platform can
                    # bypass its entrypoint and leave an inherited marker behind.
                    # A real active non-loopback interface takes precedence.
                    interfaces = jinside(node, ['ip', '-j', 'addr', 'show'], [])
                    business = any(v['ifname'] != 'lo' and any(a.get('scope') == 'global' for a in v.get('addr_info', []))
                                   for v in interfaces)
                    if not business:
                        return None, dict(node=node['key'], reason='controller role without business interfaces')
            data = snapshot(node, full)
            return data, None
        except Exception as exc:
            return None, dict(node=node['key'], reason=str(exc))
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(inspect, candidates))
    nodes = {data['key']: data for data, error in results if data}
    report = dict(time=time.time(), nodes=nodes, excluded=absent+[error for _, error in results if error],
                  identity='actual container; logical labels need not be unique')
    put('discovery.json', report)
    for data in nodes.values():
        ips = ','.join(a['ip'] for a in data['addresses'][:4])
        print(f'{data["key"]}: label={data["logical_name"]} addresses={ips} '
              f'ISIS={data["levels_seen"] or "unavailable"} LSDB={bool(data["document"])}')
    for row in report['excluded']:
        print('EXCLUDED', row['node'], row['reason'])
    if not nodes:
        raise ValueError('No readable node; use explicit --nodes, or select --local for this container')
    return nodes


def route_get(node, address, udp_port=None, json_mode=True, source_port=0, source=None):
    family = ipaddress.ip_address(address).version
    args = ['ip'] + (['-j'] if json_mode else []) + [f'-{family}', 'route', 'get', address]
    if source:
        args += ['from', source]
    if udp_port is not None:
        args += ['ipproto', '17', 'sport', str(source_port), 'dport', str(udp_port)]
    if json_mode:
        result = json.loads(inside(node, args))
        if not result or result[0].get('type') in ('unreachable', 'blackhole', 'prohibit'):
            raise ValueError(f'No usable route to {address}')
        return result[0]
    return inside(node, args)


def ping(node, address, count=1, source=None):
    family = ipaddress.ip_address(address).version
    args = ['ping', f'-{family}', '-c', str(count), '-W', '2']
    if source:
        args += ['-I', source]
    r = inside(node, args+[address], check=False, timeout=2*count+4)
    return dict(source=node['key'], destination=address, passed=r.returncode == 0,
                stdout=r.stdout, stderr=r.stderr)


def choose(nodes, source=None, destination=None, src_ip=None, dst_ip=None):
    names = list(nodes)
    if source and source not in nodes or destination and destination not in nodes:
        raise ValueError('Use actual container names from scan for --src / --dst')
    if source and destination:
        pairs = [(source, destination)]
    elif len(names) == 1:
        pairs = [(names[0], names[0])]
    else:
        eligible = [name for name in names if any(not a['loopback'] for a in nodes[name]['addresses'])]
        eligible.sort(key=lambda key: -sum(not a['loopback'] and a['interface'] != 'lo' for a in nodes[key]['addresses']))
        sources = [source] if source else eligible[:4]
        pairs = [(src, name) for src in sources for name in eligible if name != src][:24]
    attempts = []
    started = time.time()
    owners = {}
    for key, node in nodes.items():
        for address in node['addresses']:
            if not address['loopback']:
                owners.setdefault(address['ip'], set()).add(key)
    for src, dst in pairs:
        if time.time()-started > 45:
            attempts.append(dict(reason='automatic probe budget exhausted; explicit endpoints remain available'))
            break
        if src != dst and nodes[src]['netns_inode'] == nodes[dst]['netns_inode']:
            attempts.append(dict(src=src, dst=dst, reason='same actual network namespace, not a cross-node pair'))
            continue
        aa = [a for a in nodes[src]['addresses'] if not a['loopback'] or src == dst]
        bb = [a for a in nodes[dst]['addresses'] if not a['loopback'] or src == dst]
        if src != dst:
            aa = [a for a in aa if len(owners.get(a['ip'], set())) == 1]
            bb = [b for b in bb if len(owners.get(b['ip'], set())) == 1]
        if src_ip:
            aa = [a for a in aa if a['ip'] == str(ipaddress.ip_address(src_ip))]
        if dst_ip:
            bb = [a for a in bb if a['ip'] == str(ipaddress.ip_address(dst_ip))]
        for family in (6, 4):
            a6 = [a for a in aa if a['family'] == family]
            b6 = [b for b in bb if b['family'] == family]
            for b in b6[:5]:
                if not a6:
                    continue
                try:
                    route = route_get(nodes[src], b['ip'])
                    sources = sorted(a6, key=lambda a: (a['interface'] != route.get('dev'), a['interface'] != 'lo'))
                    for a in sources[:5]:
                        if time.time()-started > 45:
                            break
                        if src != dst and a['ip'] == b['ip']:
                            continue
                        p = ping(nodes[src], b['ip'], source=a['ip']);attempts.append(p)
                        if not p['passed']:
                            continue
                        reverse = ping(nodes[dst], a['ip'], source=b['ip']);attempts.append(reverse)
                        if reverse['passed']:
                            put('selection-attempts.json', attempts)
                            return dict(src=src, dst=dst, src_ip=a['ip'], dst_ip=b['ip'],
                                family=family, route=route, self_test=src == dst,
                                interface_scope='local' if src == dst else 'eth0-management-candidate' if route.get('dev') == 'eth0' else 'node-data-interface')
                except Exception as exc:
                    attempts.append(dict(src=src, dst=dst, error=str(exc)))
    put('selection-attempts.json', attempts)
    raise ValueError('No chosen reachable address pair; specify --src-ip/--dst-ip or use select --local. '
                     'Other node failures do not require rebuilding the network.')


def physical_graph(nodes):
    graph = nx.DiGraph()
    graph.add_nodes_from(nodes)
    labels = {}
    for key, node in nodes.items():
        labels.setdefault(str(node['logical_name']).lower(), []).append(key)
    def resolve(label):
        values = labels.get(str(label).lower(), [])
        return values[0] if len(values) == 1 else None
    # Explicit native local interface/peer records; never create grid neighbors.
    for src, node in nodes.items():
        document = node['document']
        for pair, record in document.get('link_addr_pair', {}).items():
            parts = pair.split('->')
            if len(parts) != 2 or resolve(parts[0]) != src:
                continue
            dst = resolve(parts[1]); interface = record.get('iface')
            if record.get('local') and record['local'] not in {a['ip'] for a in node['addresses'] if a['interface'] == interface}:
                continue
            if dst and record.get('remote') and record['remote'] not in {a['ip'] for a in nodes[dst]['addresses']}:
                continue
            if dst and interface and any(v['ifname'].split('@')[0] == interface for v in node['interfaces']):
                graph.add_edge(src, dst, interface=interface, evidence='native-link_addr_pair')
        # cfg linkids are accepted only with matching actual MAC and an UP port.
        ports = node['config'].get('ports', {})
        for mac, port in (ports.items() if isinstance(ports, dict) else []):
            if not isinstance(port, dict):
                continue
            iface = port.get('eth')
            link = next((v for v in node['interfaces'] if v['ifname'].split('@')[0] == iface), {})
            if link.get('address', '').lower() != str(mac).lower() or 'LOWER_UP' not in link.get('flags', []):
                continue
            for lid in port.get('linkid', []):
                tokens = re.findall(r'L[0-9]{4}', str(lid), re.I)
                if not tokens and '->' in str(lid):
                    tokens = str(lid).split('->')
                hits = [resolve(token) for token in tokens if resolve(token)]
                if src in hits and len(set(hits)) == 2:
                    dst = next(key for key in set(hits) if key != src)
                    graph.add_edge(src, dst, interface=iface, evidence='cfg+actual-MAC+carrier')
    # Matching directly connected non-management subnets also support arbitrary names.
    for src, left in nodes.items():
        for dst, right in nodes.items():
            if src == dst or graph.has_edge(src, dst):
                continue
            for a in left['addresses']:
                if a['interface'] in ('lo', 'eth0') or a['loopback'] or a['interface'] in left.get('test_interfaces', []):
                    continue
                net = ipaddress.ip_network(f'{a["ip"]}/{a["prefixlen"]}', strict=False)
                matches = [b for b in right['addresses'] if b['family'] == a['family'] and
                           b['interface'] not in ('lo', 'eth0') and b['interface'] not in right.get('test_interfaces', []) and
                           ipaddress.ip_address(b['ip']) in net]
                if matches:
                    try:
                        r = route_get(left, matches[0]['ip'])
                        if r.get('dev') == a['interface'] and not r.get('gateway'):
                            graph.add_edge(src, dst, interface=a['interface'], evidence='actual-subnet+direct-kernel-route')
                    except Exception:
                        pass
                    break
    return graph


def planning_graph(nodes, selection):
    src, dst = selection['src'], selection['dst']
    graph = physical_graph(nodes)
    if src == dst:
        return graph.subgraph([src]).copy(), 'local-zero-hop'
    if nx.has_path(graph, src, dst):
        forward = nx.descendants(graph, src) | {src}
        backward = nx.ancestors(graph, dst) | {dst}
        return graph.subgraph(forward & backward).copy(), 'observed-adjacency'
    # A measured reachable endpoint is an overlay edge, not a fabricated physical link.
    graph = nx.DiGraph()
    graph.add_nodes_from([src, dst])
    graph.add_edge(src, dst, interface=selection['route'].get('dev'), evidence='ping+kernel-route', virtual=True)
    return graph, 'endpoint-reachability-overlay'
