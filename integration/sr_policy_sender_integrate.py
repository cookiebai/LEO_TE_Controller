"""Publish computed node paths as the agreed six-field path.cmd JSON files."""

import argparse
import json
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from integration.lsdb_integrate import write_json

NO_PLAN = ('WAITING_FOR_DEMANDS', 'WAITING_FOR_TOPOLOGY', 'SOLVER_ERROR', 'WAITING_FOR_PLAN')


def build_policies(plan, priority=10):
    if not isinstance(priority, int) or isinstance(priority, bool) or priority < 0:
        raise ValueError('priority must be a nonnegative integer')
    if plan.get('status') not in ('PLAN_READY', 'PARTIAL_PLAN', *NO_PLAN):
        raise ValueError('Unrecognized plan status')
    if plan['status'] in NO_PLAN:
        return [], []
    demands = plan['demands']
    routes = plan['routes']
    edges = {(e['src'], e['dst']) for e in plan['topology']['links']}
    pair_counts = Counter((d['src'], d['dst']) for d in demands)
    id_counts = Counter(d['id'] for d in demands)
    policies, skipped = [], []
    for demand in demands:
        flow = demand['id']
        try:
            if not isinstance(flow, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', flow) or id_counts[flow] != 1:
                raise ValueError('Invalid or duplicate business ID')
            src, dst = demand['src'], demand['dst']
            if pair_counts[(src, dst)] != 1:
                raise ValueError('Multiple businesses share a source/destination; old interface supports one destination route')
            selected = routes.get(flow)
            if not isinstance(selected, list) or len(selected) != 1:
                raise ValueError('No single computed route for this business')
            path = selected[0]['path']
            if (not isinstance(path, list) or len(path) < 2 or path[0] != src or path[-1] != dst or
                    len(set(path)) != len(path) or not all(isinstance(n, str) and re.fullmatch(r'L\d{4}', n) for n in path)):
                raise ValueError('Computed path does not match the demand or node naming convention')
            if any((a,b) not in edges for a,b in zip(path, path[1:])):
                raise ValueError('Computed path contains an unadvertised directed link')
            policies.append(dict(biz_id='leo_te_'+flow, src=src, dst=dst, mode='end', priority=priority, via=path[1:]))
        except (ValueError, KeyError, TypeError) as exc:
            skipped.append(dict(flow_id=flow, reason=str(exc)))
    return policies, skipped


def path_state(policy, topology, now=None):
    """Verify a cached path against a fresh topology, distinguishing missing evidence."""
    now = time.time() if now is None else now
    try:
        if not -5 <= now-float(topology['read_at']) <= 60:
            return 'unknown'
        nodes = {n['id'] for n in topology['nodes']}
        edges = {(e['src'],e['dst']) for e in topology['links']}
        path = [policy['src'], *policy['via']]
        if len(path) < 2 or path[-1] != policy['dst']:
            return 'unknown'
        missing = [(a,b) for a,b in zip(path,path[1:]) if (a,b) not in edges]
        if not missing and set(path) <= nodes:
            return 'valid'
        # Only stop publishing on an absent adjacency when the current
        # topology is sufficiently authoritative; a missing node report alone
        # does not prove that the previously published path failed.
        if topology.get('complete') or (topology.get('source') == 'frr-isis-lsdb' and
                                         topology.get('checks_passed') and set(path) <= nodes):
            return 'invalid'
    except (KeyError, TypeError, ValueError):
        pass
    return 'unknown'


def write_policy(directory, policy):
    target = directory/(policy['biz_id']+'.json')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory,
                                         prefix='.leo-te-', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(policy, handle, ensure_ascii=False, separators=(',', ':'))
            handle.write('\n')
        temporary.chmod(0o644)
        temporary.replace(target)
        return str(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def publish(plan, directory, priority=10, previous=None):
    policies, skipped = build_policies(plan, priority)
    directory = Path(directory)
    written, reissued, retained, retired = [], [], [], []
    cache = dict(previous or {})
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        skipped.extend(dict(flow_id=p['biz_id'], reason=str(exc)) for p in policies)
        policies = []
    for policy in policies:
        try:
            written.append(write_policy(directory, policy))
            cache[policy['biz_id']] = policy
        except OSError as exc:
            skipped.append(dict(flow_id=policy['biz_id'], reason=str(exc)))
    updated = {Path(path).stem for path in written}
    demands = {'leo_te_'+d['id']: (d['src'],d['dst']) for d in plan.get('demands',[])
               if isinstance(d,dict) and isinstance(d.get('id'),str) and 'src' in d and 'dst' in d}
    for biz, policy in list(cache.items()):
        if biz in updated:
            continue
        if not isinstance(policy,dict) or policy.get('biz_id') != biz or not re.fullmatch(r'leo_te_[A-Za-z0-9_-]{1,80}',biz):
            continue
        target = directory/(biz+'.json')
        state = path_state(policy,plan.get('topology',{}))
        try:
            existing = json.loads(target.read_text()) if target.exists() else None
            if existing is not None and existing != policy:
                retained.append(dict(biz_id=biz, reason='externally changed file; left untouched'))
                continue
            if state == 'invalid':
                if existing is not None:
                    # Move only our own, unchanged file outside the watched *.json glob.
                    retired_file = directory/f'.{biz}.{time.time_ns()}.withdrawn'
                    target.replace(retired_file)
                cache.pop(biz,None)
                retired.append(dict(biz_id=biz,reason='cached path absent from current authoritative topology'))
                continue
            if (state == 'valid' and demands.get(biz) == (policy['src'],policy['dst']) and
                    not any((p['src'],p['dst']) == (policy['src'],policy['dst']) and p['biz_id'] != biz for p in policies)):
                reissued.append(write_policy(directory,policy))
            else:
                retained.append(dict(biz_id=biz,reason='topology unavailable/unverified' if state=='unknown' else 'no matching current demand'))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            skipped.append(dict(flow_id=biz,reason=str(exc)))
    if reissued and not written:
        status = 'PRIOR_POLICIES_REISSUED'
    elif reissued or skipped or retired:
        status = 'PARTIAL_EXPORT'
    else:
        status = (plan['status'] if plan['status'] in NO_PLAN else
                  'PARTIAL_EXPORT' if plan['status']=='PARTIAL_PLAN' else 'FILES_EXPORTED')
    return dict(status=status, source_plan_time=plan.get('generated_at'), directory=str(directory),
                files=written+reissued, count=len(written)+len(reissued), new_files=written,
                reissued_files=reissued, retained=retained, retired=retired, cached_policies=cache, skipped=skipped,
                execution_status='not_verified')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, default=Path('/run/leo-te/plan.json'))
    parser.add_argument('--output-dir', type=Path, default=Path('/path.cmd'))
    parser.add_argument('--priority', type=int, default=10)
    parser.add_argument('--report', type=Path, default=Path('/run/leo-te/policy-export.json'))
    parser.add_argument('--state', type=Path, default=Path('/run/leo-te/policy-state.json'))
    args = parser.parse_args()
    try:
        plan = json.loads(args.plan.read_text())
        previous = {}
        if args.state.is_file():
            try:
                state = json.loads(args.state.read_text())
                if state.get('directory') == str(args.output_dir.resolve()) and isinstance(state.get('policies'),dict):
                    previous = state['policies']
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        report = publish(plan, args.output_dir, args.priority, previous)
        write_json(args.state, dict(directory=str(args.output_dir.resolve()),policies=report['cached_policies']))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        report = dict(status='WAITING_FOR_PLAN', directory=str(args.output_dir), count=0,
                      files=[], skipped=[dict(reason=str(exc))], execution_status='not_verified')
    write_json(args.report, report)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
