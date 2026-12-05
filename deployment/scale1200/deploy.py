"""Bounded, private 1200-node deployment. No pre-existing container is removed."""
import base64, fcntl, hashlib, importlib.util, ipaddress, json, os, subprocess, sys, time, traceback
from datetime import datetime
from pathlib import Path
ROOT=Path(__file__).resolve().parent
LAB=Path('/home/lenovo/bxr_lab'); OPEN=LAB/'OpenSN-Library'; CTRL=LAB/'LEO_TE_Controller'
TRIAL='20261121_controlfix'; SLICE='bxr1200-20261121d.slice'; LABEL='opensn.trial='+TRIAL
os.sched_setaffinity(0,set(range(16,32)));os.nice(15)
os.environ.update(NO_PROXY='127.0.0.1,localhost',no_proxy='127.0.0.1,localhost',PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION='python',OPENBLAS_NUM_THREADS='2',OMP_NUM_THREADS='2')
spec=importlib.util.spec_from_file_location('lab',CTRL/'scripts/lab.py');lab=importlib.util.module_from_spec(spec);spec.loader.exec_module(lab)
sys.path.insert(0,str(OPEN/'TopoConfigurators/Standard'))
from opensn.model.instance import Instance
from opensn.operator.emulator_operator import EmulatorOperator
from trajectory import calculate_postion, distance_meter, get_propagation_delay_s
from traffic_config import load_traffic_config
from traffic_manager import TrafficManager
import demo_runtime
RESOURCES=json.loads((ROOT/'resource-admission.json').read_text())
DEMO=RESOURCES.get('mode')=='progressive_demo'
SCALE=RESOURCES.get('scale','40x30');SLUG=SCALE.replace('x','_')
EXPECTED_LINKS=RESOURCES.get('expected_physical_links',2372)

def state(stage,**kw):
 row=dict(time=time.time(),stage=stage,**kw);(ROOT/'deployment-state.json').write_text(json.dumps(row,indent=2));print(json.dumps(row),flush=True)
def guard():
 if (ROOT/'ABORT').exists():raise RuntimeError('Protection requested abort: '+(ROOT/'ABORT').read_text())
 row=json.loads((ROOT/'guard-latest.json').read_text())
 if time.time()-row['time']>25:raise RuntimeError('Connection guard stale')
 if row.get('consecutive_bad'):
  state('waiting_for_connection_recovery',guard=row)
  deadline=time.time()+25
  while time.time()<deadline:
   if (ROOT/'ABORT').exists():raise RuntimeError('Connection protection triggered')
   time.sleep(2);row=json.loads((ROOT/'guard-latest.json').read_text())
   if time.time()-row['time']<15 and not row.get('consecutive_bad'):return
  raise RuntimeError('Connection did not recover promptly')
def cmd(args,timeout=60):
 guard();p=subprocess.run([str(x) for x in args],capture_output=True,text=True,timeout=timeout)
 if p.returncode:raise RuntimeError('Command failed '+str(args[:5])+': '+p.stderr[-1500:])
 return p.stdout.strip()
def containers(all=True):
 return [json.loads(line) for line in cmd(['docker','ps',*(['-a'] if all else []),'--filter','label='+LABEL,'--filter','label=opensn.role=node','--format','json']).splitlines()]
def save_redis(filename):
 client=lab.redis_client(); raw=client.__class__(decode_responses=False,socket_timeout=5)
 rows=[]
 for key in sorted(raw.scan_iter()):
  val=raw.dump(key)
  if val is not None:rows.append(dict(key=base64.b64encode(key).decode(),dump=base64.b64encode(val).decode(),pttl=raw.pttl(key)))
 (ROOT/filename).write_text(json.dumps(dict(time=time.time(),rows=rows)))
def run():
 guard()
 existing=[json.loads(v) for v in cmd(['docker','ps','-a','--no-trunc','--format','json']).splitlines()]
 (ROOT/'before-containers.json').write_text(json.dumps(existing,indent=2))
 assert not [r for r in existing if r['State']=='running' and r['Names'] not in ['bxr1200-guard-20261121d','bxr1200-control-20261121d','opensn-iperf-source-zky']], 'Other running containers; preserve them and stop'
 save_redis('redis-before.json')
 for subdir in ['runtime','runtime/share','runtime/share/topo','runtime/share/user']:
  (ROOT/subdir).mkdir(parents=True,exist_ok=True)
 state('creating_management_networks')
 networks=[]
 name='opensn1200-20261121d-control'
 cmd(['docker','network','create','--label',LABEL,name]);networks.append(name)
 (ROOT/'management-networks.json').write_text(json.dumps(networks))
 app=json.loads((CTRL/f'config/experiment_daemon_{SLUG}.json').read_text())
 app['app'].update(parallel_num=1,container_init=True,container_cgroup_parent=SLICE,container_cpu_set='16-31',container_networks=["none"],container_labels={'opensn.trial':TRIAL,'opensn.lab':str(LAB),'opensn.role':'node'},link_parallel_num=2,link_create_interval_ms=200)
 (ROOT/'daemon-config.json').write_text(json.dumps(app,indent=2))
 common=['--cgroup-parent',SLICE,'--cpuset-cpus','16-31','--label',LABEL,'--label','opensn.lab='+str(LAB),'--log-opt','max-size=10m','--log-opt','max-file=1']
 anchor='opensn_netns_20261121d'
 cmd(['docker','run','-d','--rm','--init','--name',anchor,*common,'--cpus','0.25','--memory','128m','--network',networks[0],'-p','127.0.0.1:8080:8080','-p','127.0.0.1:2379:2379','--entrypoint','sleep','realssd/satellite-router:latest','infinity'])
 (ROOT/'namespace-anchor.json').write_text(json.dumps(dict(name=anchor),indent=2))
 cmd(['docker','run','-d','--rm','--name','opensn_etcd',*common,'--cpus','1','--cpu-shares','262144','--memory','1g','--network','container:'+anchor,'-e','ETCD_LISTEN_CLIENT_URLS=http://0.0.0.0:2379','-e','ETCD_ADVERTISE_CLIENT_URLS=http://127.0.0.1:2379','-e','ETCD_LISTEN_PEER_URLS=http://127.0.0.1:2380','-e','ETCD_INITIAL_ADVERTISE_PEER_URLS=http://127.0.0.1:2380','-e','ETCD_INITIAL_CLUSTER=emulator_etcd=http://127.0.0.1:2380','realssd/opensn_etcd'])
 time.sleep(3)
 iface='eth0'
 cmd(['docker','run','-d','--rm','--name','opensn_node_daemon',*common,'--cpus','2','--cpu-shares','262144','--memory','8g','--privileged','--network','container:'+anchor,'--pid','host','-e','INTERFACE='+iface,'-e','ETCD_ADDR=127.0.0.1','-e','GOMAXPROCS=2','-e','GOMEMLIMIT=512MiB','-e','GOGC=50',*(['-e','OPENSN_DEMO_PROGRESS_FILE='+str(ROOT/'demo-progress.json')] if DEMO else []),'-v',str(LAB)+':'+str(LAB),'-v','/var/run/docker.sock:/var/run/docker.sock','-w',ROOT,'--entrypoint',ROOT/'NodeDaemon','realssd/satellite-router:latest',ROOT/'daemon-config.json','experiment'])
 lab.wait_for('API',lambda:lab.api('platform/status') is None,30)
 if DEMO:state('web_ready',topology_url='http://127.0.0.1:8080')
 state('constructing_fixed_snapshot')
 topology=json.loads((OPEN/f'example/test_topologies/topology_config_{SLUG}.json').read_text())
 instances=[]; positions=[]
 when=datetime.fromisoformat('2026-09-14T16:25:00')
 for value in topology['instances']:
  i=Instance();i.type=value['type'];i.extra=value['extra'];i.start=True;instances.append(i);positions.append(calculate_postion(i,when))
 # Freeze the same geometry before starting any agent, including ground attachments.
 for ground in range(1200,1202):
  nearest=min(range(1200),key=lambda sat:distance_meter(positions[ground],positions[sat]))
  topology['links'].append(dict(end_indexes=[ground,nearest],type='vlink',address_infos=[{},{}],extra={},init_parameter={}))
 isl_bw=int(RESOURCES.get('isl_bandwidth_bps',2000000))
 ground_bw=int(RESOURCES.get('ground_bandwidth_bps',isl_bw))
 for index,link in enumerate(topology['links']):
  a,b=link['end_indexes'];base=int(ipaddress.IPv4Address('10.0.0.0'))+index*4
  link['address_infos']=[{'IPV4':str(ipaddress.IPv4Address(base+1))+'/30'},{'IPV4':str(ipaddress.IPv4Address(base+2))+'/30'}]
  # Fixed topology throughput trial: all original physical links enabled.
  bw=ground_bw if (a>=1200 or b>=1200) else isl_bw
  link['init_parameter']={'connect':1,'delay':int(get_propagation_delay_s(distance_meter(positions[a],positions[b]))*1e6),'bandwidth':bw,'loss':0}
 (ROOT/'topology-fixed.json').write_text(json.dumps(topology))
 (ROOT/'expected-prefixes.json').write_text(json.dumps([str(ipaddress.IPv4Network(link['address_infos'][0]['IPV4'],strict=False)) for link in topology['links']]))
 emu=json.loads((OPEN/'example/test_topologies/emu_config.json').read_text())
 for role,slug in [('Satellite','satellite-router'),('GroundStation','ground-station')]:
  emu[role]['image']='realssd/'+slug+(':'+('scale-controlfix-20261121' if role=='Satellite' else 'scale-optimized-20261121'));emu[role]['resource_limit']={'nano_cpu':'500M','memory_byte':'256M'}
 (ROOT/'emulation-config.json').write_text(json.dumps(emu,indent=2))
 lab.api('emulation/update',emu);lab.api('emulation/topology',topology)
 cli=EmulatorOperator('127.0.0.1',8080,async_pool_size=2)
 node_map=cli.get_node_map();assert len(node_map)==1
 node_index=next(iter(node_map));models=cli.get_instance_map(node_index);links=cli.get_link_map(node_index)
 assert len(models)==1202 and len(links)==EXPECTED_LINKS,(len(models),len(links))
 (ROOT/'owned-bridges.json').write_text(json.dumps(sorted(links)))
 (ROOT/'instance-models.json').write_text(json.dumps({k:v.__dict__ for k,v in models.items()},default=lambda x:x.__dict__))
 configs={iid:{'instance_id':iid,'link_infos':{},'end_infos':{}} for iid in models}
 for link in links.values():
  for end_idx,end in enumerate(link.end_infos):
   other=link.end_infos[1-end_idx]
   configs[end.instance_id]['link_infos'][link.link_id]=link.address_infos[end_idx]
   configs[end.instance_id]['end_infos'][link.link_id]={'instance_id':other.instance_id,'type':other.instance_type}
 for iid,config in configs.items():cli.put_instance_config(node_index,iid,json.dumps(config))
 state(f'creating_1202_containers_and_{EXPECTED_LINKS}_bridges')
 deadline=time.time()+1500
 while True:
  guard();rows=containers();existing=set(cmd(['docker','exec',anchor,'sh','-c','ls /sys/class/net']).split());bridges=sum(lid in existing for lid in links)
  state(f'creating_1202_containers_and_{EXPECTED_LINKS}_bridges',created=len(rows),bridges=bridges)
  if DEMO and rows:break
  if bridges==EXPECTED_LINKS and len(rows)==1202:break
  if time.time()>deadline:raise RuntimeError('Bounded creation deadline exceeded')
  time.sleep(10)
 # Start grounds first, then satellites in orbit order. Batch 20 with 5-second pauses.
 ordered=sorted(models.values(),key=lambda i:(i.type=='Satellite',int(i.extra.get('OrbitIndex','0')),int(i.extra.get('SatelliteIndex','0'))))
 if DEMO:
  demo_runtime.start_available(ROOT,guard,state,containers,lab.api,cli,node_index,ordered,links)
 started=set();enabled=set();requested=set();deadline=time.time()+1800
 def enable_ready():
  for lid,link in links.items():
   if lid not in enabled and all(end.instance_id in started for end in link.end_infos):
    guard();link.enable=True;cli.put_link(link);enabled.add(lid);time.sleep(.2)
 for offset in range(0,len(ordered),20):
  demo_runtime.checkpoint(ROOT,guard)
  guard();batch=ordered[offset:offset+20]
  for i in batch:
   demo_runtime.checkpoint(ROOT,guard)
   lab.api('instance/start',{'node_index':node_index,'instance_id':i.instance_id});requested.add(i.instance_id);time.sleep(.15)
  wait=time.time()+120
  while True:
   guard();running=containers(False);started={r['Names'].split('_',1)[1] for r in running}
   if requested<=started:break
   if time.time()>wait:raise RuntimeError('Node batch did not start')
   time.sleep(2)
  enable_ready()
  state('starting_in_batches',started=len(started),requested=len(requested),links_enabled=len(enabled),target=1202)
  if not DEMO and time.time()>deadline:raise RuntimeError('Bounded startup deadline exceeded')
  time.sleep(5)
 enable_ready();assert len(enabled)==EXPECTED_LINKS
 state('all_1200_satellites_and_2_grounds_started',links_enabled=len(enabled))
 if DEMO:
  demo_runtime.hold(ROOT,guard,'1200卫星及2地面站均运行；演示部署完成，尚未验收全网路由或吞吐量','all_nodes_running')

 state('waiting_for_all_passive_ospf_configurations')
 directory=ROOT/'runtime/share/ospf-ready';deadline=time.time()+600
 while True:
  guard();ready=[]
  for iid,i in models.items():
   if i.type!='Satellite':continue
   path=directory/(iid+'.json')
   try:
    ack=json.loads(path.read_text())
    expected=sorted(v['IPV4'] for name,v in configs[iid]['link_infos'].items() if configs[iid]['end_infos'][name]['type']=='Satellite')
    if ack['passive'] and sorted(ack['networks'])==expected:ready.append(iid)
   except (FileNotFoundError,json.JSONDecodeError):pass
  state('waiting_for_all_passive_ospf_configurations',ready=len(ready),expected=1200)
  if len(ready)==1200:break
  if time.time()>deadline:raise RuntimeError('Some nodes did not acknowledge complete passive OSPF configuration')
  time.sleep(5)
 # Configuration control has its own container and CPU/memory budget.
 nodes=json.loads(cmd(['docker','inspect',*[r['Names'] for r in containers()]],timeout=120))
 targets=[]
 for row in nodes:
  if not row['Name'].startswith('/Satellite_'):continue
  iid=row['Config']['Hostname'];c=configs[iid]
  interfaces=sorted(name for name in c['link_infos'] if c['end_infos'][name]['type']=='Satellite')
  targets.append(dict(id=row['Id'],pid=row['State']['Pid'],container=row['Name'].lstrip('/'),instance_id=iid,interfaces=interfaces,networks=sorted(c['link_infos'][name]['IPV4'] for name in interfaces)))
 (ROOT/'control-targets.json').write_text(json.dumps(sorted(targets,key=lambda r:r['instance_id']),indent=2))
 state('preparing_then_activating_ospf',satellites=1200)
 with (ROOT/'control.log').open('w') as out:
  process=subprocess.Popen(['docker','exec','bxr1200-control-20261121d','python3','-u',str(ROOT/'control_ospf.py')],stdout=out,stderr=subprocess.STDOUT)
  while process.poll() is None:guard();time.sleep(5)
 if process.returncode:raise RuntimeError('OSPF control failed; inspect control.log')
 assert (ROOT/'all-activated').exists()
 (ROOT/'protocol-resumed').touch()
 redis=lab.redis_client()
 (ROOT/'redis-modified').touch()
 for pattern in ['topo:*','telemetry:queue:*','te:policy:*']:
  keys=list(redis.scan_iter(pattern))
  if keys:redis.delete(*keys)
 redis.delete('te:demands','te:flow:dst_ip','policy_queue','te:mode')
 redis.set('te:traffic:external_control','1')
 redis.hset('te:experiment:scenario',mapping={'geometry_time':when.isoformat(),'failure_step':'0','topology_mode':'fixed_all_links_up','trial':TRIAL,'scale':SCALE})
 current_models=cli.get_instance_map(node_index)
 traffic=TrafficManager(cli,load_traffic_config(str(OPEN/'TopoConfigurators/Standard/traffic.json')))
 traffic.update(current_models,{node_index:links})
 demands=json.loads(redis.get('te:demands') or '[]');assert len(demands)==24,len(demands)
 (ROOT/'demands.json').write_text(json.dumps(demands,indent=2))
 cli.close()
 with (ROOT/'trial-containers-after-deployment.json').open('w') as out:
  subprocess.run(['docker','inspect',*[r['Names'] for r in containers()]],stdout=out,check=True,timeout=120)
 (ROOT/'trial-container-ids.json').write_text(json.dumps(containers(),indent=2))
 state('deployment_complete',satellites=1200,grounds=2,links=EXPECTED_LINKS,demands=24,scale=SCALE)
 (ROOT/'deployment-complete').touch()
def main():
 try:
  with (LAB/'runtime/experiment.lock').open('a') as lock:
   fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);run()
 except BaseException as exc:
  if DEMO and not (ROOT/'ABORT').exists():
   demo_runtime.hold(ROOT,guard,repr(exc)+'；本轮停止新增工作，保留网页和已运行节点，执行clean退出')
  state('failed',error=repr(exc));traceback.print_exc();(ROOT/'deployment-failed').write_text(repr(exc))
  raise

if __name__=='__main__':main()
