"""Configure and sample the local satellite's business-interface qdiscs."""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path

if __package__:
    from .lsdb_integrate import read_lsdb, parse_lsdb, write_json, node_identity
    from .topo_sniffer_integrate import local_interface_report
    from .queue_db_integrate import redis_client, local_queue_url
else:
    from lsdb_integrate import read_lsdb, parse_lsdb, write_json, node_identity
    from topo_sniffer_integrate import local_interface_report
    from queue_db_integrate import redis_client, local_queue_url


def command(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=20, check=True).stdout


def json_command(*args):
    return json.loads(command(*args))


def neighbor_ports(topology, neighbor_text, area='SRv6', level=1, issues=None):
    """Map local established IS-IS neighbors to their actual outgoing interfaces."""
    local = topology['local_node']
    if not local:
        raise ValueError('Local LSDB identity is unavailable')
    aliases = {}
    for node in topology['nodes']:
        for alias in [node['id'], node['system_id'], *node['hostnames']]:
            previous = aliases.setdefault(alias.lower(), node['id'])
            if previous != node['id']:
                raise ValueError(f'Ambiguous neighbor ID: {alias}')
    issues = issues if issues is not None else []
    ports = {}; ambiguous = set()
    current_area = None
    for line in neighbor_text.splitlines():
        if line.startswith('Area '):
            current_area = line[5:].strip().removesuffix(':')
            continue
        if current_area != area:
            continue
        fields = line.split()
        if len(fields) < 5 or fields[2] != str(level) or fields[3] != 'Up':
            continue
        peer = aliases.get(fields[0].lower().removesuffix('.00'))
        iface = fields[1].split('@')[0]
        if iface in ('lo', 'eth0', 'eth5'):
            continue
        if fields[0].lower().removesuffix('.00') in set(topology.get('ignored_leaf_system_ids') or ()):
            continue
        if not peer or peer == local:
            issues.append(f'Unresolved local adjacency: {fields[0]} on {iface}')
            ambiguous.add(iface); ports.pop(iface, None)
            continue
        if iface in ambiguous:
            continue
        if iface in ports and ports[iface] != peer:
            issues.append(f'Multiple neighbors on {iface}; expected point-to-point link')
            ambiguous.add(iface); ports.pop(iface)
            continue
        ports[iface] = peer
    if not ports:
        issues.append('No established business-interface IS-IS neighbors')
    return local, ports


def discover():
    issues = []
    cfg = Path('/cfg.sh')
    try:
        name = json.loads(cfg.read_text()).get('name') if cfg.is_file() else None
    except (OSError,ValueError,AttributeError,TypeError):
        name=None;issues.append('Invalid local cfg.sh; using observed loopback identity')
    if name and not re.fullmatch(r'L\d{4}', str(name)):
        name=None;issues.append('Invalid local cfg.sh node name; using observed loopback identity')
    identities = set()
    try:
        addresses = json_command('ip', '-j', '-6', 'addr', 'show', 'dev', 'lo')
        identities = {identity[0] for row in addresses for a in row.get('addr_info', [])
                      if a.get('family') == 'inet6'
                      if (identity := node_identity(a['local'] + '/' + str(a['prefixlen'])))}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        issues.append(f'Local loopback read failed: {exc}')
    if len(identities) > 1 or name and identities and name not in identities:
        raise ValueError('Conflicting local node identities; cannot label queue data')
    node = name or next(iter(identities), None)
    if not node:
        raise ValueError('No local node identity; cannot label queue data')
    if not identities:
        issues.append('Local node identity based on /cfg.sh; loopback unavailable')
    try:
        topology = parse_lsdb(read_lsdb())
        if topology['local_node'] != node:
            raise ValueError('Local LSDB identity does not match this container')
        _, ports = neighbor_ports(topology, command('vtysh', '-c', 'show isis neighbor'), issues=issues)
    except (OSError, ValueError, subprocess.SubprocessError, KeyError) as exc:
        issues.append(f'Neighbor mapping unavailable: {exc}')
        ports = {}
    return node, ports, issues


def configured_ports(text):
    """Only the local FRR-configured IS-IS IPv6 business interfaces."""
    ports = set()
    iface = None
    for line in text.splitlines():
        if line.startswith('interface '):
            iface = line.split()[1]
        elif line and not line[0].isspace():
            iface = None
        elif iface and line.strip() == 'ipv6 router isis SRv6' and iface not in ('lo', 'eth0', 'eth5'):
            ports.add(iface)
    if not ports:
        raise ValueError('No IS-IS business interfaces in /etc/frr/frr.conf; run the node configuration first')
    return sorted(ports)


def local_config():
    return configured_ports(Path('/etc/frr/frr.conf').read_text())


def tc_rows():
    return json_command('tc', '-j', '-s', 'qdisc', 'show')


def by_interface(rows):
    result = {}
    for row in rows:
        result.setdefault(row.get('dev'), []).append(row)
    return result


def root_queue(rows):
    roots = [r for r in rows if r.get('root')]
    return roots[0] if len(roots) == 1 else None


def valid_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def counters(rows):
    root = root_queue(rows)
    empty = dict(measured=False, queue_bytes=None, qlen_packets=None, drops_total=None, tx_packets_total=None)
    if root is None or root.get('kind') in ('noqueue', 'mq', 'clsact', 'ingress'):
        return dict(empty, reason='no measurable single root qdisc')
    if not valid_number(root.get('backlog')):
        return dict(empty, reason='root backlog unavailable')
    # Follow the existing OpenSN collector: take the maximum across queue layers,
    # rather than adding the parent and child counts of the same queued packets.
    def maximum(key):
        values = [r[key] for r in rows if r.get('kind') not in ('noqueue', 'mq', 'clsact', 'ingress')
                  and valid_number(r.get(key))]
        return int(max(values)) if values else None
    return dict(measured=True, queue_bytes=maximum('backlog'), qlen_packets=maximum('qlen'),
                drops_total=maximum('drops'), tx_packets_total=maximum('packets'),
                qdisc=root['kind'], handle=root.get('handle'))


def configure(ports, rate, burst, latency, delay):
    existing = by_interface(tc_rows())
    interfaces = {r['ifname'] for r in json_command('ip', '-j', 'link', 'show')}
    results = []
    for iface in sorted(ports):
        rows = existing.get(iface, [])
        root = root_queue(rows)
        record = dict(interface=iface)
        if iface not in interfaces:
            results.append(dict(record, status='missing-interface'))
            continue
        if any(r.get('root') and r.get('kind') != 'noqueue' for r in rows):
            results.append(dict(record, status='existing-root', kind=root.get('kind') if root else None))
            continue
        try:
            command('tc', 'qdisc', 'add', 'dev', iface, 'root', 'handle', '1:',
                    'tbf', 'rate', rate, 'burst', burst, 'latency', latency)
            if delay:
                command('tc', 'qdisc', 'add', 'dev', iface, 'parent', '1:1', 'handle', '10:',
                        'netem', 'delay', delay, 'limit', '1000')
            results.append(dict(record, status='created', rate=rate, delay=delay))
        except (OSError, subprocess.SubprocessError) as exc:
            results.append(dict(record, status='failed', error=(getattr(exc, 'stderr', None) or str(exc))))
    observed = by_interface(tc_rows())
    for row in results:
        row['queue'] = counters(observed.get(row['interface'], []))
        row['ready'] = row['status'] in ('created', 'existing-root') and row['queue']['measured']
    return dict(interfaces=results, total_interfaces=len(results),
                ready_interfaces=sum(v['ready'] for v in results), ready=all(v['ready'] for v in results))


def sample(node, ports, previous=None, expected_ports=None, issues=None):
    previous = previous if previous is not None else {}
    issues = list(issues or [])
    try:
        queues = by_interface(tc_rows())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        queues = {}; issues.append(f'tc statistics unavailable: {exc}')
    try:
        interfaces = {r['ifname']: r for r in json_command('ip', '-j', 'link', 'show')}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        interfaces = {}; issues.append(f'Interface status unavailable: {exc}')
    expected = set(ports if expected_ports is None else expected_ports)
    try:
        addresses = json_command('ip', '-j', '-6', 'addr', 'show')
        local_topology = local_interface_report(node, list(interfaces.values()), addresses, expected)
        if not expected:
            expected = {r['interface'] for r in local_topology['interfaces']}
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        local_topology = dict(node=node, loopback=None, interfaces=[])
        issues.append(f'Independent interface topology unavailable: {exc}')
    links = []
    for iface in sorted(expected | set(ports)):
        peer = ports.get(iface)
        link = interfaces.get(iface, {})
        live = 'UP' in link.get('flags', []) and 'LOWER_UP' in link.get('flags', [])
        row = counters(queues.get(iface, [])) if live else dict(measured=False, queue_bytes=None,
                          qlen_packets=None, drops_total=None, tx_packets_total=None, reason='interface down or absent')
        key = (iface, peer, link.get('ifindex'), row.get('qdisc'), row.get('handle'))
        drops = row['drops_total']
        sent = row['tx_packets_total']
        before_drops, before_sent = previous.get(key, (drops, sent))
        delta = max(0, drops - before_drops) if drops is not None and before_drops is not None else None
        sent_delta = max(0, sent - before_sent) if sent is not None and before_sent is not None else None
        previous[key] = (drops, sent)
        row['drops_delta'] = delta
        row['tx_packets_delta'] = sent_delta
        total = delta + sent_delta if delta is not None and sent_delta is not None else None
        rate = Fraction(delta, total) if total else Fraction(0) if total == 0 else None
        row['qdisc_loss_rate'] = float(rate) if rate is not None else None
        row['loss_sample_packets'] = total
        row['raw_queue_bytes'] = row['queue_bytes']
        # Keep the measurement status and raw value, while supplying a numeric
        # default for the algorithm so a single missing counter does not stop it.
        row['fallback_to_zero'] = not row['measured'] or peer is None
        row['queue_bytes'] = 0 if row['fallback_to_zero'] else row['raw_queue_bytes']
        penalty = int(rate*total*1500) if rate is not None else (delta or 0)*1500
        row['queue_score_bytes'] = row['queue_bytes'] + penalty if not row['fallback_to_zero'] else 0
        links.append(dict(row, src=node, dst=peer, interface=iface, carrier='up' if live else 'down'))
    unmapped = sorted(expected - set(ports))
    unready = sorted(iface for iface in expected if not counters(queues.get(iface, []))['measured'])
    return dict(node=node, timestamp=time.time(), source='local-tc-json', local_topology=local_topology,
                units={'queue_bytes':'bytes','qlen_packets':'packets','drops_total':'packets',
                       'queue_score_bytes':'bytes'}, links=links,
                measured_links=sum(r['measured'] and r['dst'] is not None for r in links), total_links=len(links),
                expected_interfaces=sorted(expected), unmapped_interfaces=unmapped,
                unready_interfaces=unready, queues_ready=not unready,
                fallback_links=sum(r['fallback_to_zero'] for r in links), warnings=issues,
                complete=bool(expected) and not issues and not unmapped and not unready and all(r['measured'] for r in links))


def publish(snapshot, client, prefix, interval):
    if client is not None:
        client.set(prefix + snapshot['node'], json.dumps(snapshot, separators=(',', ':')),
                   ex=max(5, math.ceil(3*interval)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    cfg = sub.add_parser('configure')
    cfg.add_argument('--rate', default='16mbit')
    cfg.add_argument('--burst', default='32kb')
    cfg.add_argument('--latency', default='100ms')
    cfg.add_argument('--delay', help='Optional netem delay; leave unset to add no artificial delay')
    cfg.add_argument('--output', type=Path, default=Path('/run/leo-te/queue-config.json'))
    cfg.add_argument('--strict', action='store_true', help='Return nonzero if any interface is not ready')
    for action in ('sample', 'monitor'):
        p = sub.add_parser(action)
        p.add_argument('--interval', type=float, default=1)
        p.add_argument('--refresh', type=float, default=15, help='Neighbor mapping refresh interval')
        p.add_argument('--output', type=Path, default=Path('/run/leo-te/queue.json'))
        p.add_argument('--redis-url', default=os.environ.get('TE_QUEUE_REDIS_URL') or local_queue_url())
        p.add_argument('--redis-prefix', default='leo:queue:')
    args = parser.parse_args()
    if args.action == 'configure':
        try:
            result = configure(local_config(), args.rate, args.burst, args.latency, args.delay)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            result = dict(interfaces=[], total_interfaces=0, ready_interfaces=0, ready=False, error=str(exc))
        cfg_file = Path('/cfg.sh')
        try:
            result['node'] = json.loads(cfg_file.read_text()).get('name') if cfg_file.is_file() else None
        except (OSError, ValueError, AttributeError):
            result['node'] = None
        write_json(args.output, result)
        print(json.dumps(result, indent=2))
        if args.strict and not result['ready']:
            raise SystemExit(2)
        return
    if not math.isfinite(args.interval) or args.interval <= 0 or not math.isfinite(args.refresh) or args.refresh <= 0:
        parser.error('Intervals must be positive finite numbers')
    client = None
    redis_issue = None
    if args.redis_url:
        import redis
        try:
            client = redis_client(args.redis_url, socket_timeout=3, socket_connect_timeout=3)
        except (ValueError, TypeError, redis.RedisError) as exc:
            redis_issue = f'Redis configuration unavailable: {type(exc).__name__}'
    prior = {}; refresh_at = 0; node = None; ports = {}; expected = []; issues = []
    while True:
        started = time.monotonic()
        try:
            if started >= refresh_at:
                node, ports, issues = discover()
                try:
                    expected = local_config()
                except (OSError, ValueError) as exc:
                    issues.append(f'Local interface configuration unavailable: {exc}')
                refresh_at = time.monotonic() + args.refresh
            snapshot = sample(node, ports, prior, expected, issues)
            if redis_issue:
                snapshot['warnings'].append(redis_issue)
            try:
                publish(snapshot, client, args.redis_prefix, args.interval)
                snapshot['database_status'] = 'published' if client else 'local_only'
            except Exception as exc:
                snapshot['database_status'] = 'unavailable'
                snapshot['warnings'].append(f'Redis publish failed: {type(exc).__name__}')
            write_json(args.output, snapshot)
            if args.action == 'sample':
                print(json.dumps(snapshot, indent=2)); return
        except Exception as exc:
            if args.action == 'sample':
                raise
            print(f'queue sample failed: {exc}', file=sys.stderr, flush=True)
            refresh_at = 0
        time.sleep(max(0.05, args.interval - (time.monotonic() - started)))


if __name__ == '__main__':
    main()
