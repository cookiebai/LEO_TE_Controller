from abort_request import request_abort
import concurrent.futures,json,os,signal,subprocess,time,traceback
from pathlib import Path
import control_ospf as c
ROOT=c.ROOT

def state(stage,**kw):
 row=dict(time=time.time(),stage=stage,**kw);(ROOT/'admission-state.json').write_text(json.dumps(row));print(json.dumps(row),flush=True)

def adjacency(row):
 c.gate();result=dict(instance_id=row['instance_id'])
 try:
  if not c.valid(row):raise RuntimeError('PID identity changed')
  p=subprocess.run(['vtysh','--vty_socket',f"/proc/{row['pid']}/root/run/frr",'-d','ospfd','-c','show ip ospf neighbor json'],capture_output=True,text=True,timeout=15)
  data=json.loads(p.stdout)['neighbors'] if p.returncode==0 else {}
  full={n.get('ifaceName','').split(':')[0] for values in data.values() for n in values if n.get('state','').startswith('Full')};missing=set(row['interfaces'])-full
  result.update(expected=len(row['interfaces']),full=len(full),missing=sorted(missing),healthy=not missing,returncode=p.returncode)
 except Exception as exc:result.update(healthy=False,error=repr(exc))
 return result

def run():
 state('waiting_for_all_temporary_fib_gates')
 while not (ROOT/'fib-gate-held').exists():c.gate();time.sleep(5)
 state('waiting_for_all_ospf_activations')
 while not (ROOT/'all-activated').exists():
  c.gate()
  if (ROOT/'deployment-failed').exists():raise RuntimeError((ROOT/'deployment-failed').read_text())
  time.sleep(5)
 targets=json.loads((ROOT/'control-targets.json').read_text());deadline=time.monotonic()+1800
 for attempt in range(1,61):
  c.gate()
  with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:rows=list(pool.map(adjacency,targets))
  (ROOT/('all-adjacencies-'+str(attempt)+'.json')).write_text(json.dumps(rows,indent=2));bad=[r for r in rows if not r['healthy']]
  state('checking_all_1200_adjacencies',attempt=attempt,healthy=1200-len(bad),pending=len(bad))
  if not bad:break
  if time.monotonic()>deadline:raise RuntimeError('All-node adjacency check did not stabilize in30min; do not release/measure')
  time.sleep(15)
 else:raise RuntimeError('Adjacency retries exhausted')
 (ROOT/'all-adjacencies-passed').touch();state('releasing_final_kernel_fibs',satellites=1200)
 import fib_admission
 fib_admission.run(False)
 state('all_fib_gates_removed_and_prefixes_verified',satellites=1200)
try:run()
except BaseException as exc:
 state('failed',error=repr(exc));traceback.print_exc();(ROOT/'admission-failed').write_text(repr(exc))
 request_abort(ROOT,'Admission stage failed: '+repr(exc))
 raise
