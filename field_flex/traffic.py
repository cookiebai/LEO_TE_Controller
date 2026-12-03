import math
import statistics
import time
import hashlib
import uuid

from .common import APP, ROOT, call, identity, inside, put, save


def remote_dir(s):
    return '/tmp/leo-flex-' + s['token']


def install(node, s):
    directory = remote_dir(s)
    inside(node, ['mkdir', '-p', directory])
    source = str(APP / 'bin/flex-udp-probe')
    expected = hashlib.sha256((APP/'bin/flex-udp-probe').read_bytes()).hexdigest()
    previous = inside(node, ['sha256sum', directory+'/probe'], check=False)
    if previous.returncode == 0 and previous.stdout.split()[0] == expected:
        return directory+'/probe'
    temporary = directory+'/probe.new'
    if node.get('backend', 'docker') == 'docker':
        call(['docker', 'cp', source, (node.get('tool_container_id') or node.get('container_id') or node['container']) + ':' + temporary])
    else:
        inside(node, ['cp', source, temporary])
    inside(node, ['chmod', '755', temporary])
    inside(node, ['mv', '-f', temporary, directory+'/probe'])
    return directory+'/probe'


def process_alive(node, record):
    r = inside(node, ['sh', '-c', 'test -r /proc/"$1"/cmdline && tr "\\000" " " < /proc/"$1"/cmdline',
                      'flex', str(record['pid'])], check=False)
    return r.returncode == 0 and record['binary'] in r.stdout and record['output'] in r.stdout


def start(s, max_seconds=900):
    if s.get('traffic') and s['traffic'].get('active'):
        raise ValueError('This continuous traffic session is already active')
    sel = s['selection']
    start_at = math.ceil(time.time()) + 5
    flow = dict(active=True, start_at=start_at, max_seconds=max_seconds,
                rate_kbps=s['rate_kbps'], port=s['port'], records=[], created_at=time.time(), session_id=uuid.uuid4().hex)
    s['traffic'] = flow;save(s)
    try:
        for role, key in [('server', sel['dst']), ('client', sel['src'])]:
            node = s['nodes'][key];identity(node)
            binary = install(node, s)
            output = remote_dir(s) + f'/{int(start_at)}-{role}.json'
            args = [binary, role, '--port', str(s['port']), '--family', str(sel['family']),
                    '--duration', str(max_seconds), '--start-at', str(start_at), '--output', output,
                    '--session', flow['session_id']]
            if role == 'client':
                args += ['--dst', sel['dst_ip'], '--src', sel['src_ip'], '--rate-kbps', str(s['rate_kbps']),
                         '--source-port', '0', '--payload', '512']
            record = dict(role=role, node=key, binary=binary, output=output, pid=None)
            flow['records'].append(record);save(s)
            pid = inside(node, ['sh', '-c', 'out=$1; shift; nohup "$@" >"$out.log" 2>&1 < /dev/null & echo $!',
                                'flex', output] + args).strip()
            record['pid'] = int(pid);save(s)
        deadline = start_at+3
        while time.time() < deadline:
            ready = True
            for r in flow['records']:
                if not process_alive(s['nodes'][r['node']], r):
                    error = inside(s['nodes'][r['node']], ['cat', r['output']+'.log'], check=False)
                    raise RuntimeError('UDP probe stopped: '+error.stdout+error.stderr)
                result = inside(s['nodes'][r['node']], ['test', '-s', r['output']], check=False)
                ready &= result.returncode == 0
            if ready:
                counters = read_counts(s)
                s['source_port'] = counters['client']['local_port']
                flow['source_port'] = s['source_port'];save(s)
                return flow
            time.sleep(.2)
        raise RuntimeError('UDP probe did not publish startup counters')
    except BaseException:
        stop(s)
        raise


def assert_alive(s):
    flow = s.get('traffic')
    if not flow or not flow.get('active'):
        raise ValueError('No active continuous traffic session; baseline first')
    for r in flow['records']:
        if not process_alive(s['nodes'][r['node']], r):
            raise RuntimeError('A recorded traffic process ended; do not compare different runs')
    return flow


def read_counts(s):
    import json
    result = {}
    for r in s['traffic']['records']:
        node = s['nodes'][r['node']]
        result[r['role']] = json.loads(inside(node, ['cat', r['output']]))
    return result


def window(s, duration=8, warmup=3, name='sample'):
    flow = assert_alive(s)
    offset = max(0, math.ceil(time.time()-flow['start_at'])) + warmup
    end = offset+duration
    if end+3 >= flow['max_seconds']:
        raise ValueError('Traffic deadline is too close; end this session and begin a new baseline')
    print(f'UDP window {name}: warmup/settle={warmup}s duration={duration}s; same sender and receiver remain active', flush=True)
    while time.time() < flow['start_at']+end+1.2:
        time.sleep(min(.3, max(.01, flow['start_at']+end+1.2-time.time())))
    assert_alive(s)
    deadline = time.time()+5
    while True:
        counts = read_counts(s)
        if all(v['completed_seconds'] >= end for v in counts.values()):
            break
        if time.time() > deadline:
            raise RuntimeError('Incomplete UDP counter window')
        time.sleep(.2)
    for value in counts.values():
        if abs(value['start_at']-flow['start_at']) > .001:
            raise ValueError('Probe epoch changed')
    client, server = counts['client'], counts['server']
    sent = client['bytes_per_second'][offset:end]
    received = server['bytes_per_second'][offset:end]
    sent_mbps = sum(sent)*8/duration/1e6
    received_mbps = sum(received)*8/duration/1e6
    avg = statistics.mean(received)
    cv = statistics.pstdev(received)/avg if avg else None
    errors = sum(client['errors_per_second'][offset:end])
    answer = dict(start_at=flow['start_at'], offset=offset, duration=duration,
        sender_pids=[r['pid'] for r in flow['records']], sent_mbps=sent_mbps, received_mbps=received_mbps,
        received_bytes=sum(received), receive_cv=cv, send_errors=errors,
        offered_load_error=abs(sent_mbps-flow['rate_kbps']/1000)/(flow['rate_kbps']/1000),
        delivery_fraction=sum(received)/sum(sent) if sum(sent) else None, raw=counts)
    put(f'traffic/{name}.json', answer)
    put(f'sessions/{int(flow["start_at"])}/{name}.json', answer)
    return answer


def stop(s):
    flow = s.get('traffic')
    if not flow or not flow.get('active'):
        return
    failures = []
    for r in reversed(flow['records']):
        if not r.get('pid'):
            continue
        node = s['nodes'][r['node']]
        try:
            identity(node)
            if process_alive(node, r):
                inside(node, ['kill', '-TERM', str(r['pid'])])
                deadline = time.time()+3
                while process_alive(node, r) and time.time() < deadline:
                    time.sleep(.1)
                if process_alive(node, r):
                    raise RuntimeError('Owned probe did not exit after TERM')
            # Never kill by process name or scan unrelated /tmp directories.
        except Exception as exc:
            failures.append(dict(node=r['node'], pid=r['pid'], error=str(exc)))
    flow['active'] = bool(failures);flow['stopped_at'] = time.time();flow['stop_errors'] = failures
    save(s)
    if failures:
        raise RuntimeError('Scoped traffic cleanup incomplete; inspect state.json')


def compare(s):
    flow = assert_alive(s)
    before, after = flow.get('baseline'), flow.get('te')
    if not before or not after:
        raise ValueError('Complete baseline, apply, and te before compare')
    load_delta = abs(before['sent_mbps']-after['sent_mbps'])/before['sent_mbps'] if before['sent_mbps'] else None
    valid = (before['start_at'] == after['start_at'] and before['sender_pids'] == after['sender_pids'] and
        load_delta is not None and load_delta <= .02 and
        all(p['send_errors'] == 0 and p['offered_load_error'] <= .02 and
            p['receive_cv'] is not None and p['receive_cv'] <= .1 and
            p['delivery_fraction'] is not None and p['delivery_fraction'] <= 1.02 for p in (before, after)))
    result = dict(status='VALID' if valid else 'INVALID_MEASUREMENT', baseline_mbps=before['received_mbps'],
        te_mbps=after['received_mbps'], offered_load_delta=load_delta,
        improvement_percent=(after['received_mbps']/before['received_mbps']-1)*100 if before['received_mbps'] else None,
        same_continuous_processes=True, self_test=s['selection']['self_test'],
        measurement='receiver UDP payload bytes, not ping throughput',
        before=before, after=after, policy=s.get('policy'))
    put('comparison.json', result)
    put('comparisons/'+str(int(flow['start_at']))+'.json', result)
    return result
