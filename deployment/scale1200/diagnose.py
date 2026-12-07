"""Low-rate evidence collector in the control container, never in guard."""
import collections,json,os,time
from pathlib import Path
ROOT=Path(__file__).resolve().parent;CG='/bxr1200.slice/bxr1200-20261121d.slice/';HZ=os.sysconf('SC_CLK_TCK')
def read(p):
 try:return Path(p).read_text()
 except OSError:return None

def roles():
 rows={};threads=[]
 for p in Path('/proc').glob('[0-9]*'):
  try:
   role=(p/'comm').read_text().strip()
   if role not in {'zebra','ospf6d','entrypoint','NodeDaemon','etcd'} or CG not in (p/'cgroup').read_text():continue
   v=(p/'stat').read_text().rsplit(')',1)[1].split();rows[int(p.name)]=(role,int(v[11]),int(v[12]),int(v[19]))
   if role=='zebra' and sum(t.get('role')=='zebra' for t in threads)<8:
    for t in p.joinpath('task').iterdir():threads.append(dict(pid=int(p.name),tid=int(t.name),role=role,comm=read(t/'comm'),wchan=read(t/'wchan'),stack=read(t/'stack')))
  except OSError:pass
 return rows,threads
previous={};last=time.monotonic()
with (ROOT/'hardware-diagnostics.jsonl').open('a',buffering=1) as out:
 while not (ROOT/'stop-diagnostics').exists():
  now=time.monotonic();current,threads=roles();seconds=now-last;cpu=collections.defaultdict(lambda:dict(processes=0,user_cpu_seconds=0.,system_cpu_seconds=0.))
  for pid,(role,user,system,start) in current.items():
   if pid not in previous or previous[pid][3]!=start:continue
   r=cpu[role];r['processes']+=1;r['user_cpu_seconds']+=(user-previous[pid][1])/HZ;r['system_cpu_seconds']+=(system-previous[pid][2])/HZ
  for r in cpu.values():r['average_cores']=(r['user_cpu_seconds']+r['system_cpu_seconds'])/max(.1,seconds)
  paths=list(Path('/sys/devices/system/cpu').glob('cpu*/thermal_throttle/*throttle_count'))+list(Path('/sys/class/hwmon').glob('hwmon*/temp*_input'))+list(Path('/sys/class/hwmon').glob('hwmon*/name'))+list(Path('/sys/devices/system/cpu').glob('cpu*/cpufreq/scaling_cur_freq'))
  out.write(json.dumps(dict(time=time.time(),seconds=seconds,roles=cpu,threads=threads,hardware={str(p):read(p) for p in paths},netlink=read('/proc/net/netlink'),node_samples=[dict(pid=pid,role=v[0],route_lines=len((read(Path('/proc')/str(pid)/'net/route') or '').splitlines()),netlink=read(Path('/proc')/str(pid)/'net/netlink')) for pid,v in [(pid,v) for pid,v in current.items() if v[0]=='zebra'][:8]],meminfo=read('/proc/meminfo'),vmstat=read('/proc/vmstat'),diskstats=read('/proc/diskstats'),softnet=read('/proc/net/softnet_stat')))+'\n')
  previous=current;last=now
  for _ in range(30):
   if (ROOT/'stop-diagnostics').exists():break
   time.sleep(1)
