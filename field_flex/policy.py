import hashlib
import ipaddress
import json
import re
import time

from .common import identity, inside, jinside, put, save, log
from .discovery import route_get
from .metrics import qdisc

PROTO = 196


def canonical_prefix(value, family=6):
    return str(ipaddress.ip_network(value, strict=False))


def route_rows(node, family, table):
    return jinside(node, ['ip', '-j', f'-{family}', 'route', 'show', 'table', str(table)], [])


def fingerprint(rows):
    return sorted([dict((k, v[k]) for k in ('kind', 'handle', 'parent', 'root', 'options') if k in v)
                   for v in rows], key=lambda v: (str(v.get('handle')), str(v.get('parent'))))


def record_change(s, node, kind, args, **details):
    identity(node)
    change = dict(node=node['key'], kind=kind, args=args, status='pending', created_at=time.time(), **details)
    s['changes'].append(change)
    save(s)
    r = inside(node, args, check=False)
    change.update(status='applied' if r.returncode == 0 else 'failed', stdout=r.stdout, stderr=r.stderr)
    save(s)
    log('mutation', node=node['key'], kind=kind, returncode=r.returncode, args=args)
    if r.returncode:
        raise RuntimeError(f'{node["key"]}: {kind}: {r.stderr or r.stdout}')
    return change


def sysctl(s, node, path, value='1'):
    before = inside(node, ['cat', path]).strip()
    if before == value:
        return
    record_change(s, node, 'sysctl', ['sh', '-c', 'printf "%s\\n" "$1" > "$2"', 'flex', value, path],
                  path=path, before=before, expected=value)


def free_table(s, node, family, purpose):
    start = 20000 + int(s['token'][:6], 16) % 8000
    used = {int(c['table']) for c in s['changes'] if c.get('table') and c['status'] in ('pending', 'applied')}
    for offset in range(200):
        table = start + offset + (300 if purpose == 'sid' else 0)
        rules = jinside(node, ['ip', '-j', f'-{family}', 'rule', 'show'], [])
        if table not in used and not route_rows(node, family, table) and not any(str(r.get('table')) == str(table) for r in rules):
            return table
    raise ValueError('No free private routing table')


def add_route(s, node, family, table, prefix, extra, metric=17):
    prefix = canonical_prefix(prefix, family)
    if any(c.get('node') == node['key'] and c.get('kind') == 'route' and c.get('table') == table and
           c.get('prefix') == prefix and c['status'] == 'applied' for c in s['changes']):
        return
    args = ['ip', f'-{family}', 'route', 'add', 'table', str(table), prefix] + list(extra) + ['proto', str(PROTO), 'metric', str(metric)]
    change = record_change(s, node, 'route', args, family=family, table=table, prefix=prefix, metric=metric)
    matches = [r for r in route_rows(node, family, table) if canonical_prefix(r.get('dst', 'default'), family) == prefix]
    if len(matches) != 1:
        raise ValueError('Added route could not be uniquely read back')
    change['installed_signature'] = route_signature(matches[0])
    save(s)


def route_signature(row):
    return {k: v for k, v in row.items() if k not in ('expires', 'used', 'lastuse', 'cache', 'pref', 'flags', 'stats64') and k not in ('packets', 'bytes', 'errors')}


def priority(node, family):
    used = {r.get('priority') for r in jinside(node, ['ip', '-j', f'-{family}', 'rule', 'show'], [])}
    return next(p for p in range(18000, 30000) if p not in used)


def add_rule(s, node, family, table, prefix, port=None):
    prio = priority(node, family)
    args = ['ip', f'-{family}', 'rule', 'add', 'priority', str(prio), 'to', prefix]
    if port:
        args += ['ipproto', '17', 'dport', str(port)]
    args += ['lookup', str(table)]
    record_change(s, node, 'rule', args, family=family, table=table, priority=prio, prefix=prefix, port=port)


def via_args(route):
    result = []
    if route.get('gateway'):
        result += ['via', route['gateway']]
    if not route.get('dev'):
        raise ValueError('Route has no output device')
    return result + ['dev', route['dev']]


def prepare_queues(s, graph, rate='16mbit', delay='10ms'):
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?[kKmMgG]?bit', rate) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:ms|us|s)', delay):
        raise ValueError('rate=16mbit, delay=10ms are explicit example values')
    ports = {(src, d['interface']) for src, _, d in graph.edges(data=True) if d.get('interface')}
    if s['selection']['self_test']:
        ports.add((s['selection']['src'], 'lo'))
    report = []
    for key, iface in sorted(ports):
        node = s['nodes'][key]
        try:
            old = qdisc(node, iface)
            roots = [r for r in old['qdisc_json'] if r.get('root')]
            if any(r['kind'] != 'noqueue' for r in roots):
                report.append(dict(node=key, interface=iface, result='preserved-existing-root'))
                continue
            handle = f'{0xc000 + int(s["token"][:3], 16):x}:'
            child = f'{0xb000 + int(s["token"][3:6], 16):x}:'
            change = record_change(s, node, 'qdisc', ['tc', 'qdisc', 'add', 'dev', iface, 'root', 'handle', handle,
                'tbf', 'rate', rate, 'burst', '32kb', 'latency', '100ms'],
                interface=iface, handle=handle, child_handle=child, before=old)
            change['installed_fingerprint'] = fingerprint(qdisc(node, iface)['qdisc_json'])
            save(s)
            r = inside(node, ['tc', 'qdisc', 'add', 'dev', iface, 'parent', handle[:-1]+':1',
                'handle', child, 'netem', 'delay', delay, 'limit', '1000'], check=False)
            change['installed_fingerprint'] = fingerprint(qdisc(node, iface)['qdisc_json'])
            save(s)
            if r.returncode:
                raise RuntimeError('Root installed; netem failed: '+r.stderr)
            report.append(dict(node=key, interface=iface, result='created', rate=rate, delay=delay))
        except Exception as exc:
            report.append(dict(node=key, interface=iface, result='unavailable', error=str(exc)))
    put('queue-prepare.json', report)
    return report


def prepare_sids(s, graph):
    sel = s['selection']
    if sel['family'] != 6 or sel['self_test']:
        return dict(ready=False, reason='IPv4 or local zero-hop; cross-node SRv6 is not applicable')
    if (s.get('srv6') or {}).get('ready'):
        return s['srv6']
    prefix = f'fd7e:{s["token"][:4]}:{s["token"][4:8]}::/48'
    sids = {key: f'fd7e:{s["token"][:4]}:{s["token"][4:8]}:{index+1:x}::1'
            for index, key in enumerate(sorted(graph.nodes))}
    report = dict(ready=False, prefix=prefix, sids=sids, tables={}, errors=[],
                  end_devices={},
                  method='private test SID routes; original IGP, node addresses and LSDB writers preserved')
    s['srv6'] = report
    save(s)
    if any(v.get('virtual') for _, _, v in graph.edges(data=True)):
        try:
            report['transport'] = prepare_transport(s)
            save(s)
        except Exception as exc:
            report['errors'].append(dict(stage='private transport', error=str(exc)))
            save(s);put('srv6-prepare.json', report)
            return report
    for key in graph:
        node = s['nodes'][key]
        try:
            toward = sel['src_ip'] if key != sel['src'] else sel['dst_ip']
            try:
                report['end_devices'][key] = route_get(node, toward)['dev']
            except Exception:
                # Device selection is only a hint. Transit routers do not have
                # to route every chosen source interface address in their main FIB.
                pass
            sysctl(s, node, '/proc/sys/net/ipv6/conf/all/forwarding')
            sysctl(s, node, '/proc/sys/net/ipv6/conf/all/seg6_enabled')
            for iface in node['interfaces']:
                name = iface['ifname'].split('@')[0]
                sysctl(s, node, f'/proc/sys/net/ipv6/conf/{name}/seg6_enabled')
            if report.get('transport'):
                name = report['transport']['endpoints'][key]['interface']
                sysctl(s, node, f'/proc/sys/net/ipv6/conf/{name}/seg6_enabled')
            table = free_table(s, node, 6, 'sid')
            report['tables'][key] = table
            save(s)
            for target, sid in sids.items():
                if target == key:
                    device = end_device(node, report, key)
                    if target == sel['dst']:
                        # Decapsulate the final IPv6 packet into the existing local table.
                        extra = ['encap', 'seg6local', 'action', 'End.DT6', 'table', '255', 'count', 'dev', device]
                    else:
                        # End.T explicitly selects this test table after advancing
                        # the SRH, including on kernels whose End default bypasses RPDB.
                        extra = ['encap', 'seg6local', 'action', 'End.T', 'table', str(table), 'count', 'dev', device]
                else:
                    peer = s['nodes'][target]
                    addresses = [a for a in peer['addresses'] if a['family'] == 6 and not a['loopback']]
                    target_ip = sel['dst_ip'] if target == sel['dst'] else addresses[0]['ip']
                    if report.get('transport'):
                        target_transport = report['transport']['endpoints'][target]
                        extra = ['via', target_transport['address'], 'dev', report['transport']['endpoints'][key]['interface']]
                    else:
                        if graph.has_edge(key, target) and not graph[key][target].get('virtual'):
                            topology = dict(links=[dict(src=u, dst=v, **d) for u, v, d in graph.edges(data=True)])
                            extra = via_args(next_hop(s, topology, key, target))
                        else:
                            extra = via_args(route_get(node, target_ip))
                try:
                    add_route(s, node, 6, table, sid+'/128', extra)
                except RuntimeError:
                    if target != key or 'count' not in extra:
                        raise
                    # Kernels without optional seg6local counters may still forward SRv6.
                    add_route(s, node, 6, table, sid+'/128', [v for v in extra if v != 'count'])
            add_rule(s, node, 6, table, prefix)
        except Exception as exc:
            report['errors'].append(dict(node=key, error=str(exc)))
    report['ready'] = not report['errors']
    save(s)
    put('srv6-prepare.json', report)
    return report


def end_device(node, report, key):
    if report.get('transport'):
        return report['transport']['endpoints'][key]['interface']
    choices = [v['ifname'].split('@')[0] for v in node['interfaces']
               if v['ifname'] != 'lo' and 'UP' in v.get('flags', [])]
    choices.sort(key=lambda name: name == 'eth0')
    if not choices:
        raise ValueError('A real non-loopback interface is required for the kernel seg6local input route')
    preferred = report.get('end_devices', {}).get(key)
    if preferred in choices:
        return preferred
    return choices[0]


def sid_counters(s, path):
    result = {}
    for key in path[1:]:
        table = s['srv6']['tables'][key];sid = s['srv6']['sids'][key]
        rows = jinside(s['nodes'][key], ['ip', '-j', '-s', '-6', 'route', 'show', 'table', str(table)], [])
        found = [r for r in rows if canonical_prefix(r.get('dst', '::/0')) == canonical_prefix(sid+'/128')]
        result[key] = found[0].get('stats64') if len(found) == 1 else None
    return result


def prepare_transport(s):
    """Carry test SIDs across an existing IPv6 path whose transit routers are unknown.

    The outer tunnel uses the original reachable endpoint addresses. It does not
    infer, readdress or reconfigure any transit router, and is explicitly labeled.
    """
    sel = s['selection']
    iface = 'fx'+s['token'][:10]
    prefix = f'fd6e:{s["token"][:4]}:{s["token"][4:8]}:1'
    result = dict(kind='private-ip6ip6-over-existing-IPv6-connectivity', endpoints={})
    for index, (key, local, remote) in enumerate([
        (sel['src'], sel['src_ip'], sel['dst_ip']), (sel['dst'], sel['dst_ip'], sel['src_ip'])]):
        node = s['nodes'][key]
        if jinside(node, ['ip', '-j', 'link', 'show', 'dev', iface], []):
            raise ValueError('Private transport interface name is already in use')
        change = record_change(s, node, 'tunnel', ['ip', '-6', 'tunnel', 'add', iface, 'mode', 'ip6ip6',
            'local', local, 'remote', remote, 'encaplimit', 'none', 'hoplimit', '64'],
            interface=iface, local=local, remote=remote)
        link = jinside(node, ['ip', '-j', '-d', 'link', 'show', 'dev', iface], [])[0]
        change['ifindex'] = link['ifindex'];save(s)
        node.setdefault('test_interfaces', []).append(iface);save(s)
        address = prefix+f'::{index+1}'
        inside(node, ['ip', 'link', 'set', iface, 'up', 'mtu', '1280'])
        inside(node, ['ip', '-6', 'addr', 'add', address+'/64', 'dev', iface, 'nodad'])
        result['endpoints'][key] = dict(interface=iface, address=address, local=local, remote=remote)
    return result


def segments(text):
    match = re.search(r'encap seg6 mode encap segs\s+\d+\s*\[([^]]+)\]', text)
    return [str(ipaddress.IPv6Address(v)) for v in match.group(1).split()] if match else []


def next_hop(s, plan, src, dst):
    family = s['selection']['family']
    edge = next((e for e in plan['links'] if e['src'] == src and e['dst'] == dst), {})
    if edge.get('virtual'):
        return route_get(s['nodes'][src], s['selection']['dst_ip'])
    iface = edge.get('interface')
    local = [a for a in s['nodes'][src]['addresses'] if a['interface'] == iface and a['family'] == family]
    for a in local:
        net = ipaddress.ip_network(f'{a["ip"]}/{a["prefixlen"]}', strict=False)
        for b in s['nodes'][dst]['addresses']:
            if b['family'] == family and b['interface'] != 'lo' and ipaddress.ip_address(b['ip']) in net:
                return dict(dev=iface, gateway=b['ip'])
    targets = [a['ip'] for a in s['nodes'][dst]['addresses'] if a['family'] == family and not a['loopback']]
    for address in targets:
        route = route_get(s['nodes'][src], address)
        if route.get('dev') == iface and route.get('gateway'):
            return route
    raise ValueError(f'Cannot verify a real next hop for {src}->{dst}; do not install a guessed gateway')


def apply_kernel(s, plan, mode='auto'):
    if s.get('policy'):
        raise ValueError('A policy is already recorded. verify or undo before another apply.')
    sel = s['selection'];node = s['nodes'][sel['src']];family = sel['family']
    for src, dst in zip(plan['path'][:-1], plan['path'][1:]):
        next_hop(s, plan, src, dst)
    table = free_table(s, node, family, 'policy')
    prefix = sel['dst_ip']+('/128' if family == 6 else '/32')
    base = route_get(node, sel['dst_ip'])
    use_srv6 = family == 6 and not sel['self_test'] and (s.get('srv6') or {}).get('ready') and mode != 'ip'
    if mode == 'srv6' and not use_srv6:
        raise ValueError('SRv6 preparation is unavailable; inspect srv6-prepare.json or explicitly use --mode ip')
    expected = [str(ipaddress.IPv6Address(s['srv6']['sids'][key])) for key in plan['path'][1:]] if use_srv6 else []
    owned = dict(mode='kernel-srv6' if use_srv6 else 'kernel-ip', node=node['key'], table=table,
        family=family, prefix=prefix, port=s['port'], plan_id=plan['id'], expected_sids=expected,
        self_test=sel['self_test'], base_route=base, installed=False, hop_tables=[])
    s['policy'] = owned
    save(s)
    if sel['self_test']:
        # A real private-table local route is installed, but local traffic still
        # uses Linux's higher-priority local table. Report that fact explicitly.
        extra = ['dev', 'lo']
    elif use_srv6:
        first = next_hop(s, plan, plan['path'][0], plan['path'][1])
        if s['srv6'].get('transport'):
            first = dict(dev=s['srv6']['transport']['endpoints'][node['key']]['interface'])
        extra = ['encap', 'seg6', 'mode', 'encap', 'segs', ','.join(expected), 'dev', first['dev']]
    else:
        extra = via_args(next_hop(s, plan, plan['path'][0], plan['path'][1]))
    owned['hop_tables'].append(dict(node=node['key'], table=table));save(s)
    add_route(s, node, family, table, prefix, extra)
    if not sel['self_test']:
        add_rule(s, node, family, table, prefix, s['port'])
    if not use_srv6 and not sel['self_test']:
        for index in range(1, len(plan['path'])-1):
            here, following = plan['path'][index:index+2]
            peer = s['nodes'][here]
            peer_table = free_table(s, peer, family, 'policy')
            owned['hop_tables'].append(dict(node=here, table=peer_table));save(s)
            add_route(s, peer, family, peer_table, prefix, via_args(next_hop(s, plan, here, following)))
            add_rule(s, peer, family, peer_table, prefix, s['port'])
    owned['installed'] = True
    save(s)
    return owned


def verify_kernel(s):
    owned = s.get('policy')
    if not owned or not owned.get('installed'):
        raise ValueError('No installed policy; apply first')
    node = s['nodes'][owned['node']]
    identity(node)
    rows = route_rows(node, owned['family'], owned['table'])
    matches = [r for r in rows if canonical_prefix(r.get('dst', 'default'), owned['family']) == canonical_prefix(owned['prefix'], owned['family'])]
    if len(matches) != 1 or str(matches[0].get('protocol')) != str(PROTO):
        raise ValueError('The private proto-196 route is absent or changed')
    for hop in owned.get('hop_tables', []):
        peer = s['nodes'][hop['node']]
        found = [r for r in route_rows(peer, owned['family'], hop['table'])
                 if canonical_prefix(r.get('dst', 'default'), owned['family']) == canonical_prefix(owned['prefix'], owned['family'])]
        expected_route = next(c for c in s['changes'] if c['kind'] == 'route' and c.get('table') == hop['table']
                              and c['node'] == hop['node'] and c['status'] == 'applied')
        if len(found) != 1 or route_signature(found[0]) != expected_route.get('installed_signature'):
            raise ValueError('An installed hop route changed from the computed plan')
    get = route_get(node, s['selection']['dst_ip'], s['port'], json_mode=False,
                    source_port=s.get('source_port', 0), source=s['selection']['src_ip'])
    effective = not owned['self_test']
    if effective and f'table {owned["table"]}' not in get:
        raise ValueError('Policy route exists but selected test UDP traffic does not use its table')
    actual_sids = segments(get)
    if owned['mode'] == 'kernel-srv6' and actual_sids != owned['expected_sids']:
        raise ValueError(f'Kernel SID list differs: expected={owned["expected_sids"]}, actual={actual_sids}')
    result = dict(time=time.time(), mode=owned['mode'], route_present=True, effective_for_test_udp=effective,
        actual_route=get, table_routes=matches, expected_sids=owned['expected_sids'], actual_sids=actual_sids,
        kernel_matches=True, native_ack=None, self_test=owned['self_test'],
        srv6_transport=(s.get('srv6') or {}).get('transport'))
    put('kernel-proof.json', result)
    return result


def undo_changes(s, only_policy=False):
    if (s.get('policy') or {}).get('mode') == 'native':
        undo_native(s)
    failures = []
    for change in reversed(s['changes']):
        if change['status'] not in ('applied', 'pending'):
            continue
        if only_policy:
            tables = {(r['node'], r['table']) for r in (s.get('policy') or {}).get('hop_tables', [])}
            if (change.get('node'), change.get('table')) not in tables:
                continue
        node = s['nodes'][change['node']]
        try:
            identity(node)
            kind = change['kind']
            if kind == 'sysctl':
                current = inside(node, ['cat', change['path']]).strip()
                if current != change['expected']:
                    raise ValueError('sysctl changed by another actor; preserved')
                inside(node, ['sh', '-c', 'printf "%s\\n" "$1" > "$2"', 'flex', change['before'], change['path']])
            elif kind == 'qdisc':
                rows = qdisc(node, change['interface'])['qdisc_json']
                if fingerprint(rows) != change.get('installed_fingerprint'):
                    raise ValueError('qdisc changed by another actor; preserved')
                inside(node, ['tc', 'qdisc', 'del', 'dev', change['interface'], 'root', 'handle', change['handle']])
            elif kind == 'route':
                rows = [r for r in route_rows(node, change['family'], change['table'])
                        if canonical_prefix(r.get('dst', 'default'), change['family']) == change['prefix']]
                if not rows:
                    change['status'] = 'removed';save(s);continue
                if len(rows) != 1 or str(rows[0].get('protocol')) != str(PROTO):
                    raise ValueError('Route ownership mismatch; preserved')
                if change.get('installed_signature') and route_signature(rows[0]) != change['installed_signature']:
                    raise ValueError('Route content changed by another actor; preserved')
                inside(node, ['ip', f'-{change["family"]}', 'route', 'del', 'table', str(change['table']),
                              change['prefix'], 'proto', str(PROTO), 'metric', str(change['metric'])])
            elif kind == 'rule':
                rules = jinside(node, ['ip', '-j', f'-{change["family"]}', 'rule', 'show'], [])
                found = [r for r in rules if r.get('priority') == change['priority']]
                if not found:
                    change['status'] = 'removed';save(s);continue
                if len(found) != 1 or str(found[0].get('table')) != str(change['table']):
                    raise ValueError('Rule ownership mismatch; preserved')
                args = change['args'].copy();args[3] = 'del'
                inside(node, args)
            elif kind == 'tunnel':
                links = jinside(node, ['ip', '-j', '-d', 'link', 'show', 'dev', change['interface']], [])
                if not links:
                    change['status'] = 'removed';save(s);continue
                if len(links) != 1 or links[0]['ifindex'] != change.get('ifindex') or links[0].get('linkinfo', {}).get('info_kind') != 'ip6tnl':
                    raise ValueError('Private transport interface ownership changed; preserved')
                inside(node, ['ip', 'link', 'del', change['interface']])
            else:
                continue
            change['status'] = 'removed'
            save(s)
        except Exception as exc:
            failures.append(dict(kind=change['kind'], node=node['key'], error=str(exc)))
    if not failures and s.get('policy'):
        s['policy'] = None
    if not only_policy and not failures:
        s['srv6'] = None
    save(s)
    put('cleanup.json', dict(time=time.time(), failures=failures, changes=s['changes']))
    if failures:
        raise RuntimeError('Cleanup found ownership/capability errors; original data preserved. See cleanup.json')
    return dict(result='CLEANUP PASS', changes=sum(c['status'] == 'removed' for c in s['changes']))


def native_address(label, sid=False):
    match = re.fullmatch(r'L(\d{2})(\d{2})', str(label))
    if not match:
        raise ValueError('The original native executor requires its Lrrcc logical IDs; kernel mode accepts arbitrary names')
    r, c = map(int, match.groups())
    if not (1 <= r <= 6 and 1 <= c <= 11):
        raise ValueError('Original native executor ID is outside its supported grid')
    return f'fc00:{r:x}:{c:x}::' if sid else f'fc00:0:{r:x}::{c:x}'


def native_wait(s, timeout=45, removed=False):
    owned = s['policy'];node = s['nodes'][owned['node']]
    deadline = time.time()+timeout
    last = None
    while time.time() < deadline:
        data = jinside(node, ['cat', '/path-tuner.status'], {}, original=True)
        last = data.get(owned['biz_id'], {})
        if removed and last.get('status') == 'removed':
            return last
        if not removed and all(last.get(k) == v for k, v in [('status', 'ok'), ('route', 'seg6'), ('ping', 'pass')]):
            from datetime import datetime
            try:
                if datetime.fromisoformat(last['installed_at']).timestamp() >= int(owned['created_at']):
                    return last
            except (ValueError, KeyError):
                pass
        time.sleep(.5)
    put('native-last-status.json', last)
    raise RuntimeError('Native executor did not return a fresh matching acknowledgement; see native-last-status.json')


def apply_native(s, plan):
    if s.get('policy'):
        raise ValueError('Undo the recorded policy first')
    sel = s['selection'];source = s['nodes'][sel['src']];dest = s['nodes'][sel['dst']]
    if sel['self_test']:
        raise ValueError('Native cross-node executor is not applicable to a zero-hop local demand')
    labels = [s['nodes'][key]['logical_name'] for key in plan['path']]
    if str(ipaddress.ip_address(sel['dst_ip'])) != str(ipaddress.ip_address(native_address(dest['logical_name']))):
        raise ValueError('Native executor destination address convention differs from the selected endpoint; use kernel mode')
    inside(source, ['pgrep', '-f', r'[a]uto66(-lite)?\.sh --tuner'], original=True)
    files = inside(source, ['sh', '-c', 'for f in /path.cmd/*.json; do [ -f "$f" ] && cat "$f"; done'], check=False, original=True)
    decoder = json.JSONDecoder();remaining = files.stdout.strip()
    while remaining:
        try:
            entry, n = decoder.raw_decode(remaining)
        except ValueError:
            raise ValueError('An existing path.cmd file is not parseable; refusing to overwrite unknown policies')
        if entry.get('src') == labels[0] and entry.get('dst') == labels[-1]:
            raise ValueError('Another native policy already owns this source/destination; preserved')
        remaining = remaining[n:].lstrip()
    base = route_get(source, sel['dst_ip'], json_mode=False)
    if 'encap seg6' in base:
        raise ValueError('An existing SRv6 route is active; refusing native replacement')
    biz = 'flex_'+s['token'][:16]+'_'+plan['id'][-8:]
    path = '/path.cmd/'+biz+'.json'
    policy = dict(biz_id=biz, src=labels[0], dst=labels[-1], mode='end', priority=10, via=labels[1:])
    owned = dict(mode='native', node=source['key'], family=6, prefix=sel['dst_ip']+'/128',
        plan_id=plan['id'], biz_id=biz, path=path, policy=policy,
        expected_sids=[native_address(label, True) for label in labels[1:]], created_at=time.time(), installed=False)
    s['policy'] = owned;save(s)
    inside(source, ['sh', '-c', 'set -eu; mkdir -p /path.cmd; test ! -e "$1"; cat > "$1.tmp"; mv "$1.tmp" "$1"',
                    'flex', path], text=json.dumps(policy)+'\n', original=True)
    owned['installed'] = True;save(s)
    owned['native_ack'] = native_wait(s);save(s)
    return owned


def verify_native(s):
    owned = s['policy'];node = s['nodes'][owned['node']]
    ack = native_wait(s, timeout=8)
    route = route_get(node, s['selection']['dst_ip'], json_mode=False)
    actual = segments(route)
    if actual != [str(ipaddress.IPv6Address(v)) for v in owned['expected_sids']]:
        raise ValueError('Native route SID order differs from the computed plan')
    result = dict(time=time.time(), mode='native', route_present=True, effective_for_test_udp=True,
        actual_route=route, expected_sids=owned['expected_sids'], actual_sids=actual,
        kernel_matches=True, native_ack=ack, self_test=False)
    put('kernel-proof.json', result)
    return result


def undo_native(s):
    owned = s.get('policy')
    if not owned or owned['mode'] != 'native':
        return
    node = s['nodes'][owned['node']];identity(node)
    current = jinside(node, ['cat', owned['path']], None, original=True)
    if current is not None and current != owned['policy']:
        raise ValueError('Native policy file changed by another actor; preserved')
    if current is not None:
        inside(node, ['rm', '--', owned['path']], original=True)
    native_wait(s, timeout=45, removed=True)
    remaining = route_get(node, s['selection']['dst_ip'], json_mode=False)
    if 'encap seg6' in remaining:
        raise ValueError('A seg6 route is still active after withdrawal; inspect owner before cleanup')
    s['policy'] = None;save(s)
