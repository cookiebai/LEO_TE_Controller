"""Trial-owned OSPF socket control; never runs inside the connection guard."""
import concurrent.futures, ipaddress, json, os, re, stat, subprocess, time
from pathlib import Path
ROOT=Path(__file__).resolve().parent
TRIAL='20261121_controlfix'; SLICE='bxr1200-20261121d.slice'

def gate(timeout=40):
 deadline=time.monotonic()+timeout
 while True:
  if (ROOT/'ABORT').exists():raise RuntimeError('Protection abort requested')
  row=json.loads((ROOT/'guard-latest.json').read_text())
  if time.time()-row['time']<20 and not row.get('consecutive_bad'):return
  if time.monotonic()>deadline:raise RuntimeError('Protection health did not recover; stop new work')
  time.sleep(2)

def valid(row):
 try:return row['id'] in (Path('/proc')/str(row['pid'])/'cgroup').read_text() and SLICE in (Path('/proc')/str(row['pid'])/'cgroup').read_text()
 except OSError:return False

def batch_for(row,active):
 # Each emulated satellite link has exactly two endpoints: no DR is needed.
 lines=[]
 for name in sorted(row['interfaces']):lines+=['interface '+name,' ip ospf network point-to-point','exit']
 lines+=['router ospf',' redistribute connected',' timers throttle spf 1000 2000 10000',(' no' if active else '')+' passive-interface default']
 lines+=[' network '+v+' area 0.0.0.0' for v in row['networks']]
 return '\n'.join(lines+['exit'])+'\n'

def persist(row,active):
 base=Path('/proc')/str(row['pid'])/'root/etc/frr';path=base/'frr.conf'
 original=path.read_text();properties=path.stat()
 backup=ROOT/'config-backups';backup.mkdir(exist_ok=True)
 saved=backup/(row['instance_id']+'.conf')
 if not saved.exists():saved.write_text(original)
 # Preserve all non-OSPF configuration; replace only this router's OSPF block.
 lines=[];inside=False
 for line in original.splitlines():
  if line.strip()=='router ospf':inside=True;continue
  if inside:
   if line.startswith((' ','\t')):continue
   if line.strip() in ['exit','!']:inside=False;continue
   inside=False
  if line.strip()!='end':lines.append(line)
 text='\n'.join(lines)+'\n'+batch_for(row,active)+'!\nend\n'
 temp=base/('.opensn-control-'+row['instance_id']);temp.write_text(text)
 os.chmod(temp,stat.S_IMODE(properties.st_mode));os.chown(temp,properties.st_uid,properties.st_gid);os.replace(temp,path)

def configure(row,active):
 gate();result=dict(time=time.time(),instance_id=row['instance_id'],active=active)
 try:
  if not valid(row):raise RuntimeError('Container PID/cgroup identity mismatch')
  batches=ROOT/'control-batches';batches.mkdir(exist_ok=True);batch=batches/(row['instance_id']+'.cfg');batch.write_text(batch_for(row,active))
  prefix=['vtysh','--vty_socket',f"/proc/{row['pid']}/root/run/frr",'-d','ospfd']
  p=subprocess.run(prefix+['-f',str(batch)],capture_output=True,text=True,timeout=20)
  if p.returncode:raise RuntimeError('OSPF configure: '+p.stderr[-800:]+p.stdout[-800:])
  q=subprocess.run(prefix+['-c','show running-config'],capture_output=True,text=True,timeout=15)
  expected=[str(ipaddress.IPv4Network(v,strict=False)) for v in row['networks']]
  passive=bool(re.search(r'^\s*passive-interface default\s*$',q.stdout,re.M))
  ok=q.returncode==0 and passive!=active and all('network '+v+' area' in q.stdout for v in expected) and q.stdout.count('ip ospf network point-to-point')==len(row['interfaces']) and 'timers throttle spf 1000 2000 10000' in q.stdout
  if not ok:raise RuntimeError('OSPF readback mismatch: '+q.stdout[-1500:])
  if not valid(row):raise RuntimeError('PID identity changed before persistence')
  persist(row,active);result.update(verified=True,stdout=q.stdout)
 except Exception as exc:result.update(verified=False,error=repr(exc))
 result['seconds']=time.time()-result['time'];return result

def sample_neighbors(row):
 if not valid(row):return {'error':'identity changed'}
 prefix=['vtysh','--vty_socket',f"/proc/{row['pid']}/root/run/frr",'-d','ospfd']
 try:
  p=subprocess.run(prefix+['-c','show ip ospf neighbor json'],capture_output=True,text=True,timeout=8)
  return {'instance_id':row['instance_id'],'neighbors':json.loads(p.stdout)}
 except Exception as exc:return {'instance_id':row['instance_id'],'error':repr(exc)}

def run():
 targets=json.loads((ROOT/'control-targets.json').read_text());assert len(targets)==1200
 # Prepare network type and SPF pacing while every router is still passive.
 for active in [False,True]:
  pending=targets[:];verified=set();phase='activation' if active else 'preparation'
  deadline=time.monotonic()+(3600 if active else 1800)
  with (ROOT/(phase+'-attempts.jsonl')).open('a',buffering=1) as out:
   for attempt in range(1,5):
    failed=[]
    for offset in range(0,len(pending),20):
     gate()
     if time.monotonic()>deadline:raise RuntimeError(phase+' protected observation budget reached')
     for row in pending[offset:offset+20]:
      result=configure(row,active);result['attempt']=attempt;out.write(json.dumps(result)+'\n')
      if result['verified']:verified.add(row['instance_id'])
      else:failed.append(row)
      time.sleep(.3 if active else .05)
     status=dict(time=time.time(),phase=phase,attempt=attempt,verified=len(verified),failed_this_wave=len(failed),target=1200)
     (ROOT/'control-state.json').write_text(json.dumps(status));print(json.dumps(status),flush=True)
     if active:
      # Give existing routers a real settling interval instead of continuous writes.
      settling=time.monotonic()+10
      while time.monotonic()<settling:gate();time.sleep(2)
    pending=failed
    if not pending:break
    time.sleep(10*attempt)
  (ROOT/(phase+'-summary.json')).write_text(json.dumps(dict(time=time.time(),verified=len(verified),pending=[r['instance_id'] for r in pending]),indent=2))
  if pending:raise RuntimeError(f'{phase}: {len(pending)} nodes lack verified configuration; do not measure')
  if not active:
   import fib_admission
   fib_admission.run(True)
   (ROOT/'runtime/share/ospf-active').write_text(str(time.time()))
   (ROOT/'all-prepared').touch()
  else:(ROOT/'all-activated').touch()
 (ROOT/'control-finished').touch()
if __name__=='__main__':run()
