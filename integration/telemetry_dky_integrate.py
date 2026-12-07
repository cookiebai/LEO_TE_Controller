"""Read task-3 dky-cs Redis lists without changing their contents."""

import math
import re
import time

import redis


KEY = re.compile(r'data:ts(\d+):(\d+):(\d+):(delay|loss)')
FIELDS = {'delay': 'delay_ms', 'loss': 'loss_rate'}


def node_name(value):
    """DKY numeric ID 10104 corresponds to FRR node L0104."""
    if not re.fullmatch(r'1\d{4}', value):
        return None
    ring, satellite = int(value[1:3]), int(value[3:5])
    return f'L{ring:02d}{satellite:02d}' if ring and satellite else None


def node_number(value):
    if not isinstance(value, str) or not re.fullmatch(r'L\d{4}', value):
        return None
    result = '1' + value[1:]
    return result if node_name(result) else None


def parse_key(key):
    match = KEY.fullmatch(key)
    if not match:
        return None
    ts, head, tail, metric = match.groups()
    src, dst = node_name(head), node_name(tail)
    if not src or not dst or src == dst:
        return None
    return src, dst, FIELDS[metric], int(ts)


def latest_sample(values, field, now, max_age):
    """Use timestamps, not list order or time-slice number, to choose data."""
    latest = None
    for value in values:
        try:
            stamp, measurement = map(float, value.split(','))
            if not math.isfinite(stamp) or not math.isfinite(measurement):
                continue
            if not -5 <= now-stamp <= max_age or measurement < 0:
                continue
            if field == 'loss_rate' and measurement > 1:
                continue
            if latest is None or stamp >= latest[0]:
                latest = (stamp, measurement)
        except (ValueError, TypeError, AttributeError):
            continue
    return latest


def read_lists(client, settings, topology=None, now=None, source='dky-cs'):
    """Return newest valid measurement for each directed link and metric."""
    now = time.time() if now is None else now
    max_age = float(settings['max_age_seconds'])
    if not math.isfinite(max_age) or max_age <= 0:
        raise ValueError('Invalid telemetry freshness window')
    selected = {(e['src'], e['dst']) for e in topology['links']} if topology is not None else None
    if selected == set():
        return [], []
    timeslice = settings.get('timeslice')
    if timeslice is not None:
        if isinstance(timeslice, bool) or not re.fullmatch(r'\d+', str(timeslice)):
            raise ValueError('Invalid DKY timeslice')
        timeslice = int(timeslice)
    # With a fixed time slice and known topology, avoid scanning historical keys.
    if timeslice is not None and selected is not None:
        keys = (f'data:ts{timeslice}:{node_number(a)}:{node_number(b)}:{metric}'
                for a,b in sorted(selected) if node_number(a) and node_number(b) for metric in FIELDS)
    else:
        pattern = 'data:ts*' if timeslice is None else f'data:ts{timeslice}:*'
        keys = client.scan_iter(match=pattern, count=1000)

    rows, batch, errors = {}, [], 0

    def read_batch():
        nonlocal errors
        pipe = client.pipeline(transaction=False)
        for key, _ in batch:
            pipe.lrange(key, -5, -1)
        for (key, (src, dst, field, ts)), values in zip(batch, pipe.execute(raise_on_error=False)):
            if isinstance(values, redis.RedisError):
                errors += 1
                continue
            sample = latest_sample(values, field, now, max_age)
            if sample is None:
                continue
            stamp, measurement = sample
            row = rows.setdefault((src,dst), {'src':src, 'dst':dst, 'metric_timestamps':{}, 'metric_sources':{}})
            if stamp >= row['metric_timestamps'].get(field, -math.inf):
                row[field] = measurement
                row['metric_timestamps'][field] = stamp
                row['metric_sources'][field] = {'source':source, 'timeslice':ts}
                row['timestamp'] = max(row['metric_timestamps'].values())
        batch.clear()

    warnings = []
    try:
        for key in keys:
            parsed = parse_key(key)
            if parsed and (selected is None or parsed[:2] in selected):
                batch.append((key,parsed))
                if len(batch) >= 256:
                    read_batch()
        if batch:
            read_batch()
    except redis.RedisError as exc:
        warnings.append(f'{source}: interrupted Redis read: {type(exc).__name__}; keeping received samples')
    if errors:
        warnings.append(f'{source}: {errors} unreadable Redis lists')
    return list(rows.values()), warnings


def merge_rows(sources):
    """Merge independent control stations by newest field timestamp."""
    merged = {}
    for rows in sources:
        for row in rows:
            target = merged.setdefault((row['src'], row['dst']), {'src':row['src'], 'dst':row['dst'],
                                                                 'metric_timestamps':{}, 'metric_sources':{}})
            for field, stamp in row['metric_timestamps'].items():
                if stamp >= target['metric_timestamps'].get(field, -math.inf):
                    target[field] = row[field]
                    target['metric_timestamps'][field] = stamp
                    target['metric_sources'][field] = row['metric_sources'][field]
            target['timestamp'] = max(target['metric_timestamps'].values())
    return {'links':list(merged.values())}
