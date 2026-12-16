"""Estimate a node's offset to the controller Redis without changing its clock."""

import json
import math
import time

from .redis_client import RedisConnection


def read_schedule(url, run_id):
    connection=RedisConnection(url,timeout=3)
    try:
        raw=connection.execute('GET',f'leo:throughput:{run_id}:clock')
        if raw is None:
            raise ValueError('Shared clock missing; publish the run schedule on the controller first')
        schedule=json.loads(raw)
        if schedule.get('format')!='leo-throughput-clock-v1' or schedule.get('run_id')!=run_id:
            raise ValueError('Shared clock run ID mismatch')
        start,end=float(schedule['start_at']),float(schedule['end_at'])
        warmup,duration=int(schedule['warmup']),int(schedule['duration'])
        if not math.isfinite(start) or not math.isfinite(end) or warmup<0 or not 1<=duration<=86400 or warmup+duration>86400 or abs(end-start-warmup-duration)>1e-3:
            raise ValueError('Invalid shared clock schedule')
        # Shortest round trip minimizes queuing error in midpoint estimation.
        samples=[]
        for _ in range(3):
            before=time.time(); monotonic=time.monotonic()
            seconds,micros=connection.execute('TIME')
            after=time.time(); elapsed=time.monotonic()-monotonic
            if abs((after-before)-elapsed)>.05:
                continue
            master=int(seconds)+int(micros)/1e6
            samples.append((elapsed, master-(before+after)/2))
        if not samples:
            raise ValueError('Local clock changed during synchronization')
        elapsed,offset=min(samples,key=lambda sample:sample[0])
        return {'run_id':run_id,'source':'redis','shared_start_at':start,'shared_end_at':end,
                'duration':duration,'warmup':warmup,'offset_seconds':offset,
                'uncertainty_seconds':elapsed/2,'local_start_at':start-offset}
    finally:
        connection.close()


def to_shared_time(result, clock):
    if result.get('run_id')!=clock['run_id']:
        raise ValueError('Clock and measurement run IDs differ')
    offset=clock['offset_seconds']
    result['local_start_at']=result['start_at']
    result['start_at']+=offset
    for window in result['windows']:
        window['start']+=offset
        window['end']+=offset
    result['clock_sync']=clock
    return result
