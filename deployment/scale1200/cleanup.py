from abort_request import request_abort
"""Run in the trial's separate privileged helper, retaining all data-plane containers."""
import json, os, re, signal, subprocess, time
from pathlib import Path
from redis_archive import save as save_redis, restore as restore_redis
ROOT=Path(__file__).resolve().parent
PARENT=Path('/host-cgroup/bxr1200.slice/bxr1200-20261121d.slice')
LABEL='opensn.trial=20261121_controlfix'
os.sched_setaffinity(0,set(range(16,32)))
def state(stage,**kw):
 row=dict(time=time.time(),stage=stage,**kw);(ROOT/'cleanup-state.json').write_text(json.dumps(row,indent=2));print(json.dumps(row),flush=True)
def command(argv,timeout=60,check=True):
 p=subprocess.run(argv,capture_output=True,text=True,timeout=timeout)
 if check and p.returncode:raise RuntimeError(str(argv[:4])+': '+p.stderr[-500:])
 return p

def access():
 deadline=time.time()+120
 while True:
  row=json.loads((ROOT/'connection-guard.jsonl').read_text().splitlines()[-1])
  # After a guard-triggered abort, traffic is frozen. Allow cleanup if SSH has
  # recovered, observed independently of the guard's deliberately stopped loop.
  if (ROOT/'guard-triggered.json').exists():
   p=command(['ss','-tin','state','established','( sport = :22 )'],timeout=3)
   rtts=[float(v) for v in re.findall(r'\brtt:([0-9.]+)/',p.stdout)]
   if rtts and max(rtts)<250:return
  elif time.time()-row['time']<25 and not row.get('consecutive_bad'):return
  if time.time()>deadline:raise RuntimeError('Cleanup paused: interactive connection is not healthy')
  time.sleep(3)

state('archiving_before_release')
request_abort(ROOT,json.dumps(dict(time=time.time(),reason='Trial finished; stop new work before cleanup')))
ids=command(['docker','ps','-a','--filter','label='+LABEL,'--filter','label=opensn.role=node','-q','--no-trunc']).stdout.split()
service_ids=command(['docker','ps','--filter','label='+LABEL,'--format','{{.ID}} {{.Names}}','--no-trunc']).stdout.splitlines()
for row in service_ids:
 cid,name=row.split()
 if name in ['opensn_node_daemon','opensn_etcd','bxr1200-control-20261121d']:ids.append(cid)
rows=json.loads(command(['docker','inspect',*ids],timeout=120).stdout) if ids else []
for row in rows:
 assert row['Config']['Labels']['opensn.trial']=='20261121_controlfix'
 assert row['HostConfig']['CgroupParent']=='bxr1200-20261121d.slice'
(ROOT/'trial-containers-before-cleanup.json').write_text(json.dumps(rows,indent=2))
try:
 (ROOT/'redis-final.json').touch(exist_ok=True)
 save_redis(ROOT,'redis-final.json')
except Exception as exc:(ROOT/'redis-archive-error.txt').write_text(repr(exc))
# The logical key dump is best effort; freeze immediately afterwards even on timeout.
try:
 p=command(['docker','exec','opensn_etcd','etcdctl','--endpoints=http://127.0.0.1:2379','get','','--prefix','-w','json'],timeout=20,check=False)
 (ROOT/'etcd-final-keys.json').write_text(p.stdout);(ROOT/'etcd-key-dump.stderr').write_text(p.stderr)
except Exception as exc:(ROOT/'etcd-key-dump-error.txt').write_text(repr(exc))
hardware={}
for path in list(Path('/sys/devices/system/cpu').glob('cpu*/thermal_throttle/*throttle_count'))+list(Path('/sys/class/hwmon').glob('hwmon*/temp*_input'))+list(Path('/sys/class/hwmon').glob('hwmon*/name')):
 try:hardware[str(path)]=path.read_text()
 except OSError:pass
resources=[]
for row in rows:
 child=PARENT/('docker-'+row['Id']+'.scope');item={'name':row['Name']}
 for field in ['cpu.stat','cpu.max','cpuset.cpus.effective','memory.current','memory.peak','memory.events','memory.stat','pids.current']:
  try:item[field]=(child/field).read_text()
  except OSError:pass
 resources.append(item)
(ROOT/'final-resources.json').write_text(json.dumps(dict(time=time.time(),hardware=hardware,containers=resources,meminfo=Path('/proc/meminfo').read_text()),indent=2))
(PARENT/'cgroup.freeze').write_text('1');time.sleep(.5)
for row in rows:
 child=PARENT/('docker-'+row['Id']+'.scope')
 if child.exists():(child/'cgroup.freeze').write_text('1')
measure=PARENT/'bxr1200-20261121d-measure.service'
if measure.exists():(measure/'cgroup.freeze').write_text('1')
# Keep the per-container freeze when releasing the aggregate parent.
(PARENT/'cgroup.freeze').write_text('0')
try:
 p=command(['docker','cp','opensn_etcd:/bitnami/etcd/data',str(ROOT/'etcd-data-before-cleanup')],timeout=120,check=False)
 (ROOT/'etcd-data-copy.stderr').write_text(p.stderr)
except Exception as exc:(ROOT/'etcd-data-copy-error.txt').write_text(repr(exc))
if measure.exists():
 command(['nsenter','-t','1','-m','-p','--','/bin/systemctl','kill','--kill-whom=all','--signal=SIGKILL','bxr1200-20261121d-measure.service'],check=False)
 try:(measure/'cgroup.freeze').write_text('0')
 except OSError:pass
rows.sort(key=lambda row:(not row['Name'].startswith('/opensn_'),row['Name']))
state('releasing_trial_processes',total=len(rows))
with (ROOT/'cleanup-containers.jsonl').open('a',buffering=1) as out:
 for index,row in enumerate(rows,1):
  access();pid=row['State']['Pid'];child=PARENT/('docker-'+row['Id']+'.scope')
  record=dict(time=time.time(),name=row['Name'],pid=pid)
  if pid and (Path('/proc')/str(pid)).exists():
   assert row['Id'] in (Path('/proc')/str(pid)/'cgroup').read_text()
   os.kill(pid,signal.SIGKILL)
   try:(child/'cgroup.freeze').write_text('0')
   except OSError:pass
   record['termination_requested']=True
  else:record['already_exited']=True
  out.write(json.dumps(record)+'\n')
  if index%50==0:state('releasing_trial_processes',requested=index,total=len(rows))
  time.sleep(.25)
# Allow containerd to finish removing peer veths before deleting empty owned bridges.
for _ in range(60):
 running=command(['docker','ps','--filter','label='+LABEL,'--filter','label=opensn.role=node','-q']).stdout.split()
 if not running:break
 time.sleep(2)
assert not running, f'{len(running)} nodes still running; stop before deleting bridges'
bridges=json.loads((ROOT/'owned-bridges.json').read_text()) if (ROOT/'owned-bridges.json').exists() else []
anchor_info=json.loads((ROOT/'namespace-anchor.json').read_text()) if (ROOT/'namespace-anchor.json').exists() else None
removed=[];skipped=[]
if anchor_info:
 access();anchor=anchor_info['name']
 info=json.loads(command(['docker','inspect',anchor]).stdout)[0]
 assert info['Config']['Labels']['opensn.trial']=='20261121_controlfix'
 (ROOT/'namespace-anchor-before-release.json').write_text(json.dumps(info,indent=2))
 # Services and data nodes are stopped. Releasing the last namespace holder
 # releases the private switching fabric without thousands of host link events.
 command(['docker','stop','--time','2',anchor],timeout=30)
 removed=list(bridges)
 state('released_private_fabric_namespace',bridges=len(bridges))
else:
 # A failed setup may not have created the namespace or any business link.
 assert not bridges
for name in (json.loads((ROOT/'management-networks.json').read_text()) if (ROOT/'management-networks.json').exists() else []):
 access();info=json.loads(command(['docker','network','inspect',name]).stdout)[0]
 assert info['Labels']['opensn.trial']=='20261121_controlfix' and not info['Containers']
 command(['docker','network','rm',name])
restoration=restore_redis(ROOT);(ROOT/'redis-restoration.json').write_text(json.dumps(restoration,indent=2))
current=[json.loads(row) for row in command(['docker','ps','-a','--no-trunc','--format','json']).stdout.splitlines()]
current_ids={row['ID'] for row in current};baseline=json.loads((ROOT/'before-containers.json').read_text())
missing_prior=[row['ID'] for row in baseline if row['ID'] not in current_ids and row['Names'] not in ['bxr1200-guard-20261121d','bxr1200-control-20261121d']]
node_ids={row['Id'] for row in rows if row['Name'].startswith(('/Satellite_','/GroundStation_'))}
verification=dict(time=time.time(),baseline_containers=len(baseline),missing_prior=missing_prior,retained_trial_nodes=sum(row['ID'] in node_ids for row in current),running_trial_nodes=[row for row in current if row['ID'] in node_ids and row['State']=='running'],remaining_trial_bridges=[],namespace_anchor_released=not any(row['Names']=='opensn_netns_20261121d' and row['State']=='running' for row in current),host_interfaces=len(list(Path('/sys/class/net').iterdir())),redis_restoration=restoration)
(ROOT/'cleanup-verification.json').write_text(json.dumps(verification,indent=2))
assert not missing_prior and not verification['running_trial_nodes'] and not verification['remaining_trial_bridges']
command(['nsenter','-t','1','-m','-p','--','/bin/systemctl','stop','bxr1200-20261121d-keeper.service'],check=False)
command(['nsenter','-t','1','-m','-p','--','/bin/systemctl','revert','bxr1200-20261121d.slice'],check=False)
state('cleanup_complete',retained_nodes=verification['retained_trial_nodes'],removed_bridges=len(removed),missing_prior=missing_prior)
(ROOT/'stop-monitor').touch();(ROOT/'stop-guard').touch()
