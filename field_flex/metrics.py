import json
import math
import re
import time

from .common import inside, jinside, put


def number(value, zero=True):
    n = float(value)
    if not math.isfinite(n) or n < 0 or not zero and n == 0:
        raise ValueError(f'Invalid metric: {value}')
    return n


def qdisc(node, interface):
    rows = jinside(node, ['tc', '-j', '-s', 'qdisc', 'show', 'dev', interface], [])
    r = inside(node, ['tc', '-s', 'qdisc', 'show', 'dev', interface], check=False)
    text = r.stdout
    result = dict(interface=interface, sampled_at=time.time(), queue_bytes=None,
                  capacity_mbps=None, delay_ms=None, measured=False, source='direct-tc',
                  qdisc_json=rows, qdisc_text=text, error=r.stderr if r.returncode else None)
    roots = [v for v in rows if v.get('root')]
    if len(roots) == 1 and roots[0].get('kind') not in ('noqueue', 'mq', 'clsact', 'ingress'):
        root = roots[0]
        if root.get('backlog') is not None:
            result.update(queue_bytes=number(root['backlog']), measured=True,
                          drops_total=root.get('drops'), handle=root.get('handle'), kind=root.get('kind'))
    scales = {'': 1e-6, 'k': .001, 'm': 1, 'g': 1000, 't': 1e6}
    rates = re.findall(r'\brate\s+([0-9.]+)([kmgt]?)bit\b', text, re.I)
    if rates:
        result['capacity_mbps'] = min(number(n, False)*scales[unit.lower()] for n, unit in rates)
    delays = re.findall(r'\bdelay\s+([0-9.]+)(us|ms|s)\b', text, re.I)
    if delays:
        result['delay_ms'] = sum(number(n)*{'us': .001, 'ms': 1, 's': 1000}[unit.lower()] for n, unit in delays)
    elif result['measured']:
        result['delay_ms'] = 0.0  # no configured artificial netem delay; not propagation RTT
    return result


def native_row(node, peer, interface, direct):
    try:
        text = inside(node, ['tail', '-c', '32768', '/lsdb.json'], original=True)
        matches = list(re.finditer(r'"queue_poll_s"\s*:\s*(\d+)\s*,\s*"queues"\s*:', text))
        if not matches:
            return None
        match = matches[-1]
        data, _ = json.JSONDecoder().raw_decode(text[match.end():].lstrip())
        age = time.time() - number(data['timestamp'], False)
        if not -5 <= age <= 2*int(match.group(1)) or data.get('node') != node['logical_name']:
            return None
        hits = [v for v in data['links'] if v.get('src') == node['logical_name'] and
                v.get('dst') == peer['logical_name'] and v.get('interface') == interface]
        if len(hits) != 1:
            return None
        row = hits[0]
        if row.get('measured') is not True or row.get('carrier', 'up') != 'up':
            return None
        for key in ('queue_bytes', 'capacity_mbps', 'delay_ms'):
            number(row[key], key != 'capacity_mbps')
        # New qdisc preparation may have changed parameters after the native sample.
        for key in ('capacity_mbps', 'delay_ms'):
            if direct.get(key) is not None and abs(float(row[key])-direct[key]) > 1e-5:
                return None
        return dict(row, source='native-lsdb-queues', sampled_at=data['timestamp'], age_seconds=age,
                    queue_poll_s=int(match.group(1)), measured=True)
    except Exception:
        return None


def collect(state, graph, strict=False, capacity=16, delay=0):
    rows = []
    for src, dst, edge in graph.edges(data=True):
        node, peer = state['nodes'][src], state['nodes'][dst]
        interface = edge.get('interface')
        try:
            direct = qdisc(node, interface)
        except Exception as exc:
            direct = dict(source='direct-tc', measured=False, queue_bytes=None,
                          capacity_mbps=None, delay_ms=None, error=str(exc))
        row = native_row(node, peer, interface, direct) or direct
        row = dict(row, src=src, dst=dst, interface=interface, assumptions={})
        for key, fallback in [('queue_bytes', 0), ('capacity_mbps', capacity), ('delay_ms', delay)]:
            if row.get(key) is None:
                row['assumptions'][key] = fallback
        if row['assumptions'] and strict:
            put('queues.json', dict(links=rows+[row], strict=True))
            raise ValueError(f'{src}->{dst}: missing {list(row["assumptions"])}; prepare qdisc or explicitly use demo assumptions')
        inputs = {key: row.get(key) if row.get(key) is not None else value
                  for key, value in [('queue_bytes', 0), ('capacity_mbps', capacity), ('delay_ms', delay)]}
        edge.update(queue=number(inputs['queue_bytes']), capacity=number(inputs['capacity_mbps'], False),
                    delay=number(inputs['delay_ms']), metric_source=row['source'],
                    assumptions=row['assumptions'])
        row['solver_input'] = inputs
        rows.append(row)
        print(f'QUEUE {src}->{dst} {interface}: measured={row.get("measured")} '
              f'bytes={row.get("queue_bytes")} capacity={row.get("capacity_mbps")} '
              f'netem_delay={row.get("delay_ms")} source={row["source"]} assumptions={row["assumptions"]}')
    local_queue = None
    if not rows and state['selection']['self_test']:
        try:
            local_queue = qdisc(state['nodes'][state['selection']['src']], 'lo')
        except Exception as exc:
            local_queue = dict(measured=False, error=str(exc))
    report = dict(read_at=time.time(), links=rows, all_measured=all(not r['assumptions'] for r in rows) if rows else None,
                  local_zero_hop=not bool(graph.edges), strict=strict)
    if local_queue is not None:
        report['local_queue'] = local_queue
    put('queues.json', report)
    return report
