"""Temporary, verified FIB admission gate for the owned 1200-node startup."""
import concurrent.futures,json,os,stat,subprocess,sys,time
from pathlib import Path
import control_ospf as c
ROOT=c.ROOT;MAP='OPENSN_STARTUP_HOLD'

def commands(row,holding):
 if holding:return ['zebra dplane limit 4096','zebra route-map delay-timer 0','route-map '+MAP+' deny 10','exit','ipv6 protocol ospf6 route-map '+MAP]
 return ['no ipv6 protocol ospf6 route-map '+MAP,'no route-map '+MAP,'no zebra route-map delay-timer']

def apply(row,holding):
 c.gate();start=time.time();result=dict(time=start,instance_id=row['instance_id'],holding=holding)
 try:
  if not c.valid(row):raise RuntimeError('PID/cgroup identity mismatch')
  directory=ROOT/'fib-gate-batches';directory.mkdir(exist_ok=True);path=directory/(row['instance_id']+'.cfg');path.write_text('\n'.join(commands(row,holding))+'\n')
  prefix=['vtysh','--vty_socket',f"/proc/{row['pid']}/root/run/frr",'-d','zebra']
  p=subprocess.run(prefix+['-f',str(path)],capture_output=True,text=True,timeout=20)
  if p.returncode:raise RuntimeError('Zebra gate configure: '+p.stdout+p.stderr)
  q=subprocess.run(prefix+['-c','show running-config'],capture_output=True,text=True,timeout=15)
  if q.returncode or (('ipv6 protocol ospf6 route-map '+MAP) in q.stdout)!=holding or ('zebra dplane limit 4096' not in q.stdout):raise RuntimeError('Zebra gate readback mismatch: '+q.stdout[-1500:])
  result['readback']=q.stdout
  # Queue sizing is retained, while the transient deny-map is never persisted.
  config=Path('/proc')/str(row['pid'])/'root/etc/frr/frr.conf';original=config.read_text();properties=config.stat()
  if 'zebra dplane limit 4096' not in original:
   content='zebra dplane limit 4096\n'+original;temp=config.with_name('.opensn-fib-queue');temp.write_text(content);os.chmod(temp,stat.S_IMODE(properties.st_mode));os.chown(temp,properties.st_uid,properties.st_gid);os.replace(temp,config)
  if not holding:
   expected=set(json.loads((ROOT/'expected-prefixes.json').read_text()));deadline=time.monotonic()+90
   while True:
    c.gate();p=subprocess.run(['nsenter','-t',str(row['pid']),'-n','--','ip','-j','-6','route','show'],capture_output=True,text=True,timeout=15)
    fib=json.loads(p.stdout) if p.returncode==0 else []
    prefixes={v.get('dst','default') for v in fib if v.get('type','unicast')=='unicast' and 'linkdown' not in v.get('flags',[])};missing=expected-prefixes
    if not missing:break
    if time.monotonic()>deadline:raise RuntimeError(f'Gate removed but FIB still lacks {len(missing)} business prefixes')
    time.sleep(1)
   result.update(expected=len(expected),missing=0,prefixes=len(prefixes))
  result['verified']=True
 except Exception as exc:result.update(verified=False,error=repr(exc))
 result['seconds']=time.time()-start;return result

def run(holding):
 targets=json.loads((ROOT/'control-targets.json').read_text());phase='hold' if holding else 'release';pending=targets[:];verified=set()
 with (ROOT/('fib-gate-'+phase+'-attempts.jsonl')).open('a',buffering=1) as out:
  for attempt in range(1,5):
   failed=[]
   with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    for index,result in enumerate(pool.map(lambda row:apply(row,holding),pending),1):
     result['attempt']=attempt;out.write(json.dumps(result)+'\n')
     if result['verified']:verified.add(result['instance_id'])
     else:failed.append(result['instance_id'])
     if index%20==0 or index==len(pending):
      status=dict(time=time.time(),phase=phase,attempt=attempt,verified=len(verified),failed_this_wave=len(failed),target=1200);(ROOT/'fib-gate-state.json').write_text(json.dumps(status));print(json.dumps(status),flush=True)
   pending=[r for r in targets if r['instance_id'] in failed]
   if not pending:break
   for _ in range(15*attempt):c.gate();time.sleep(1)
 summary=dict(time=time.time(),phase=phase,verified=len(verified),pending=[r['instance_id'] for r in pending]);(ROOT/('fib-gate-'+phase+'-summary.json')).write_text(json.dumps(summary,indent=2))
 if pending:raise RuntimeError(phase+' incomplete; refuse measurement')
 (ROOT/('fib-gate-held' if holding else 'fib-gate-released')).touch()

if __name__=='__main__':run(sys.argv[1]=='hold')
