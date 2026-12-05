from abort_request import request_abort
import json, os, re, subprocess, time
from pathlib import Path
ROOT=Path(__file__).resolve().parent
GROUP=Path('/host-cgroup/bxr1200.slice/bxr1200-20261121d.slice')
ADMISSION=json.loads((ROOT/'resource-admission.json').read_text()) if (ROOT/'resource-admission.json').exists() else {}
RELAX_NET=bool(ADMISSION.get('relax_net_guard'))
previous=None; bad=0; started=time.time()
def read(name):
 try:return (GROUP/name).read_text()
 except OSError:return None
def freeze(reasons):
 request_abort(ROOT,json.dumps(dict(time=time.time(),reasons=reasons)))
 try:(GROUP/'cgroup.freeze').write_text('1')
 except OSError as exc:(ROOT/'freeze-error.txt').write_text(repr(exc))
 (ROOT/'guard-triggered.json').write_text(json.dumps(dict(time=time.time(),reasons=reasons,cgroup_events=read('cgroup.events'))))
# Verify freeze/thaw while only the trial's idle keeper exists.
(GROUP/'cgroup.freeze').write_text('1'); time.sleep(.1)
assert 'frozen 1' in read('cgroup.events')
(GROUP/'cgroup.freeze').write_text('0')
(ROOT/'guard-selftest.json').write_text(json.dumps(dict(time=time.time(),freeze_thaw_verified=True,parent=str(GROUP))))
with (ROOT/'connection-guard.jsonl').open('a',buffering=1) as out:
 while not (ROOT/'stop-guard').exists():
  reasons=[]; row=dict(time=time.time())
  try:
   result=subprocess.run(['ss','-tin','state','established','( sport = :22 )'],capture_output=True,text=True,timeout=3)
   rtts=[float(v) for v in re.findall(r'\brtt:([0-9.]+)/',result.stdout)]
   row['ssh_rtt_ms']=max(rtts) if rtts else None
   row['ssh_connections']=len(rtts)
   if not RELAX_NET:
    if not rtts or max(rtts)>250:reasons.append('SSH connections missing or RTT above 250ms')
    result=subprocess.run(['tailscale','ping','--c','1','--timeout','3s','100.75.217.62'],capture_output=True,text=True,timeout=5)
    match=re.search(r'in ([0-9.]+)ms',result.stdout)
    row['peer_ping_ms']=float(match[1]) if match else None
    if result.returncode or not match or float(match[1])>250:reasons.append('remote tunnel probe degraded')
   totals=[]
   for line in Path('/proc/stat').read_text().splitlines():
    if re.match(r'cpu(?:[0-9]|1[0-5]) ',line):
     v=list(map(int,line.split()[1:]));totals.append((sum(v[:8]),v[3]+v[4]))
   current=tuple(map(sum,zip(*totals)))
   if previous:
    row['reserved_cpu_busy_fraction']=1-(current[1]-previous[1])/max(1,current[0]-previous[0])
    if not RELAX_NET and row['reserved_cpu_busy_fraction']>.85:reasons.append('reserved P cores above 85%')
   previous=current
   memory={line.split(':')[0]:int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()}
   row['available_gib']=memory['MemAvailable']/1048576
   row['disk_free_gib']=os.statvfs(ROOT).f_bavail*os.statvfs(ROOT).f_frsize/2**30
   if row['available_gib']<8:reasons.append('host memory headroom below 8GiB')
   if row['disk_free_gib']<12:reasons.append('disk headroom below 12GiB')
   row['parent']={name:read(name) for name in ['cpu.stat','cpu.pressure','memory.current','memory.events','pids.current','cgroup.events']}
   events=row['parent']['memory.events'] or ''
   if any(int(v)>0 for k,v in re.findall(r'(oom|oom_kill) (\d+)',events)):reasons.append('trial cgroup OOM')
   if time.time()-started>10800 and not (ROOT/'cleanup-state.json').exists():reasons.append('180-minute trial safety deadline')
  except Exception as exc:
   row['error']=repr(exc);reasons.append('guard observation failed')
  bad=bad+1 if reasons else 0
  row.update(reasons=reasons,consecutive_bad=bad);out.write(json.dumps(row)+'\n')
  tmp=ROOT/'guard-latest.tmp';tmp.write_text(json.dumps(row));os.replace(tmp,ROOT/'guard-latest.json')
  if bad>=3:
   freeze(reasons);break
  time.sleep(5)
