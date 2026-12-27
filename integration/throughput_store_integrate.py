"""Collect node throughput evidence from the existing task-4 Redis, per run."""

import argparse
import json
import os
import re
import math
from pathlib import Path

import redis

if __package__:
    from .queue_db_integrate import redis_client, local_queue_url
    from .lsdb_integrate import write_json
else:
    from queue_db_integrate import redis_client, local_queue_url
    from lsdb_integrate import write_json

FORMAT = 'leo-throughput-sample-v1'


def token(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,96}', value) or value in ('.', '..'):
        raise ValueError('Invalid run, node or flow identifier')
    return value


def sync_run(client, run_id, duration, warmup=0, lead_seconds=30, baseline_seconds=None, te_seconds=None):
    """Publish one immutable measurement schedule on the controller clock."""
    run_id = token(run_id)
    if not 1 <= duration <= 86400 or warmup < 0 or duration+warmup > 86400:
        raise ValueError('Invalid duration or warmup')
    if not math.isfinite(lead_seconds) or not 1 <= lead_seconds <= 3600:
        raise ValueError('Invalid lead-seconds')
    if (baseline_seconds is None) != (te_seconds is None):
        raise ValueError('Continuous runs require both baseline-seconds and te-seconds')
    if baseline_seconds is not None and (min(baseline_seconds,te_seconds)<1 or baseline_seconds+te_seconds>=duration):
        raise ValueError('Total duration must allow both measurements and a transition interval')
    seconds, micros = client.time()
    now = int(seconds)+int(micros)/1e6
    key = f'leo:throughput:{run_id}:clock'
    start = now+lead_seconds
    schedule = {'format':'leo-throughput-clock-v1','run_id':run_id,'clock':'redis',
                'start_at':start,'end_at':start+warmup+duration,
                'duration':duration,'warmup':warmup}
    if baseline_seconds is not None:
        schedule['phases']={'baseline_start_at':start+warmup,'baseline_end_at':start+warmup+baseline_seconds,
                            'baseline_seconds':baseline_seconds,'te_seconds':te_seconds}
    if client.set(key,json.dumps(schedule,separators=(',',':')),nx=True):
        return schedule
    existing=json.loads(client.get(key))
    if (existing.get('format') != schedule['format'] or existing.get('run_id') != run_id or
            existing.get('duration') != duration or existing.get('warmup') != warmup or
            (existing.get('phases') is None) != (baseline_seconds is None) or
            (baseline_seconds is not None and (existing['phases']['baseline_seconds']!=baseline_seconds or existing['phases']['te_seconds']!=te_seconds)) or
            existing.get('start_at',0)<=now):
        raise ValueError('Run ID already exists with another or expired time; use a new run ID')
    return existing


def mark_te(client,run_id,settle_seconds=3):
    run_id=token(run_id)
    if not math.isfinite(settle_seconds) or not 0<=settle_seconds<=3600:
        raise ValueError('Invalid settle-seconds')
    raw=client.get(f'leo:throughput:{run_id}:clock')
    if not raw:
        raise ValueError('Missing continuous run schedule')
    schedule=json.loads(raw)
    phases=schedule.get('phases')
    if not phases or schedule.get('run_id')!=run_id:
        raise ValueError('Not a continuous measurement run')
    key=f'leo:throughput:{run_id}:te-window'
    existing=client.get(key)
    if existing:
        return json.loads(existing)
    seconds,micros=client.time();now=int(seconds)+int(micros)/1e6
    if now<phases['baseline_end_at']:
        raise ValueError('Baseline window has not completed')
    start=schedule['start_at']+math.ceil(now+settle_seconds-schedule['start_at'])
    end=start+phases['te_seconds']
    if end>schedule['end_at']:
        raise ValueError('Insufficient time remaining for a full TE window; use a new run')
    window={'run_id':run_id,'start_at':start,'end_at':end,'marked_at':now,'settle_seconds':settle_seconds}
    if client.set(key,json.dumps(window,separators=(',',':')),nx=True):
        return window
    return json.loads(client.get(key))


def collect(client, run_id, directory):
    """Reject mixed runs and conflicting duplicate samples; allow missing reports."""
    run_id = token(run_id)
    key = f'leo:throughput:{run_id}:raw'
    entries = client.lrange(key, 0, -1)
    accepted, conflicts, rejected = {}, set(), []
    for index, entry in enumerate(entries):
        try:
            item = json.loads(entry)
            if not isinstance(item, dict) or item.get('format') != FORMAT or item.get('run_id') != run_id:
                raise ValueError('Unexpected format or run ID')
            flow, node = token(item.get('flow_id')), token(item.get('node'))
            role = item.get('measurement_role')
            if role not in ('tx', 'rx') or not isinstance(item.get('windows'), list) or not item['windows']:
                raise ValueError('Missing measurement role or windows')
            identity = (flow, role)
            if identity in conflicts:
                continue
            if identity in accepted and accepted[identity] != item:
                conflicts.add(identity)
                accepted.pop(identity)
                continue
            accepted[identity] = item
        except (ValueError, TypeError) as exc:
            rejected.append({'index': index, 'reason': str(exc)})

    # Use a new directory for each collection. Recollecting must not mix old
    # evidence with the current snapshot if list contents have changed.
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    evidence = directory/'evidence'
    evidence.mkdir()
    files = []
    for (flow, role), item in sorted(accepted.items()):
        path = evidence/f'{flow}.{role}.json'
        write_json(path, item)
        files.append(str(path))
    report = {'status': 'EMPTY' if not entries else 'PARTIAL' if conflicts or rejected else 'COLLECTED',
              'run_id': run_id, 'redis_key': key, 'entries': len(entries),
              'evidence_count': len(files), 'tx_count': sum(role == 'tx' for _,role in accepted),
              'rx_count': sum(role == 'rx' for _,role in accepted), 'evidence_dir': str(evidence),
              'files': files, 'conflicts': [{'flow_id': flow, 'role': role} for flow,role in sorted(conflicts)],
              'rejected': rejected, 'measurement_validity': 'not_verified'}
    for label,suffix in [('clock','clock'),('te_window','te-window')]:
        metadata=client.get(f'leo:throughput:{run_id}:{suffix}')
        if isinstance(metadata,(str,bytes)):
            report[label]=json.loads(metadata)
    write_json(directory/'collect-manifest.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['collect','sync','mark-te'])
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--output-dir', type=Path, help='New directory for this collection')
    parser.add_argument('--duration', type=int, help='Shared measurement seconds')
    parser.add_argument('--total-duration',type=int,help='Maximum complete traffic duration including warmup')
    parser.add_argument('--warmup', type=int, default=0)
    parser.add_argument('--lead-seconds', type=float, default=30)
    parser.add_argument('--baseline-seconds',type=int)
    parser.add_argument('--te-seconds',type=int)
    parser.add_argument('--settle-seconds',type=float,default=3)
    parser.add_argument('--redis-url', default=os.getenv('TE_THROUGHPUT_REDIS_URL') or os.getenv('TE_QUEUE_REDIS_URL'))
    args = parser.parse_args()
    url = args.redis_url or local_queue_url()
    if not url:
        parser.error('Queue Redis is not configured')
    if args.action=='collect' and args.output_dir is None:
        parser.error('collect requires --output-dir')
    if args.action=='sync':
        if (args.duration is None)==(args.total_duration is None):
            parser.error('sync requires exactly one of --duration or --total-duration')
        if args.total_duration is not None:
            args.duration=args.total_duration-args.warmup
    try:
        client = redis_client(url, decode_responses=True, socket_timeout=5, socket_connect_timeout=3)
        try:
            if args.action=='collect': report=collect(client,args.run_id,args.output_dir)
            elif args.action=='mark-te': report=mark_te(client,args.run_id,args.settle_seconds)
            else: report=sync_run(client,args.run_id,args.duration,args.warmup,args.lead_seconds,args.baseline_seconds,args.te_seconds)
        finally:
            client.close()
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except (OSError, ValueError, redis.RedisError) as exc:
        parser.exit(1, f'Throughput collection failed: {type(exc).__name__}\n')


if __name__ == '__main__':
    main()
