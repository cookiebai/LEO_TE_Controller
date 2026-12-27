"""Fuse local LSDB, queue snapshots and normalized telemetry; compute paths locally."""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import networkx as nx
import redis
import yaml

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from integration.lsdb_integrate import parse_lsdb, read_lsdb, write_json
from integration.feeder_lsdb_integrate import add_feeder_arguments, feeder_config, read_feeder_topology, unicast_ipv6
from integration.topo_sniffer_integrate import reconstruct_topology, compare_and_select
from integration.telemetry_dky_integrate import read_lists, merge_rows
from integration.queue_db_integrate import redis_client, local_queue_url
from python_te_solver.lyapunov_solver import LyapunovSolver

def number(value, minimum=0, maximum=None):
    if isinstance(value, bool) or value is None:
        raise ValueError('Missing or invalid number')
    n = float(value)
    if not math.isfinite(n) or n < minimum or maximum is not None and n > maximum:
        raise ValueError(f'Number outside range: {value}')
    return n


def fresh(stamp, now, max_age):
    try:
        return -5 <= now-number(stamp) <= max_age
    except (ValueError, TypeError):
        return False


def read_json_file(path):
    return json.loads(Path(path).read_text())


def read_optional_file(path, expected_type, fallback, label):
    try:
        result = read_json_file(path)
        if not isinstance(result, expected_type):
            raise ValueError('Unexpected JSON type')
        return result, []
    except (OSError, ValueError, TypeError) as exc:
        return fallback, [f'{label} unavailable: {type(exc).__name__}']


def database(url):
    return redis_client(url, decode_responses=True, socket_timeout=3, socket_connect_timeout=3)


def get_queues(topology, config, url=None, all_nodes=False):
    if not url:
        return {}, ['Queue Redis address not configured']
    nodes = {n['id'] for n in topology['nodes']}
    try:
        client = database(url)
        prefix = config['redis_prefix']
        if all_nodes:
            nodes.update(k[len(prefix):] for k in client.scan_iter(prefix+'*')
                         if k.startswith(prefix) and re.fullmatch(r'L\d{4}',k[len(prefix):]))
        nodes = sorted(nodes)
        values = client.mget([prefix+n for n in nodes]) if nodes else []
    except (redis.RedisError, ValueError, TypeError) as exc:
        return {}, [f'Queue Redis read failed: {type(exc).__name__}']
    result, warnings = {}, []
    for node, value in zip(nodes, values):
        if value is None:
            continue
        try:
            snapshot = json.loads(value)
            if not isinstance(snapshot, dict) or snapshot.get('node') != node:
                raise ValueError('Snapshot identity mismatch')
            result[node] = snapshot
        except (ValueError, TypeError):
            warnings.append(f'{node}: invalid queue snapshot')
    return result, warnings


def get_telemetry(config, url=None, topology=None):
    if not url:
        return {}, ['Telemetry Redis address not configured']
    if config.get('format') == 'dky_cs':
        urls = [url] if isinstance(url, str) else url
        sources, warnings = [], []
        for index, address in enumerate(urls, 1):
            source = f'dky-cs-{index}'
            try:
                rows, issues = read_lists(database(address), config, topology, source=source)
                sources.append(rows)
                warnings.extend(issues)
                if not rows:
                    warnings.append(f'{source}: no fresh link telemetry')
            except (redis.RedisError, ValueError, TypeError, AttributeError) as exc:
                warnings.append(f'{source}: telemetry read failed: {type(exc).__name__}')
        return merge_rows(sources), warnings
    try:
        value = database(url).get(config['redis_key'])
        if value is None:
            return {}, ['Normalized telemetry key is missing']
        result = json.loads(value)
        if not isinstance(result, dict):
            raise ValueError('Expected JSON object')
        return result, []
    except (redis.RedisError, ValueError, TypeError) as exc:
        return {}, [f'Telemetry read failed: {type(exc).__name__}']


def index_links(rows, source=None):
    indexed, duplicate = {}, set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get('src'), str) or not isinstance(row.get('dst'), str):
            continue
        if source is not None and row['src'] != source:
            continue
        key = (row['src'], row['dst'])
        if key in indexed:
            duplicate.add(key)
        indexed[key] = row
    for key in duplicate:
        indexed.pop(key)
    return indexed


def fuse(topology, telemetry, queues, settings, now=None):
    now = time.time() if now is None else now
    defaults = settings['defaults']
    default_capacity = number(defaults['capacity_mbps'], minimum=1e-9)
    default_delay = number(defaults['delay_ms'])
    default_loss = number(defaults['loss_rate'], maximum=1)
    loss_weight = number(settings['loss_penalty_ms'])
    per_drop_bytes = number(settings.get('drop_penalty_bytes', 1500))
    metric_rows = index_links(telemetry.get('links', []))
    qrows, interface_rows = {}, {}
    for node, snapshot in queues.items():
        if (isinstance(snapshot, dict) and snapshot.get('node') == node and
                fresh(snapshot.get('timestamp'), now, settings['queue']['max_age_seconds'])):
            qrows.update(index_links(snapshot.get('links', []), node))
            for row in snapshot.get('links', []) if isinstance(snapshot.get('links'), list) else []:
                if isinstance(row, dict) and row.get('src') == node and isinstance(row.get('interface'), str):
                    interface_rows[(node,row['interface'])] = row

    graph = nx.DiGraph()
    graph.add_nodes_from((n['id'], dict(n)) for n in topology['nodes'])
    audit = []
    for edge in topology['links']:
        src, dst = edge['src'], edge['dst']
        if src not in graph or dst not in graph:
            raise ValueError('LSDB edge references an unknown node')
        record = metric_rows.get((src, dst), {})
        if not fresh(record.get('timestamp', telemetry.get('timestamp')), now,
                     settings['telemetry']['max_age_seconds']):
            record = {}
        fallbacks = {}
        def field(key, fallback, minimum=0, maximum=None):
            try:
                stamps = record.get('metric_timestamps')
                if isinstance(stamps, dict) and key in stamps and not fresh(stamps[key], now, settings['telemetry']['max_age_seconds']):
                    raise ValueError('Stale metric')
                return number(record.get(key), minimum, maximum)
            except (TypeError, ValueError):
                fallbacks[key] = fallback
                return fallback
        capacity = field('capacity_mbps', default_capacity, 1e-9)
        delay = field('delay_ms', default_delay)
        loss = field('loss_rate', default_loss, maximum=1)
        qrow = qrows.get((src, dst), {})
        # When FRR was unavailable, a node can still have a valid qdisc reading
        # with an unknown peer. The independently observed link resolves it.
        if not qrow and edge.get('local_iface'):
            observed = interface_rows.get((src,edge['local_iface']), {})
            if observed.get('dst') in (None,dst) and observed.get('measured') is True and observed.get('carrier') == 'up':
                qrow = dict(observed, dst=dst, queue_bytes=observed.get('raw_queue_bytes'), fallback_to_zero=False)
        try:
            if qrow.get('measured') is not True or qrow.get('fallback_to_zero') or qrow.get('carrier') != 'up':
                raise ValueError('Unmeasured queue')
            queue = number(qrow.get('queue_bytes'))
        except (ValueError, TypeError):
            queue = 0.0
            fallbacks['queue_bytes'] = 0
        # With a matching sample denominator, the loss-rate formulation is
        # equivalent to the original per-drop penalty. A rate without its
        # denominator cannot reconstruct the original number of drops.
        def window_penalty(rate, packets):
            rate = number(rate, maximum=1)
            packets = number(packets)
            if not packets.is_integer() or packets == 0 and rate != 0:
                raise ValueError('Invalid loss sample denominator')
            return round(rate*packets)*per_drop_bytes
        penalty_rate = None
        penalty_packets = None
        equivalent_loss_bytes = 0.0
        penalty_source = 'unavailable'
        try:
            if 'loss_rate' in fallbacks:
                raise ValueError('Missing telemetry loss rate')
            equivalent_loss_bytes = window_penalty(loss, record.get('loss_sample_packets'))
            penalty_rate, penalty_packets = loss, record['loss_sample_packets']
            penalty_source = 'telemetry-rate-window'
        except (ValueError, TypeError):
            if loss_weight > 0 and 'loss_rate' not in fallbacks:
                # Optional time-equivalent weight for telemetry that supplies only a rate.
                equivalent_loss_bytes = loss_weight * loss * max(1.0, capacity) * 1000 / 8
                penalty_rate = loss
                penalty_source = 'telemetry-fixed-weight'
            elif 'queue_bytes' not in fallbacks:
                try:
                    equivalent_loss_bytes = window_penalty(qrow.get('qdisc_loss_rate'), qrow.get('loss_sample_packets'))
                    penalty_rate, penalty_packets = qrow['qdisc_loss_rate'], qrow['loss_sample_packets']
                    penalty_source = 'qdisc-rate-window'
                except (ValueError, TypeError):
                    pass
        row = dict(src=src, dst=dst, capacity_mbps=capacity, delay_ms=delay, loss_rate=loss,
                   queue_bytes=queue, loss_penalty_bytes=equivalent_loss_bytes,
                   penalty_loss_rate=penalty_rate, penalty_sample_packets=penalty_packets,
                   loss_penalty_source=penalty_source,
                   solver_queue_bytes=queue+equivalent_loss_bytes, fallbacks=fallbacks)
        for key in ('metric_sources', 'metric_timestamps'):
            if isinstance(record.get(key), dict):
                row[key] = {k:v for k,v in record[key].items() if k not in fallbacks}
        graph.add_edge(src, dst, capacity=capacity, delay=delay, queue=row['solver_queue_bytes'],
                       queue_bytes=queue, loss_rate=loss, igp_metric=edge['igp_metric'])
        audit.append(row)
    return graph, audit


def validate_demands(demands, graph, classes):
    if not isinstance(demands, list):
        raise ValueError('demands must be a list')
    seen, result, skipped = set(), [], []
    for d in demands:
        if not isinstance(d, dict):
            skipped.append({'reason':'invalid demand object'}); continue
        try:
            flow_id = d['id']
            if not isinstance(flow_id, str) or not flow_id or flow_id in seen:
                raise ValueError('Invalid or duplicate flow ID')
            if d['src'] not in graph or d['dst'] not in graph or d['src'] == d['dst']:
                raise ValueError('Invalid or unavailable endpoints')
            if d['class'] not in classes:
                raise ValueError('Unknown traffic class')
            value = number(d['demand'], 1e-9)
            seen.add(flow_id)
            result.append(dict(d, demand=value))
        except (KeyError, TypeError, ValueError) as exc:
            skipped.append({'id': d.get('id'), 'reason':str(exc)})
    return result, skipped


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, default=ROOT/'config/controller_integrate.yaml')
    p.add_argument('--lsdb-file', help='Optional original FRR JSON snapshot for offline tests')
    p.add_argument('--feeder-controller', help='Local ground controller IPv6 address for feeder LSDB reads')
    add_feeder_arguments(p)
    p.add_argument('--telemetry-file', help='Optional normalized link metrics JSON')
    p.add_argument('--queues-file', help='Optional JSON object keyed by node ID')
    p.add_argument('--as-of', type=float, help='Optional epoch time used to validate snapshot freshness; required for post-run replay of captured queue evidence')
    p.add_argument('--demands-file', help='Optional demand JSON list; default is the configured empty list')
    p.add_argument('--output', type=Path, default=Path('/run/leo-te/plan.json'))
    args = p.parse_args()
    try:
        feeder = feeder_config(args)
        if feeder and not args.feeder_controller:
            raise ValueError('Feeder LSDB requires --feeder-controller')
        controller = unicast_ipv6(args.feeder_controller) if args.feeder_controller else None
    except ValueError as exc:
        p.error(str(exc))
    cfg = yaml.safe_load(args.config.read_text())
    as_of = time.time() if args.as_of is None else float(args.as_of)
    primary_warnings = []
    feeder_audit = {}
    try:
        if feeder and not args.lsdb_file:
            primary = read_feeder_topology(controller, feeder, cfg['topology'], feeder_audit)
        else:
            raw = read_json_file(args.lsdb_file) if args.lsdb_file else read_lsdb()
            primary = parse_lsdb(raw, **cfg['topology'])
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        primary = None
        primary_warnings.append(f'FRR LSDB unavailable: {exc}')
    if args.queues_file:
        queues, queue_warnings = read_optional_file(args.queues_file, dict, {}, 'Queue file')
    else:
        queues, queue_warnings = get_queues(primary or {'nodes':[]}, cfg['queue'],
                                           os.getenv('TE_QUEUE_REDIS_URL') or cfg['queue']['redis_url'] or local_queue_url(), all_nodes=True)
    independent = reconstruct_topology(queues, cfg['queue']['max_age_seconds'], now=as_of)
    topology, verification = compare_and_select(primary, independent)
    if feeder_audit:
        verification['feeder_lsdb'] = feeder_audit
    if args.telemetry_file:
        telemetry, warnings = read_optional_file(args.telemetry_file, dict, {}, 'Telemetry file')
    else:
        addresses = os.getenv('TE_METRICS_REDIS_URLS')
        urls = ([v.strip() for v in addresses.split(',') if v.strip()] if addresses else
                os.getenv('TE_METRICS_REDIS_URL') or cfg['telemetry'].get('redis_urls') or cfg['telemetry'].get('redis_url'))
        telemetry, warnings = get_telemetry(cfg['telemetry'], urls, topology)
    warnings += primary_warnings
    if not topology['nodes']:
        report = dict(status='WAITING_FOR_TOPOLOGY', generated_at=time.time(),
                      warnings=warnings+queue_warnings+topology['warnings'], topology=topology,
                      topology_verification=verification, demands=[], routes={}, link_metrics=[])
        write_json(args.output, report)
        print(json.dumps(report, ensure_ascii=False))
        return
    graph, audit = fuse(topology, telemetry, queues, cfg, now=as_of)
    solver = LyapunovSolver(args.config.parent/cfg['solver_config'])
    # This interface exports a complete physical path, not an SRH segment list.
    # The downstream task-1 executor owns SID encoding and its depth limit.
    solver.sid_compression = False
    solver.max_sid_depth = None
    if args.demands_file:
        requested, demand_warnings = read_optional_file(args.demands_file, list, [], 'Demand file')
        warnings += demand_warnings
    else:
        requested = cfg['demands']
    flows, skipped = validate_demands(requested, graph, solver.classes)
    solver_error = None
    try:
        routes = (solver.solve_lyapunov_mcf(graph, flows) or {}) if flows else {}
    except Exception as exc:
        routes = {}; solver_error = f'{type(exc).__name__}: {exc}'
        warnings.append(solver_error)
    missing = [f['id'] for f in flows if f['id'] not in routes]
    status = ('WAITING_FOR_DEMANDS' if not requested else 'SOLVER_ERROR' if solver_error else
              'PARTIAL_PLAN' if skipped or missing else 'PLAN_READY')
    report = dict(status=status, generated_at=time.time(), solver_input_as_of=as_of, topology=topology, link_metrics=audit,
                  topology_verification=verification,
                  fallback_links=sum(bool(row['fallbacks']) for row in audit),
                  warnings=warnings+queue_warnings+topology['warnings'],
                  loss_penalty_ms=cfg['loss_penalty_ms'], demands=flows, skipped_demands=skipped,
                  unplanned_demands=missing, routes=routes)
    write_json(args.output, report)
    print(json.dumps({'status':status, 'nodes':len(graph), 'links':graph.number_of_edges(),
                      'fallback_links':report['fallback_links'], 'routes':len(routes), 'output':str(args.output)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
