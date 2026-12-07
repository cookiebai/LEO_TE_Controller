"""Trial-owned IS-IS socket control; never runs inside the connection guard."""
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

def net_for(instance_id):
 if not re.fullmatch(r'[0-9a-fA-F]{8}',instance_id):
  raise ValueError('IS-IS requires an eight-digit OpenSN instance ID')
 return f'49.0001.0001.{instance_id[:4].lower()}.{instance_id[4:].lower()}.00'

def batch_for(row,active):
 # All satellites belong to the same Level-2 domain. No adjacency is enabled
 # until the temporary FIB gates have been installed on every router.
 lines=['ipv6 prefix-list OPENSN_CONNECTED seq 10 permit fd10::/16 le 128',
        'ipv6 prefix-list OPENSN_CONNECTED seq 20 permit fd30::/16 le 128',
        'route-map OPENSN_CONNECTED permit 10',' match ipv6 address prefix-list OPENSN_CONNECTED','exit',
        'router isis OPENSN',' is-type level-2-only',' metric-style wide',
        ' spf-interval level-2 2',' redistribute ipv6 connected level-2 route-map OPENSN_CONNECTED',
        ' net '+net_for(row['instance_id']),'exit']
 for name in sorted(row['interfaces']):
  lines+=['interface '+name]
  if active:
   lines+=[' ipv6 router isis OPENSN',' isis circuit-type level-2-only',' isis network point-to-point',' no isis passive']
  else:
   lines+=[' no ipv6 router isis OPENSN']
  lines+=['exit']
 return '\n'.join(lines)+'\n'

def readback_ok(row,active,config):
 blocks=dict(re.findall(r'^interface (\S+)\n((?:[ \t].*\n)*)',config,re.M))
 router=dict(re.findall(r'^router isis (\S+)\n((?:[ \t].*\n)*)',config,re.M)).get('OPENSN','')
 if not all(x in router for x in ('is-type level-2-only','net '+net_for(row['instance_id']),'spf-interval level-2 2','redistribute ipv6 connected level-2 route-map OPENSN_CONNECTED')):
  return False
 if 'metric-style narrow' in router or 'metric-style transition' in router:return False
 if not all(x in config for x in ('ipv6 prefix-list OPENSN_CONNECTED seq 10 permit fd10::/16 le 128','ipv6 prefix-list OPENSN_CONNECTED seq 20 permit fd30::/16 le 128','route-map OPENSN_CONNECTED permit 10','match ipv6 address prefix-list OPENSN_CONNECTED')):return False
 # Confirm exactly the expected IS-IS interfaces are active, and no IPv4
 # address-family was configured.
 attached={name for name,block in blocks.items() if re.search(r'^\s*ipv6 router isis OPENSN\s*$',block,re.M)}
 if attached!=(set(row['interfaces']) if active else set()):return False
 if any(re.search(r'^\s*ip router isis ',b,re.M) for b in blocks.values()):return False
 return all('isis network point-to-point' in blocks[name] and
            'isis circuit-type level-2-only' in blocks[name] and
            not re.search(r'^\s*isis passive\s*$',blocks[name],re.M) for name in attached)

def persist(row,active):
 base=Path('/proc')/str(row['pid'])/'root/etc/frr';path=base/'frr.conf'
 original=path.read_text();properties=path.stat()
 backup=ROOT/'config-backups';backup.mkdir(exist_ok=True)
 saved=backup/(row['instance_id']+'.conf')
 if not saved.exists():saved.write_text(original)
 # Replace generated IS-IS blocks, preserve all other daemon/Zebra settings.
 lines=[];section=None;skip=False
 for line in original.splitlines():
  stripped=line.strip()
  if not line.startswith((' ','\t')):
   if stripped in ('router isis OPENSN','route-map OPENSN_CONNECTED permit 10'):
    skip=True;section=None;continue
   if stripped.startswith('ipv6 prefix-list OPENSN_CONNECTED '):continue
   if stripped in ('exit','!') and skip:
    skip=False;continue
   skip=False
   section=stripped.split()[1] if stripped.startswith('interface ') else None
  if skip:continue
  if section in row['interfaces'] and stripped.startswith(('ipv6 router isis ','isis ','no ipv6 router isis ','no isis ')):continue
  if stripped!='end':lines.append(line)
 text='\n'.join(lines)+'\n'+batch_for(row,active)+'!\nend\n'
 temp=base/('.opensn-control-'+row['instance_id']);temp.write_text(text)
 os.chmod(temp,stat.S_IMODE(properties.st_mode));os.chown(temp,properties.st_uid,properties.st_gid);os.replace(temp,path)

def configure(row,active):
 gate();result=dict(time=time.time(),instance_id=row['instance_id'],active=active)
 try:
  if not valid(row):raise RuntimeError('Container PID/cgroup identity mismatch')
  batches=ROOT/'control-batches';batches.mkdir(exist_ok=True);batch=batches/(row['instance_id']+'.cfg');batch.write_text(batch_for(row,active))
  prefix=['vtysh','--vty_socket',f"/proc/{row['pid']}/root/run/frr",'-d','isisd']
  p=subprocess.run(prefix+['-f',str(batch)],capture_output=True,text=True,timeout=20)
  if p.returncode:raise RuntimeError('IS-IS configure: '+p.stderr[-800:]+p.stdout[-800:])
  q=subprocess.run(prefix+['-c','show running-config'],capture_output=True,text=True,timeout=15)
  ok=q.returncode==0 and readback_ok(row,active,q.stdout)
  if not ok:raise RuntimeError('IS-IS readback mismatch: '+q.stdout[-1500:])
  if not valid(row):raise RuntimeError('PID identity changed before persistence')
  persist(row,active);result.update(verified=True,stdout=q.stdout)
 except Exception as exc:result.update(verified=False,error=repr(exc))
 result['seconds']=time.time()-result['time'];return result

def sample_neighbors(row):
 if not valid(row):return {'error':'identity changed'}
 prefix=['vtysh','--vty_socket',f"/proc/{row['pid']}/root/run/frr",'-d','isisd']
 try:
  p=subprocess.run(prefix+['-c','show isis neighbor'],capture_output=True,text=True,timeout=8)
  return {'instance_id':row['instance_id'],'neighbors':p.stdout}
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
   (ROOT/'runtime/share/isis-active').write_text(str(time.time()))
   (ROOT/'all-prepared').touch()
  else:(ROOT/'all-activated').touch()
 (ROOT/'control-finished').touch()
if __name__=='__main__':run()
