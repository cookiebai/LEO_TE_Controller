"""Field tests with explicit measured, degraded, and local-only evidence."""
import argparse
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import math
import signal
import sys
import time
import uuid
from types import SimpleNamespace

import networkx as nx

from python_te_solver.lyapunov_solver import LyapunovSolver
from . import discovery, metrics, policy, traffic, lab, helpers
from .common import APP, ROOT, call, inside, identity, locked, log, put, read, save, state


def thin(node):
    result = dict(node)
    result['document'] = {k: v for k, v in node.get('document', {}).items()
                          if k in ('self', 'neighbors', 'link_addr_pair', 'queues', 'queue_poll_s')}
    result.pop('frr_json', None);result.pop('raw', None)
    return result


def select(args, s):
    if s.get('policy') or (s.get('traffic') or {}).get('active'):
        raise ValueError('Undo the active test before changing selection')
    if any(c['status'] in ('pending', 'applied') for c in s['changes']):
        raise ValueError('Undo prepared resources before changing selection')
    if s.get('lab'):
        raise ValueError('Undo the isolated lab before selecting field nodes')
    nodes = discovery.scan(names=args.nodes, prefix=args.prefix, local=args.local)
    source, dest = args.src, args.dst
    if args.self:
        source = source or next(iter(nodes));dest = source
    fallback = None
    try:
        selection = discovery.choose(nodes, source, dest, args.src_ip, args.dst_ip)
    except ValueError as exc:
        if args.require_pair or args.src_ip or args.dst_ip or source or dest:
            raise
        key = next(iter(nodes))
        selection = discovery.choose(nodes, key, key)
        fallback = str(exc)
        print('LOCAL SELFTEST FALLBACK:', fallback, flush=True)
    if args.require_pair and selection['self_test']:
        raise ValueError('Cross-node verification was explicitly requested, but only a self-test endpoint is available')
    selected = list(nodes) if args.nodes or args.all else list(dict.fromkeys([selection['src'], selection['dst']]))
    busy = set()
    ports = inside(nodes[selection['dst']], ['cat', '/proc/net/udp', '/proc/net/udp6'], check=False)
    for line in ports.stdout.splitlines():
        try:busy.add(int(line.split()[1].rsplit(':', 1)[1], 16))
        except (ValueError, IndexError):pass
    seed = 30000+int(s['token'][:5], 16)%15000
    port = next(p for p in range(seed, seed+1024) if p not in busy)
    s.update(nodes={key: thin(nodes[key]) for key in selected}, selected=selected,
             selection=selection, rate_kbps=args.rate_kbps,
             port=port, selection_fallback=fallback,
             srv6=None, last_plan=None)
    save(s)
    print('SELECTED:', selection, flush=True)
    return s


def auto_select(s):
    parser = SimpleNamespace(nodes=None, prefix=None, local=False, src=None, dst=None,
        src_ip=None, dst_ip=None, self=False, require_pair=False, all=False, rate_kbps=1000)
    try:
        return select(parser, s)
    except Exception as exc:
        parser.local = True
        print('Docker discovery unavailable; explicit local-container fallback:', exc, flush=True)
        return select(parser, s)


def refresh(s):
    if not s.get('selection'):
        auto_select(s)
    for key, old in list(s['nodes'].items()):
        identity(old)
        s['nodes'][key] = thin(discovery.snapshot(old))
    sel = s['selection']
    for key, address in [(sel['src'], sel['src_ip']), (sel['dst'], sel['dst_ip'])]:
        if address not in {a['ip'] for a in s['nodes'][key]['addresses']}:
            raise ValueError(f'{key}: selected address disappeared; undo and reselect after node reconfiguration')
    save(s)
    graph, kind = discovery.planning_graph(s['nodes'], sel)
    report = dict(kind=kind, selected=s['selected'], selection=sel,
        nodes={key: dict(container=v['container'], logical_name=v['logical_name'], addresses=v['addresses'],
                        levels_seen=v['levels_seen']) for key, v in s['nodes'].items()},
        links=[dict(src=u, dst=v, **d) for u, v, d in graph.edges(data=True)],
        field_topology=not bool(s.get('lab')), isolated_lab=bool(s.get('lab')),
        limitations=[] if kind == 'observed-adjacency' else [
            'zero-hop local operation' if kind == 'local-zero-hop' else
            'Ping proves endpoint reachability; this graph does not claim physical links or hidden alternate paths'])
    put('topology.json', report)
    return graph, kind


def check(s, strict=False):
    graph, kind = refresh(s)
    sel = s['selection']
    pings = [discovery.ping(s['nodes'][sel['src']], sel['dst_ip'], source=sel['src_ip'])]
    if sel['src'] != sel['dst']:
        pings.append(discovery.ping(s['nodes'][sel['dst']], sel['src_ip'], source=sel['dst_ip']))
    put('ping.json', pings)
    connectivity_evidence = 'ICMP'
    if not all(p['passed'] for p in pings):
        # A saturated baseline can legitimately drop ICMP. Continue only with
        # fresh, token-validated receive counters from the SAME active test flow.
        flow = s.get('traffic') or {}
        if flow.get('active'):
            traffic.assert_alive(s)
            counters = traffic.read_counts(s)['server']
            end = counters['completed_seconds']
            recent = sum(counters['bytes_per_second'][max(0, end-3):end])
            if time.time()-counters['sampled_at'] <= 3 and recent > 0:
                connectivity_evidence = 'fresh-active-test-UDP; ICMP loss recorded'
            else:
                raise RuntimeError('ICMP failed and active test UDP has no fresh delivery; inspect ping.json')
        else:
            raise RuntimeError('Selected endpoints stopped being reachable; inspect ping.json')
    queues = metrics.collect(s, graph, strict=strict)
    report = dict(ready=True, mode='SELF_CHECK' if sel['self_test'] else 'ISOLATED_LAB' if s.get('lab') else 'FIELD_ENDPOINTS',
        topology=kind, node_count=len(s['nodes']), graph_nodes=len(graph), links=graph.number_of_edges(),
        real_metrics=queues['all_measured'], assumptions=any(r['assumptions'] for r in queues['links']),
        lsdb_available={k: bool(n.get('document')) for k, n in s['nodes'].items()},
        levels_seen={k: n['levels_seen'] for k, n in s['nodes'].items()},
        srv6=(s.get('srv6') or {}).get('ready', False), connectivity_evidence=connectivity_evidence)
    put('capabilities.json', report)
    print('CHECK READY:', json.dumps(report, ensure_ascii=False), flush=True)
    return graph, queues


def prepare(s, args):
    if not s.get('selection'):
        auto_select(s)
    helpers.ensure(s)
    graph, kind = refresh(s)
    q = policy.prepare_queues(s, graph, args.rate, args.delay)
    # The isolated triangle has an explicit 2Mbps bottleneck on A->B, with
    # 16Mbps alternatives, so the real algorithm has a measurable choice.
    if (s.get('lab') or {}).get('count') == 3:
        target = next((v for v in s['changes'] if v['kind'] == 'qdisc' and v['node'] == 'A' and v['interface'] == 'eth1' and v['status'] == 'applied'), None)
        if target:
            inside(s['nodes']['A'], ['tc', 'qdisc', 'change', 'dev', 'eth1', 'root', 'handle', target['handle'],
                'tbf', 'rate', '2mbit', 'burst', '32kb', 'latency', '100ms'])
            target['installed_fingerprint'] = policy.fingerprint(metrics.qdisc(s['nodes']['A'], 'eth1')['qdisc_json'])
            save(s)
    srv6 = policy.prepare_sids(s, graph) if not args.no_srv6 else dict(ready=False, reason='not requested')
    report = dict(queues=q, srv6=srv6, topology=kind)
    put('prepare.json', report)
    print('PREPARE:', json.dumps(report, ensure_ascii=False), flush=True)
    print('Existing IGP configuration and LSDB writers are preserved. Unavailable capabilities are recorded.', flush=True)
    return report


class BoundarySolver(LyapunovSolver):
    def solve_lyapunov_mcf(self, graph, flows):
        local = {f['id']: [dict(path=[f['src']], allocated_bw=f['demand'], weight_ratio=1.0,
                                objective=0.0, zero_hop=True)] for f in flows if f['src'] == f['dst']}
        remote = [f for f in flows if f['src'] != f['dst']]
        if remote:
            local.update(super().solve_lyapunov_mcf(graph, remote) or {})
        return local


def plan(s, strict=False):
    if s.get('policy'):
        raise ValueError('A policy is active; verify or undo it before generating another plan')
    graph, queues = check(s, strict)
    identifier = 'flex_'+uuid.uuid4().hex[:16]
    sel = s['selection']
    demand = dict(id=identifier, src=sel['src'], dst=sel['dst'], **{'class': 'class_2_embb'}, demand=s['rate_kbps'])
    solver = BoundarySolver(APP/'config/controller.yaml')
    solver.sid_compression = False  # field kernel executor installs one SID per physical hop
    result = solver.solve_lyapunov_mcf(graph, [demand])
    if not result or identifier not in result:
        raise ValueError('The project solver returned no path; the input snapshot is preserved')
    path = result[identifier][0]['path']
    data = dict(id=identifier, time=time.time(), demand=demand, path=path, solution=result,
        algorithm='project LyapunovSolver.solve_lyapunov_mcf + explicit zero-hop boundary adapter',
        solver_mode='zero-hop-boundary' if sel['self_test'] else 'original-project-numerical-solver',
        solver_sha256=hashlib.sha256((APP/'python_te_solver/lyapunov_solver.py').read_bytes()).hexdigest(),
        topology_kind=read('topology.json')['kind'], queues=queues,
        links=[dict(src=u, dst=v, **d) for u, v, d in graph.edges(data=True)],
        isolated_lab=bool(s.get('lab')))
    put('plan.json', data);put('plans/'+identifier+'.json', data)
    s['last_plan'] = identifier;save(s)
    print('ALGORITHM PASS:', ' -> '.join(path), 'input_measured=', queues['all_measured'],
          'solver_mode=', data['solver_mode'], flush=True)
    return data


def apply(s, mode='auto', strict=False):
    if s.get('policy'):
        raise ValueError('A policy is recorded; verify or undo it before applying another')
    if s.get('traffic') and s['traffic'].get('active'):
        traffic.assert_alive(s)
    data = plan(s, strict)
    if (s.get('traffic') or {}).get('active') and s['traffic'].get('network_fingerprint'):
        graph, _ = refresh(s);metrics.collect(s, graph, strict=strict)
        if network_fingerprint(s, graph) != s['traffic']['network_fingerprint']:
            raise ValueError('Topology or capacity/delay changed after baseline; no policy installed')
    owned = policy.apply_native(s, data) if mode == 'native' else policy.apply_kernel(s, data, mode)
    owned['requested_mode'] = mode;save(s)
    put('applied-policy.json', owned)
    print('APPLIED:', owned['mode'], 'plan=', owned['plan_id'], flush=True)
    return owned


def verify_once(s):
    if not s.get('policy'):
        raise ValueError('No policy; apply first')
    plan_data = read('plans/'+s['policy']['plan_id']+'.json')
    counters_before = policy.sid_counters(s, plan_data['path']) if s['policy']['mode'] == 'kernel-srv6' else {}
    existing = bool(s.get('traffic') and s['traffic'].get('active'))
    try:
        if not existing:
            traffic.start(s, max_seconds=45)
        proof = policy.verify_native(s) if s['policy']['mode'] == 'native' else policy.verify_kernel(s)
        delivered = traffic.window(s, duration=3, warmup=1, name='verify')
        policy.verify_native(s) if s['policy']['mode'] == 'native' else policy.verify_kernel(s)
        if not delivered['received_bytes'] or delivered['send_errors']:
            raise RuntimeError('Kernel policy is present, but test UDP delivery failed')
    finally:
        if not existing:
            traffic.stop(s)
    proof['udp'] = delivered
    if proof['mode'] == 'kernel-srv6':
        after = policy.sid_counters(s, plan_data['path'])
        deltas = {}
        for key, before in counters_before.items():
            end = after.get(key)
            if before is not None and end is not None:
                delta = int(end['packets'])-int(before['packets'])
                errors = int(end['errors'])-int(before['errors'])
                if delta <= 0 or errors:
                    raise ValueError(f'{key}: SID counters did not confirm successful real SRv6 processing')
                deltas[key] = dict(packets=delta, errors=errors)
        proof['sid_processing'] = dict(before=counters_before, after=after, deltas=deltas,
                                      all_counters_available=len(deltas) == len(counters_before))
    if s['selection']['self_test']:
        status = 'SELF_CHECK_PASS'
    elif proof['mode'] == 'native':
        status = 'NATIVE_POLICY_PASS'
    elif proof['mode'] == 'kernel-srv6':
        status = 'SRV6_KERNEL_PASS'
    else:
        status = 'IP_POLICY_PASS'
    proof.update(status=status, isolated_lab=bool(s.get('lab')), plan_id=s['policy']['plan_id'],
                 input_measured=read('plan.json')['queues']['all_measured'],
                 topology_kind=read('topology.json')['kind'])
    queue_report = read('plan.json')['queues']
    proof['queue_sources'] = sorted({q['source'] for q in queue_report['links']})
    proof['native_lsdb_queues'] = bool(queue_report['links']) and all(q['source'] == 'native-lsdb-queues' for q in queue_report['links'])
    proof['native_executor_verified'] = proof.get('native_ack') is not None
    proof['local_queue_measured'] = queue_report.get('local_queue', {}).get('measured')
    put('acceptance.json', proof)
    put('acceptances/'+s['policy']['plan_id']+'_'+str(int(time.time()*1000))+'.json', proof)
    print(status, 'kernel_matches=', proof['kernel_matches'], 'UDP_received_Mbps=', delivered['received_mbps'], flush=True)
    return proof


def verify(s):
    try:
        return verify_once(s)
    except Exception as exc:
        owned = s.get('policy') or {}
        if owned.get('mode') != 'kernel-srv6' or owned.get('requested_mode') != 'auto':
            raise
        failed = dict(time=time.time(), error=str(exc), policy=owned, kernel_proof=read('kernel-proof.json'))
        put('srv6-failed-attempt.json', failed)
        print('SRv6 DATA TEST FAILED:', exc, '; retaining evidence, rolling back only this policy, trying explicit IP policy.', flush=True)
        policy.undo_changes(s, only_policy=True)
        if (s.get('traffic') or {}).get('active'):
            time.sleep(2)  # let the same original stream recover before taking new counters
        apply(s, mode='ip')
        proof = verify_once(s)
        proof['srv6_attempt_failed'] = failed['error']
        proof['status'] = 'IP_POLICY_PASS'
        put('acceptance.json', proof)
        return proof


def baseline(s, duration=8, warmup=3):
    if s.get('traffic') and s['traffic'].get('active'):
        raise ValueError('Finish/abort the existing traffic session first')
    if s.get('policy'):
        policy.undo_changes(s, only_policy=True)
    graph, _ = check(s)
    traffic.start(s)
    s['traffic']['network_fingerprint'] = network_fingerprint(s, graph)
    save(s)
    s['traffic']['baseline'] = traffic.window(s, duration, warmup, 'baseline')
    save(s)
    print('BASELINE:', s['traffic']['baseline']['received_mbps'], 'Mbps; traffic STILL RUNNING', flush=True)


def network_fingerprint(s, graph):
    rows = sorted((u, v, a.get('interface'), a['capacity'], a['delay']) for u, v, a in graph.edges(data=True))
    body = dict(links=rows, selection=s['selection'], nodes={k: n.get('container_id', n.get('netns_inode'))
                                                         for k, n in s['nodes'].items()})
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def assert_network(s):
    graph, _ = refresh(s)
    metrics.collect(s, graph)
    expected = (s.get('traffic') or {}).get('network_fingerprint')
    if expected and network_fingerprint(s, graph) != expected:
        raise ValueError('Topology, endpoints, or capacity/netem delay changed since baseline; comparison is invalid')


def collect(s, all_nodes=False):
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
    destination = 'collections/'+stamp
    errors = []
    if all_nodes or not s.get('nodes'):
        try:
            nodes = discovery.scan(full=True)
        except Exception as exc:
            errors.append(str(exc))
            nodes = discovery.scan(local=True, full=True)
    else:
        nodes = {}
        for key, node in s['nodes'].items():
            try:
                nodes[key] = discovery.snapshot(node, full=True)
            except Exception as exc:
                errors.append(dict(node=key, error=str(exc)))
    for key, node in nodes.items():
        put(destination+'/'+hashlib.sha256(key.encode()).hexdigest()[:12]+'.json', node)
    for label, command in [('docker-version', ['docker', 'version']), ('docker-containers', ['docker', 'ps', '-a', '--no-trunc'])]:
        try:
            r = call(command, check=False)
            put(destination+'/'+label+'.json', dict(returncode=r.returncode, stdout=r.stdout, stderr=r.stderr))
        except Exception as exc:
            errors.append(str(exc))
    put(destination+'/summary.json', dict(time=time.time(), nodes=list(nodes), errors=errors,
        capabilities=read('capabilities.json'), latest_acceptance=read('acceptance.json'),
        current_state=dict(policy=s.get('policy'), selection=s.get('selection'), traffic=s.get('traffic'))))
    print('COLLECTED:', str(ROOT/destination), flush=True)
    return destination


def status(s):
    proof = read('acceptance.json')
    active = bool(s.get('policy') and s['policy'].get('installed'))
    summary = None
    if proof:
        summary = {k: proof.get(k) for k in ('status', 'mode', 'plan_id', 'kernel_matches', 'native_ack',
            'self_test', 'isolated_lab', 'input_measured', 'topology_kind', 'actual_sids', 'effective_for_test_udp',
            'queue_sources', 'native_lsdb_queues', 'native_executor_verified', 'local_queue_measured')}
        summary['received_mbps'] = proof.get('udp', {}).get('received_mbps')
    error = read('last-error.json')
    print(json.dumps(dict(selection=s.get('selection'), active_policy=s.get('policy'),
        active_traffic=bool((s.get('traffic') or {}).get('active')),
        acceptance=summary, acceptance_is_historical=bool(proof and (not active or proof['plan_id'] != s['policy']['plan_id'])),
        capabilities=read('capabilities.json'), last_error=error,
        last_error_is_historical=bool(error and proof and proof['time'] > error['time']),
        output=str(ROOT)), ensure_ascii=False, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description='Adaptive controller: actual interfaces, local/pair/multiple nodes, explicit evidence')
    sub = parser.add_subparsers(dest='action')
    for action in ('serve', 'help', 'status', 'results', 'undo', 'abort', 'verify', 'selftest'):
        sub.add_parser(action)
    for action in ('scan', 'collect'):
        p = sub.add_parser(action)
        if action == 'scan':
            p.add_argument('--nodes', nargs='+');p.add_argument('--prefix');p.add_argument('--local', action='store_true')
        else:
            p.add_argument('--all', action='store_true')
    p = sub.add_parser('select')
    p.add_argument('--nodes', nargs='+');p.add_argument('--prefix');p.add_argument('--local', action='store_true')
    p.add_argument('--src');p.add_argument('--dst');p.add_argument('--src-ip');p.add_argument('--dst-ip')
    p.add_argument('--self', action='store_true');p.add_argument('--require-pair', action='store_true')
    p.add_argument('--all', action='store_true');p.add_argument('--rate-kbps', type=float, default=1000)
    for action in ('check', 'queues', 'plan', 'apply', 'run'):
        p = sub.add_parser(action);p.add_argument('--strict-metrics', action='store_true')
        if action in ('apply', 'run'):
            p.add_argument('--mode', choices=['auto', 'srv6', 'ip', 'native'], default='auto')
        if action == 'run':
            p.add_argument('--throughput', action='store_true');p.add_argument('--duration', type=int, default=8)
            p.add_argument('--warmup', type=int, default=3);p.add_argument('--settle', type=int, default=3)
    p = sub.add_parser('prepare');p.add_argument('--rate', default='16mbit');p.add_argument('--delay', default='10ms')
    p.add_argument('--no-srv6', action='store_true')
    p = sub.add_parser('baseline');p.add_argument('--duration', type=int, default=8);p.add_argument('--warmup', type=int, default=3)
    p = sub.add_parser('te');p.add_argument('--settle', type=int, default=3)
    sub.add_parser('compare')
    p = sub.add_parser('lab');p.add_argument('--nodes', type=int, choices=[2, 3], default=3)
    p.add_argument('--ipv4', action='store_true')
    args = parser.parse_args()
    if args.action in (None, 'help'):
        parser.print_help();return
    if args.action == 'serve':
        ROOT.mkdir(parents=True, exist_ok=True)
        from pathlib import Path
        Path('/run/leo-te-role').write_text('control\n')
        print('FLEX controller ready. Commands: flex scan/select/check/prepare/plan/apply/verify/collect/undo', flush=True)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
        while True:
            time.sleep(30)
    for name in ('rate_kbps',):
        if hasattr(args, name) and (not math.isfinite(getattr(args, name)) or not 0 < getattr(args, name) <= 100000):
            parser.error('rate-kbps must be finite and in (0,100000]')
    for name in ('duration', 'warmup', 'settle'):
        if hasattr(args, name) and not (1 if name == 'duration' else 0) <= getattr(args, name) <= 120:
            parser.error(f'{name} is outside the supported short-test range')
    with locked():
        s = state()
        log('command', argv=sys.argv[1:])
        try:
            if args.action == 'scan':discovery.scan(args.nodes, args.prefix, args.local)
            elif args.action == 'select':select(args, s)
            elif args.action in ('check', 'queues'):check(s, args.strict_metrics)
            elif args.action == 'prepare':prepare(s, args)
            elif args.action == 'plan':plan(s, args.strict_metrics)
            elif args.action == 'apply':apply(s, args.mode, args.strict_metrics)
            elif args.action == 'verify':verify(s)
            elif args.action == 'baseline':baseline(s, args.duration, args.warmup)
            elif args.action == 'te':
                if not s.get('policy') or not (s.get('traffic') or {}).get('baseline'):
                    raise ValueError('baseline and apply must precede te')
                assert_network(s)
                proof = policy.verify_native(s) if s['policy']['mode'] == 'native' else policy.verify_kernel(s)
                s['traffic']['te'] = traffic.window(s, s['traffic']['baseline']['duration'], args.settle, 'te');save(s)
                policy.verify_native(s) if s['policy']['mode'] == 'native' else policy.verify_kernel(s)
                assert_network(s)
                print('TE:', s['traffic']['te']['received_mbps'], 'Mbps', flush=True)
            elif args.action == 'compare':
                assert_network(s)
                result = traffic.compare(s)
                print(json.dumps({k:v for k,v in result.items() if k not in ('before','after')}, ensure_ascii=False, indent=2), flush=True)
                traffic.stop(s);policy.undo_changes(s, only_policy=True)
                if result['status'] != 'VALID':
                    raise ValueError('Measurement validity failed; raw results are preserved')
            elif args.action in ('undo', 'abort'):
                traffic.stop(s);print(policy.undo_changes(s));helpers.cleanup(s);lab.cleanup(s)
                if not s.get('lab') and any(n.get('backend') == 'netns' for n in s['nodes'].values()):
                    s.update(nodes={}, selected=[], selection=None);save(s)
            elif args.action == 'collect':collect(s, args.all)
            elif args.action in ('status', 'results'):status(s)
            elif args.action == 'lab':lab.create(s, args.nodes, args.ipv4)
            elif args.action == 'selftest':
                p = SimpleNamespace(nodes=None, prefix=None, local=True, src=None, dst=None, src_ip=None,
                    dst_ip=None, self=True, require_pair=False, all=False, rate_kbps=1000)
                select(p, s)
                prepare(s, argparse.Namespace(rate='16mbit', delay='10ms', no_srv6=True))
                check(s);plan(s);apply(s, 'ip');verify(s);collect(s)
            elif args.action == 'run':
                collect(s);check(s, args.strict_metrics)
                prepare(s, argparse.Namespace(rate='16mbit', delay='10ms', no_srv6=False))
                if args.throughput:baseline(s, args.duration, args.warmup)
                apply(s, args.mode, args.strict_metrics);verify(s)
                if args.throughput:
                    assert_network(s)
                    s['traffic']['te'] = traffic.window(s, args.duration, args.settle, 'te');save(s)
                    assert_network(s)
                    result = traffic.compare(s);put('run-comparison.json', result)
                    print('COMPARISON:', result['status'], result['baseline_mbps'], result['te_mbps'],
                          result['improvement_percent'], flush=True)
                    traffic.stop(s);policy.undo_changes(s, only_policy=True)
                    if result['status'] != 'VALID':
                        raise ValueError('Measurement invalid; no improvement claim')
                collect(s)
        except BaseException as exc:
            put('last-error.json', dict(time=time.time(), action=args.action, error=str(exc)))
            log('error', action=args.action, error=str(exc))
            # Preserve routing evidence for inspection; scoped traffic is always stopped.
            try:traffic.stop(s)
            except Exception as stop_error:log('traffic-stop-error', error=str(stop_error))
            print('ERROR:', exc, '\nEvidence remains in /output. Next: flex collect; flex undo', file=sys.stderr, flush=True)
            raise


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt):
        raise SystemExit(1)
