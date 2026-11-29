import json
import os
from pathlib import Path
import subprocess
import time

ROOT = Path(__file__).resolve().parent
SELECT = {'pswpin', 'pswpout', 'pgmajfault', 'oom_kill', 'nr_free_pages',
          'nr_dirty', 'nr_writeback', 'pgscan_kswapd', 'pgscan_direct',
          'pgsteal_kswapd', 'pgsteal_direct', 'allocstall_normal'}

def text(path):
    try:
        return Path(path).read_text()
    except OSError as exc:
        return str(exc)

with (ROOT / 'host-samples.jsonl').open('a', buffering=1) as output:
    while not (ROOT / 'stop-monitor').exists():
        try:
            mem = {r.split(':')[0]: int(r.split()[1]) for r in text('/proc/meminfo').splitlines()}
            vm = {r.split()[0]: int(r.split()[1]) for r in text('/proc/vmstat').splitlines()
                  if r.split()[0] in SELECT}
            q = subprocess.run(['docker', 'ps', '-a', '--format', '{{.Names}}\t{{.State}}'],
                               capture_output=True, text=True, timeout=15)
            states = {}
            for line in q.stdout.splitlines():
                name, state = line.split('\t')
                kind = 'opensn' if name.startswith(('Satellite_', 'GroundStation_')) else 'other'
                key = kind + '_' + state
                states[key] = states.get(key, 0) + 1
            row = dict(time=time.time(), mem_kib=mem, vmstat=vm,
                       cpu_stat=text('/proc/stat'), load=text('/proc/loadavg'),
                       psi={kind: text('/proc/pressure/' + kind) for kind in ['cpu', 'memory', 'io']},
                       diskstats=text('/proc/diskstats'), softnet=text('/proc/net/softnet_stat'),
                       docker_states=states, disk_free_bytes=os.statvfs(ROOT).f_bavail * os.statvfs(ROOT).f_frsize)
            output.write(json.dumps(row) + '\n')
        except Exception as exc:
            output.write(json.dumps(dict(time=time.time(), error=repr(exc))) + '\n')
        time.sleep(10)
