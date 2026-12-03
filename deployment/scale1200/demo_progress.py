"""Read-only actual Docker-state sampler; never reports requested start as running."""
import json,os,subprocess,time
from pathlib import Path
ROOT=Path(__file__).resolve().parent
def read(name):
 try:return json.loads((ROOT/name).read_text())
 except (OSError,json.JSONDecodeError):return {}

def collect(rows):
 nodes=[]
 for row in rows:
  name=row['Names']
  if not name.startswith(('Satellite_','GroundStation_')):continue
  nodes.append(dict(name=name,state=row['State'],satellite=name.startswith('Satellite_')))
 return dict(created=len(nodes),running=sum(n['state']=='running' for n in nodes),running_satellites=sum(n['state']=='running' and n['satellite'] for n in nodes),running_grounds=sum(n['state']=='running' and not n['satellite'] for n in nodes),nodes=sorted(nodes,key=lambda n:n['name']))

def run():
 os.sched_setaffinity(0,set(range(16,32)));os.nice(15)
 last_logs=0;daemon_errors=[]
 while not (ROOT/'stop-monitor').exists():
  try:
   p=subprocess.run(['docker','ps','-a','--filter','label=opensn.trial='+ROOT.name,'--filter','label=opensn.role=node','--format','json'],capture_output=True,text=True,timeout=10)
   if p.returncode:raise RuntimeError(p.stderr)
   row=dict(time=time.time(),trial=ROOT.name,target_satellites=1200,target_grounds=2,**collect([json.loads(x) for x in p.stdout.splitlines()]))
   if time.monotonic()-last_logs>30:
    logs=subprocess.run(['docker','logs','--tail','80','opensn_node_daemon'],capture_output=True,text=True,timeout=5)
    daemon_errors=[line[-1000:] for line in (logs.stdout+'\n'+logs.stderr).splitlines() if any(word in line.lower() for word in ['error','failed','panic'])][-8:]
    last_logs=time.monotonic()
   try:node_errors=(ROOT/'demo-node-errors.jsonl').read_text().splitlines()[-8:]
   except OSError:node_errors=[]
   row.update(deployment=read('deployment-state.json'),demo=read('demo-state.json'),guard=read('guard-latest.json'),cleanup=read('cleanup-state.json'),node_errors=node_errors,daemon_errors=daemon_errors)
  except Exception as exc:
   row=read('demo-progress.json');row['sampling_error']=repr(exc);row['error_time']=time.time()
  tmp=ROOT/'demo-progress.tmp';tmp.write_text(json.dumps(row,ensure_ascii=False));os.replace(tmp,ROOT/'demo-progress.json')
  time.sleep(5)
if __name__=='__main__':run()
