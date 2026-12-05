from abort_request import request_abort
from measurement_records import existing_runs,measurement_record
import concurrent.futures, hashlib, importlib.util, json, os, signal, subprocess, sys, time, traceback
from pathlib import Path
ROOT=Path(__file__).resolve().parent;LAB=Path('/home/lenovo/bxr_lab');CTRL=LAB/'LEO_TE_Controller'
os.sched_setaffinity(0,set(range(16,32)));os.nice(15)
SCALE=json.loads((ROOT/'resource-admission.json').read_text()).get('scale','40x30')
spec=importlib.util.spec_from_file_location('trial_deploy',ROOT/'deploy.py')
# Avoid importing deployment script, whose entry point intentionally starts a run.
def state(stage,**kw):
 row=dict(time=time.time(),stage=stage,**kw);(ROOT/'validation-state.json').write_text(json.dumps(row,indent=2));print(json.dumps(row),flush=True)
def guard():
 deadline=time.monotonic()+40
 while True:
  if (ROOT/'ABORT').exists():raise RuntimeError('Connection protection requested abort')
  row=json.loads((ROOT/'guard-latest.json').read_text())
  if time.time()-row['time']<20 and not row.get('consecutive_bad'):return
  if time.monotonic()>deadline:raise RuntimeError('Protection health did not recover; stop new work')
  time.sleep(2)
REMOTE=r'''import hashlib,json,subprocess,time
start=time.time(); result={}
try:
 expected=set(json.load(open('/share/expected-prefixes.json')))
 ps=subprocess.run(['ps','-C','ospfd','-o','stat='],capture_output=True,text=True,timeout=2)
 result['live']=any(v and not v.startswith('Z') for v in ps.stdout.split())
 p=subprocess.run(['timeout','-k','1s','4s','ip','-j','-4','route','show'],capture_output=True,text=True,timeout=6)
 result['returncode']=p.returncode
 routes=json.loads(p.stdout) if p.returncode==0 else []
 prefixes={v.get('dst','default') for v in routes if v.get('type','unicast')=='unicast' and 'linkdown' not in v.get('flags',[])};missing=sorted(expected-prefixes)
 import os
 topology=json.load(open('/share/topo/'+os.uname().nodename))
 expected_interfaces={name for name,end in topology['end_infos'].items() if end.get('type')=='Satellite'}
 query=subprocess.run(['timeout','-k','1s','8s','vtysh','-d','ospfd','-c','show ip ospf neighbor json'],capture_output=True,text=True,timeout=10)
 neighbors=json.loads(query.stdout)['neighbors'] if query.returncode==0 else {}
 full_interfaces={v.get('ifaceName','').split(':')[0] for values in neighbors.values() for v in values if v.get('state','').startswith('Full')}
 result.update(expected_adjacencies=len(expected_interfaces),full_adjacencies=len(full_interfaces),missing_adjacencies=len(expected_interfaces-full_interfaces),neighbor_returncode=query.returncode)
 result.update(prefixes=len(prefixes),expected=len(expected),missing=len(missing),missing_examples=missing[:10],fib_prefix_sha256=hashlib.sha256('\n'.join(sorted(prefixes)).encode()).hexdigest())
except Exception as exc:result['error']=repr(exc)
result['seconds']=time.time()-start
print(json.dumps(result))'''
def health(name):
 guard();start=time.time()
 try:
  proc=subprocess.run(['docker','exec',name,'python3','-c',REMOTE],capture_output=True,text=True,timeout=25)
  row=json.loads(proc.stdout) if proc.returncode==0 else {'error':proc.stderr[-500:],'returncode':proc.returncode}
 except Exception as exc:row=dict(error=repr(exc))
 row.update(container=name,host_seconds=time.time()-start,time=time.time())
 return row

def run():
 state('waiting_for_1200_deployment')
 while not (ROOT/'deployment-complete').exists():
  guard()
  if (ROOT/'deployment-failed').exists():raise RuntimeError('Deployment failed: '+(ROOT/'deployment-failed').read_text())
  time.sleep(5)
 state('waiting_for_fib_admission_gate_release')
 while not (ROOT/'fib-gate-released').exists():
  guard();time.sleep(5)
 prefixes=json.loads((ROOT/'expected-prefixes.json').read_text())
 (ROOT/'runtime/share/expected-prefixes.json').write_text(json.dumps(prefixes))
 models=json.loads((ROOT/'instance-models.json').read_text())
 sats=sorted([v for v in models.values() if v['type']=='Satellite'],key=lambda i:(int(i['extra']['OrbitIndex']),int(i['extra']['SatelliteIndex'])))
 names=[f"Satellite_{i['instance_id']}" for i in sats];assert len(names)==1200
 sample=[names[i*30] for i in [0,5,10,15,20,25,30,39]]
 state('waiting_for_complete_fib',expected_business_prefixes=len(prefixes),satellites=1200)
 deadline=time.time()+2400
 while True:
  guard();rows=[health(name) for name in sample]
  with (ROOT/'route-samples.jsonl').open('a') as out:out.write(json.dumps(dict(time=time.time(),rows=rows))+'\n')
  good=[r for r in rows if r.get('live') and r.get('missing')==0 and r.get('missing_adjacencies')==0 and r.get('returncode')==0]
  state('sampling_complete_fib',healthy=len(good),sample=len(rows),min_prefixes=min(r.get('prefixes',0) for r in rows),errors=sum('error' in r or r.get('returncode')!=0 for r in rows))
  if len(good)==len(rows):break
  if time.time()>deadline:raise RuntimeError('1200-node FIB did not converge within protected 40-minute observation window')
  time.sleep(30)
 state('verifying_all_1200_fibs',expected_business_prefixes=len(prefixes))
 results=[]
 with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
  for index,row in enumerate(pool.map(health,names),1):
   guard();results.append(row)
   if index%50==0:state('verifying_all_1200_fibs',checked=index,healthy=sum(bool(r.get('live') and r.get('missing')==0 and r.get('missing_adjacencies')==0 and r.get('returncode')==0) for r in results))
 (ROOT/'all-node-fib-health.json').write_text(json.dumps(results,indent=2))
 failed=[r for r in results if not r.get('live') or r.get('missing')!=0 or r.get('missing_adjacencies')!=0 or r.get('returncode')!=0]
 if failed:
  state('retrying_transient_fib_checks',pending=len(failed));time.sleep(20)
  replacements={r['container']:health(r['container']) for r in failed}
  results=[replacements.get(r['container'],r) for r in results]
  (ROOT/'all-node-fib-health-after-retry.json').write_text(json.dumps(results,indent=2))
  failed=[r for r in results if not r.get('live') or r.get('missing')!=0 or r.get('missing_adjacencies')!=0 or r.get('returncode')!=0]
 if failed:raise RuntimeError(f'{len(failed)} of 1200 nodes failed complete-prefix FIB verification after retry')
 (ROOT/'all-node-fib-passed').touch()
 state('all_1200_fibs_passed',expected_business_prefixes=len(prefixes),min_prefixes=min(r['prefixes'] for r in results))
 while True:
  state('ready_for_benchmark_request',satellites=1200)
  while not (ROOT/'benchmark-requested').exists():guard();time.sleep(5)
  # Run measurement as the original user in the same aggregate resource slice.
  bounded=ROOT/'bounded_python';bounded.mkdir(exist_ok=True)
  (bounded/'sitecustomize.py').write_text('''import concurrent.futures\n_original_init=concurrent.futures.ThreadPoolExecutor.__init__\ndef _bounded(self,max_workers=None,*args,**kwargs):\n return _original_init(self,min(4,max_workers or 4),*args,**kwargs)\nconcurrent.futures.ThreadPoolExecutor.__init__=_bounded\n''')
  env=dict(TE_PRESERVE_EXITED_CONTAINERS='1',TE_TMP_RESULT_DIR=str(ROOT/'measurement-tmp'),OPENSN_NETWORK_CONTAINER='opensn_node_daemon',NO_PROXY='127.0.0.1,localhost',no_proxy='127.0.0.1,localhost',TOPO_SNIFF_WORKERS='4',TOPO_HOST_COMMAND_TIMEOUT='180',OPENBLAS_NUM_THREADS='2',OMP_NUM_THREADS='2',MKL_NUM_THREADS='2',PYTHONPATH=str(bounded)+os.pathsep+str(CTRL),PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION='python',TMPDIR=str(LAB/'tmp'))
  argv=['docker','run','--rm','--name','bxr1200-measure-launch-20261121d','--label','opensn.trial=20261121_controlfix','--privileged','--pid','host','--network','host','--cpuset-cpus','16-31','--cpus','0.3','--memory','128m','--entrypoint','nsenter','ubuntu:22.04','-t','1','-m','-p','--','/bin/systemd-run','--unit=bxr1200-20261121d-measure','--slice=bxr1200-20261121d.slice','--uid=lenovo','--gid=lenovo','--property=SupplementaryGroups=docker','--property=CPUQuota=800%','--property=CPUWeight=10000','--property=AllowedCPUs=16-31','--property=MemoryMax=8G','--property=Nice=15','--working-directory='+str(CTRL),'--wait','--pipe','--collect']
  argv.extend('--setenv='+k+'='+v for k,v in env.items())
  adm=json.loads((ROOT/'resource-admission.json').read_text())
  if adm.get('workload')=='sixteen':
   load_mbps=str(adm.get('load_mbps',750))
   argv.extend([str(LAB/'.venv/bin/python'),'-u',str(ROOT/'run_16source_te.py'),'--trial-dir',str(ROOT),'--load-mbps',load_mbps,'--cycles','3','--seconds','30'])
  else:
   argv.extend([str(CTRL/'lab.sh'),'benchmark','--scale',SCALE,'--load','72000','--cycles','3','--seconds','60'])
  (ROOT/'measurement-command.json').write_text(json.dumps(argv,indent=2))
  before=existing_runs(CTRL)
  state('benchmark_starting',scale=SCALE,satellites=1200,workload=adm.get('workload','24'),offered_load_kbps=int(float(adm.get('load_mbps',72))*1000),cycles=3,seconds_per_phase=30 if adm.get('workload')=='sixteen' else 60)
  with (ROOT/'benchmark.log').open('w') as out:
   proc=subprocess.Popen(argv,stdout=out,stderr=subprocess.STDOUT)
   try:
    while proc.poll() is None:guard();time.sleep(5)
   except BaseException:
    # The final cleanup freezes/kills only this trial's cgroup, including the unit.
    request_abort(ROOT,'validation or measurement guard failed');raise
  record=measurement_record(ROOT,CTRL,proc.returncode,before)
  if proc.returncode or record['result_binding_error']:
   (ROOT/'benchmark-requested').unlink(missing_ok=True)
   state('benchmark_failed_retained',returncode=proc.returncode,result_directory=record['result_directory'],result_binding_error=record['result_binding_error'])
   time.sleep(5)
   continue
  (ROOT/'measurement-passed').touch()
  (ROOT/'benchmark-requested').unlink(missing_ok=True)
  state('benchmark_completed_retained',returncode=proc.returncode,result_directory=record['result_directory'],result_binding_error=record['result_binding_error'])
  time.sleep(5)
  continue
try:
 run()
except BaseException as exc:
 state('stopped',reason=repr(exc));traceback.print_exc();(ROOT/'validation-failed').write_text(repr(exc))
finally:
 (ROOT/'validation-finished').touch()
