#!/usr/bin/env python3
"""Protected local1200 workflow. Stage failures are printed with their own evidence."""
import argparse,fcntl,hashlib,json,math,os,re,shutil,subprocess,sys,time,traceback,tempfile
from datetime import datetime
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1];LAB=ROOT.parent
sys.path.insert(0,str(ROOT))
from scripts.check_1200_resources import check
from scripts.build_1200_demo import verified_binary
from scripts.cpu_layout import select_cpu_layout,render_cpu_layout
from deployment.scale1200.memory_policy import FORMAL_MEMORY_WARN_GIB,FORMAL_MEMORY_STOP_GIB,FORMAL_MEMORY_CRITICAL_GIB
from deployment.scale1200.measurement_records import verified_record_directory
BASE=LAB/'runtime/scale-tests/40x30';SOURCE=BASE/'20261121_controlfix';BACKEND=ROOT/'deployment/scale1200'
POINTER=BASE/'manual1200-current.json';PYTHON=LAB/'.venv/bin/python'
IMAGES=['realssd/satellite-router:latest','realssd/satellite-router:isis-ipv6-staged-20261207','realssd/ground-station:isis-ipv6-20261207','realssd/opensn_etcd','ubuntu:22.04']
SCALES=('40x30','60x20')
class Failure(RuntimeError):pass

def scale_parameters(scale):
 if scale not in SCALES:raise Failure('E_SCALE：1200节点支持40x30或60x20')
 orbits,per_orbit=map(int,scale.split('x'))
 return dict(scale=scale,orbits=orbits,satellites_per_orbit=per_orbit,expected_physical_links=2*orbits*per_orbit-per_orbit+2)

def validate_scale_config(path,parameters):
 topology=json.loads(path.read_text());instances=topology['instances'];links=topology['links']
 expected={(str(i),str(j)) for i in range(parameters['orbits']) for j in range(parameters['satellites_per_orbit'])}
 if len(instances)!=1202 or any(v['type']!='Satellite' for v in instances[:1200]) or any(v['type']!='GroundStation' for v in instances[1200:]):
  raise ValueError('应有1200颗卫星及末尾2个地面站')
 actual={(v['extra']['OrbitIndex'],v['extra']['SatelliteIndex']) for v in instances[:1200]}
 if actual!=expected or len(links)!=parameters['expected_physical_links']-2:raise ValueError('轨道编号或星间链路数量不匹配')

def request_abort(root,reason):
 fd,name=tempfile.mkstemp(prefix='.abort-',dir=root)
 try:
  with os.fdopen(fd,'w') as out:out.write(str(reason))
  os.replace(name,Path(root)/'ABORT')
 finally:
  if os.path.exists(name):os.unlink(name)

def cmd(argv,timeout=30):
 p=subprocess.run([str(x) for x in argv],capture_output=True,text=True,timeout=timeout)
 if p.returncode:raise Failure('命令失败: '+' '.join(map(str,argv[:5]))+'\n'+p.stderr[-2000:])
 return p.stdout

def read(path,default=None):
 try:return json.loads(path.read_text())
 except (OSError,json.JSONDecodeError):return default

def current():
 data=read(POINTER)
 if not data:raise Failure('E_NO_TRIAL：尚无本入口创建的轮次，先执行 preflight')
 p=Path(data['directory']).resolve()
 if p.parent!=BASE.resolve() or not p.name.startswith('manual1200_'):raise Failure('E_OWNERSHIP：轮次目录归属不符')
 return p

def preflight(probe=False,demo=False,scale='40x30',unlock_pcores=False,allow_current_ram=False,isl_mbps=None,ground_mbps=None,workload='24',load_mbps=None,protocols=None):
 result=check(SOURCE/'connection-guard.jsonl');errors=[];warnings=[]
 result['routing_protocol']='isis-level2-ipv6'
 parameters=scale_parameters(scale);result.update(parameters);slug=scale.replace('x','_')
 if unlock_pcores:result['unlock_pcores']=True
 for name,value in [('isl_bandwidth_bps',isl_mbps),('ground_bandwidth_bps',ground_mbps),('load_mbps',load_mbps)]:
  if value is not None and (not math.isfinite(value) or value<=0):raise Failure('E_PARAMETER：带宽和负载必须是有限正数')
 if isl_mbps is not None:result['isl_bandwidth_bps']=int(isl_mbps*1000000//8)
 if ground_mbps is not None:result['ground_bandwidth_bps']=int(ground_mbps*1000000//8)
 result['workload']=workload
 if protocols:
  if workload=='sixteen':raise Failure('E_PROTOCOL：16源业务使用独立UDP程序，不支持混合协议选项')
  if set(protocols)-{'udp-native','tcp-native','udp','tcp'}:raise Failure('E_PROTOCOL：不支持的打流协议')
  if any(v.endswith('-native') for v in protocols) and any(not v.endswith('-native') for v in protocols):raise Failure('E_PROTOCOL：不能混用原生打流和iperf3打流')
  result['protocols']=list(protocols)
 if load_mbps is not None:result['load_mbps']=float(load_mbps)
 if not (probe or demo):
  if allow_current_ram:
   if result['available_memory_gib']<24:errors.append('E_MEMORY：当前可用内存低于24GiB最低启动余量')
   elif result['status']!='eligible_for_protected_test':warnings.append('已启用--allow-current-ram跳过50.15GiB历史峰值准入，保留运行时6G/4G/2G内存保护。')
  elif result['status']!='eligible_for_protected_test':
   errors.append('E_REFERENCE：缺少有效的历史内存记录' if result['historical_trial_cgroup_peak_gib'] is None else 'E_MEMORY：可用内存低于历史峰值加8GiB余量；清理旧拓扑不等于满足总内存要求')
 try:result['cpu_layout']=select_cpu_layout(result['cpu_model'] or '',os.sched_getaffinity(0),unlock_pcores=unlock_pcores)
 except ValueError as exc:errors.append('E_CPU_LAYOUT：'+str(exc))
 try:
  running=[json.loads(x) for x in cmd(['docker','ps','--format','json']).splitlines()]
  result['running_containers']=[r['Names'] for r in running]
  if running:errors.append('E_OLD_DEPLOYMENT：仍有运行容器，先核对归属；本入口不会自动拆除旧网络')
  for name in IMAGES+(['leo-te-udp-probe:20261130'] if workload=='sixteen' else []):cmd(['docker','image','inspect',name,'--format','{{.Id}}'])
 except Exception as exc:errors.append('E_DOCKER_IMAGE：'+str(exc))
 if workload=='sixteen':
  if scale!='60x20':errors.append('E_WORKLOAD_SCALE：16源业务数据仅对应60x20拓扑')
  if not (LAB/'16个业务源.zip').is_file():errors.append('E_DEPENDENCY：缺少16源业务配置压缩包 '+str(LAB/'16个业务源.zip'))
 topology_path=LAB/f'OpenSN-Library/example/test_topologies/topology_config_{slug}.json'
 for f in [SOURCE/'NodeDaemon',BACKEND/'origin.json',ROOT/f'config/experiment_daemon_{slug}.json',topology_path]:
  if not f.is_file():errors.append('E_DEPENDENCY：缺少本地文件 '+str(f))
 if topology_path.is_file():
  try:validate_scale_config(topology_path,parameters)
  except (ValueError,KeyError,TypeError,OSError) as exc:errors.append('E_SCALE_CONFIG：'+str(exc))
 if scale!='40x30':warnings.append('60x20沿用40x30历史资源参考；尚未通过实机吞吐量验收。')
 hashes=read(SOURCE/'binary-sha256.json',{})
 if (SOURCE/'NodeDaemon').exists() and hashlib.sha256((SOURCE/'NodeDaemon').read_bytes()).hexdigest()!=hashes.get('NodeDaemon'):
  errors.append('E_BINARY：NodeDaemon与验收二进制哈希不符')
 for path,minimum in [('fs/inotify/max_user_instances',8192),('net/ipv4/neigh/default/gc_thresh3',9600),('net/ipv6/neigh/default/gc_thresh3',9600),('net/core/netdev_max_backlog',20000)]:
  try:
   actual=int((Path('/proc/sys')/path).read_text())
   if actual<minimum:(warnings if demo else errors).append(f'E_KERNEL_LIMIT：{path}={actual}，低于启动预设{minimum}')
  except OSError:errors.append('E_KERNEL_LIMIT：无法读取 '+path)
 result['disk_free_gib']=os.statvfs(LAB).f_bavail*os.statvfs(LAB).f_frsize/2**30
 result['startup_minimum_disk_gib']=14;result['runtime_stop_disk_gib']=12
 if result['disk_free_gib']<(4 if demo else 14):errors.append('E_DISK：演示至少需要4GiB启动余量' if demo else 'E_DISK：启动至少需14GiB磁盘余量（保护停止线12GiB，另留2GiB启动空间）')
 try:
  sessions=cmd(['ss','-Htn','state','established','( sport = :22 )'])
  if '100.75.217.62:' not in sessions:errors.append('E_SSH_PEER：现有保护预设的Tailscale SSH对端未连接，需更新保护探测对象')
 except Exception as exc:errors.append('E_SSH：'+str(exc))
 if probe and result['available_memory_gib']<14:errors.append('E_PROBE_HEADROOM：受限尝试至少需要14GiB可用内存，以保留宿主机余量')
 if probe:
  result.update(mode='bounded_probe',historical_peak_admission_waived=True,host_reserve_gib=10,probe_memory_max_gib=min(16,int(result['available_memory_gib']-10)),probe_cpu_quota=8,throughput_allowed=False)
  result['status']='bounded_probe_eligible' if not errors else 'bounded_probe_rejected'
 if demo:
  try:verified_binary()
  except Exception as exc:errors.append('E_DEMO_BINARY：'+str(exc)+'；运行 ../.venv/bin/python scripts/build_1200_demo.py')
  if result['available_memory_gib']<12:errors.append('E_DEMO_HEADROOM：演示启动至少保留12GiB可用内存；先核对旧实验或其他内存占用')
  limit=min(24,int(result['available_memory_gib']-6))
  result.update(mode='progressive_demo',historical_peak_admission_waived=True,demo_memory_max_gib=limit,demo_soft_memory_gib=max(1,limit-4),demo_host_soft_gib=8,demo_host_hard_gib=6,throughput_allowed=False,startup_minimum_disk_gib=4,runtime_stop_disk_gib=2)
  result['status']='demo_ready_to_attempt' if not errors else 'demo_start_blocked'
 result['warnings']=warnings
 if not (probe or demo):
  result.update(runtime_warn_memory_gib=FORMAL_MEMORY_WARN_GIB,runtime_stop_memory_gib=FORMAL_MEMORY_STOP_GIB,runtime_critical_memory_gib=FORMAL_MEMORY_CRITICAL_GIB)
 result.update(stage='S0_RESOURCE_CHECK',errors=errors,passed=not errors,test_started=False)
 if demo:
  print(f"[演示] 目标1200卫星＋2地面站；可用内存{result['available_memory_gib']:.2f}GiB；不按历史42GiB用量提前拒绝。",flush=True)
  print(f"[保护] 新增节点软暂停线{result['demo_soft_memory_gib']}GiB，实验内存硬上限{result['demo_memory_max_gib']}GiB；CPU仅用E核，总上限8核。",flush=True)
  print(f"[宿主机保护] 可用内存低于{result['demo_host_soft_gib']}GiB暂停新增启动，低于{result['demo_host_hard_gib']}GiB触发保护回收；SSH/隧道监测保留。",flush=True)
  print('[网页] 管理服务启动后打开原127.0.0.1:8080，在概览查看实际运行节点数量；VS只需转发8080。',flush=True)
  for value in warnings:print('[注意] '+value,flush=True)
  for value in errors:print('[不能初始化] '+value,flush=True)
 else:
  print(json.dumps(result,ensure_ascii=False,indent=2),flush=True)
 return result

def record(p,stage,**extra):
 row=dict(time=time.time(),stage=stage,**extra);(p/'launcher-state.json').write_text(json.dumps(row,ensure_ascii=False,indent=2));return row

def spawn(p,name,argv):
 with (p/(name+'.log')).open('a') as log:
  proc=subprocess.Popen([str(x) for x in argv],cwd=p,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
 row=dict(pid=proc.pid,argv=list(map(str,argv)))
 with (p/'launcher-processes.jsonl').open('a') as out:out.write(json.dumps(row)+'\n')
 return proc

def boot_helper(p,token):
 layout=read(p/'resource-admission.json')['cpu_layout']
 argv=['docker','run','--rm','--privileged','--pid','host','--network','none','--cpuset-cpus',layout['experiment'],'--cpus','.5','--memory','128m','--entrypoint','nsenter','ubuntu:22.04','-t','1','-m','-p','--','/bin/sh',p/'setup_host.sh']
 cmd(argv)
 common=['--label','opensn.trial='+p.name]
 cmd(['docker','run','-d','--rm','--init','--name','bxr1200-guard-'+token,*common,'--privileged','--pid','host','--network','host','--cpuset-cpus',layout['reserved'],'--cpus','.5','--memory','128m','--pids-limit','128','-v','/sys/fs/cgroup:/host-cgroup:rw','-v','/usr/bin/tailscale:/usr/bin/tailscale:ro','-v','/var/run/tailscale:/var/run/tailscale','-v',str(p)+':/evidence','-w','/evidence','--entrypoint','python3',IMAGES[0],'-u','guard.py'])
 deadline=time.monotonic()+30
 while True:
  g=read(p/'guard-latest.json',{})
  if g and not g.get('reasons') and 'reserved_cpu_busy_fraction' in g:break
  if time.monotonic()>deadline:raise Failure('E_GUARD：保护监测未就绪')
  time.sleep(1)
 cmd(['docker','run','-d','--rm','--init','--name','bxr1200-control-'+token,*common,'--privileged','--pid','host','--cgroupns','host','--network','none','--cgroup-parent','bxr1200-'+token+'.slice','--cpuset-cpus',layout['experiment'],'--cpus','2','--cpu-shares','262144','--memory','512m','--pids-limit','128','-v','/sys/fs/cgroup:/host-cgroup:rw','-v',str(LAB)+':'+str(LAB),'-w',p,'--entrypoint','sleep',IMAGES[0],'infinity'])

def snapshot(p,token,resources):
 layout=resources.get('cpu_layout') or select_cpu_layout('i9-13900K',range(32))
 resources=dict(resources,cpu_layout=layout,**scale_parameters(resources.get('scale','40x30')))
 for source in BACKEND.glob('*.py'):
  text=source.read_text().replace('20261121_controlfix',p.name).replace('20261121d',token).replace('/home/lenovo/bxr_lab',str(LAB)).replace('--uid=lenovo',f'--uid={os.getuid()}').replace('--gid=lenovo',f'--gid={os.getgid()}')
  text=render_cpu_layout(text,layout)
  compile(text,str(source),'exec');(p/source.name).write_text(text)
 probe=resources.get('mode')=='bounded_probe';demo=resources.get('mode')=='progressive_demo'
 binary=verified_binary() if demo else SOURCE/'NodeDaemon'
 (p/'NodeDaemon').write_bytes(binary.read_bytes());(p/'NodeDaemon').chmod(0o755)
 (p/'selected-binary.json').write_text(json.dumps(dict(mode=resources.get('mode','formal'),source=str(binary),sha256=hashlib.sha256(binary.read_bytes()).hexdigest())))
 limit=resources['demo_memory_max_gib'] if demo else resources['probe_memory_max_gib'] if probe else min(80,int(resources['total_memory_gib'])-8)
 high=max(1,limit-2) if (probe or demo) else max(1,limit-8)
 quota=800 if (probe or demo) else (2400 if resources.get('unlock_pcores') else 1600)
 if not (probe or demo):
  resources=dict(resources,runtime_warn_memory_gib=FORMAL_MEMORY_WARN_GIB,runtime_stop_memory_gib=FORMAL_MEMORY_STOP_GIB,runtime_critical_memory_gib=FORMAL_MEMORY_CRITICAL_GIB)
  guard=p/'guard.py';text=guard.read_text()
  needle="   if row['available_gib']<8:reasons.append('host memory headroom below 8GiB')"
  if text.count(needle)!=1 or text.count('if bad>=3:')!=1:raise Failure('E_GUARD_TEMPLATE：正式内存保护模板不匹配，未启动实验')
  text='from memory_policy import formal_host_memory\n'+text
  text=text.replace(needle,"   memory_policy=formal_host_memory(row['available_gib'])\n   row['memory_warnings']=memory_policy['warnings']\n   reasons.extend(memory_policy['reasons'])")
  text=text.replace('if bad>=3:',"if bad>=3 or any(r.startswith('E_MEMORY_CRITICAL:') for r in reasons):")
  compile(text,str(guard),'exec');guard.write_text(text)
 if probe:
  guard=p/'guard.py';text=guard.read_text()
  needle="   events=row['parent']['memory.events'] or ''"
  text=text.replace(needle,f"   if int(row['parent']['memory.current'] or '0') >= {high}*2**30:reasons.append('E_PROBE_BUDGET: experiment reached protected {high}GiB diagnostic memory budget; this is not physical-memory OOM')\n"+needle)
  text=text.replace("if row['available_gib']<8:","if row['available_gib']<10:").replace('below 8GiB','below 10GiB').replace('if bad>=3:','if bad>=1:')
  compile(text,str(guard),'exec');guard.write_text(text)

 if demo:
  guard=p/'guard.py';text=guard.read_text();needle="   events=row['parent']['memory.events'] or ''"
  text=text.replace(needle,f"   if int(row['parent']['memory.current'] or '0') >= {high}*2**30:reasons.append('E_DEMO_HARD: experiment reached {high}GiB hard protection line')\n"+needle)
  text=text.replace("if row['disk_free_gib']<12:","if row['disk_free_gib']<2:").replace('below 12GiB','below 2GiB')
  host_hard=resources.get('demo_host_hard_gib',8)
  text=text.replace("if row['available_gib']<8:",f"if row['available_gib']<{host_hard}:").replace('below 8GiB',f'below {host_hard}GiB')
  text=text.replace('if bad>=3:',"if bad>=3 or any(r.startswith('E_DEMO_HARD') for r in reasons):")
  compile(text,str(guard),'exec');guard.write_text(text)
 (p/'setup_host.sh').write_text(f'''#!/bin/sh
set -eu
/bin/systemd-run --unit=bxr1200-{token}-keeper --slice=bxr1200-{token}.slice --property=AllowedCPUs={layout['experiment']} --property=CPUQuota=1% /bin/sleep infinity
/bin/systemctl set-property --runtime bxr1200-{token}.slice AllowedCPUs={layout['experiment']} CPUQuota={quota}% CPUWeight=10 IOWeight=10 MemoryHigh={high}G MemoryMax={limit}G MemorySwapMax=0 TasksMax=32768
''')
 (p/'resource-admission.json').write_text(json.dumps(resources,ensure_ascii=False,indent=2))
 (p/'backend-manifest.json').write_text(json.dumps({f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in p.glob('*.py')},indent=2))

def stage_status(p):
 errors=[]
 for name in ['guard-triggered.json','deployment-failed','admission-failed','validation-failed','launcher-error.json','supervisor-error.json']:
  f=p/name
  if f.exists():errors.append(dict(source=name,detail=f.read_text()[:3000]))
 states={}
 for name in ['launcher','deployment','demo','control','fib-gate','admission','validation','cleanup']:
  row=read(p/(name+'-state.json'))
  if row:states[name]=row
 result=read(p/'measurement-result.json');quality=None
 if result and result.get('result_directory'):
  directory=verified_record_directory(result,p,ROOT)
  if directory is None:
   result=dict(result,result_directory=None,result_binding_error='记录目录与本轮benchmark日志不符；历史原始记录保留，未展示其结果')
  elif result.get('returncode')==0:
   d=read(directory/'result.json')
   if d:quality={k:d.get(k) for k in ['status','completed_cycles','phase_stable','paired_load_valid','mean_improvement_percent','target_met']}
 return dict(trial=p.name,scale=read(p/'resource-admission.json',{}).get('scale','40x30'),states=states,errors=errors,ready=(p/'all-node-fib-passed').exists(),cleanup=read(p/'supervisor-finished.json'),measurement=result,quality=quality,progress=read(p/'demo-progress.json'),memory_warnings=read(p/'guard-latest.json',{}).get('memory_warnings',[]))

def show(p):
 row=stage_status(p);print(json.dumps(row,ensure_ascii=False,indent=2),flush=True);return row

def wait(p,action):
 last=None;heartbeat=0
 while True:
  row=stage_status(p);brief={k:v for k,v in row['states'].items() if k!='launcher'}
  if row.get('memory_warnings'):brief['memory_warnings']=row['memory_warnings']
  if row.get('progress'):
   progress=row['progress'];brief['actual_nodes']={k:progress.get(k) for k in ['created','running_satellites','running_grounds','sampling_error']}
  text=json.dumps(brief,ensure_ascii=False)
  if text!=last or time.monotonic()-heartbeat>20:
   print('['+datetime.now().strftime('%H:%M:%S')+'] '+text,flush=True);last=text;heartbeat=time.monotonic()
  if row['errors']:
   show(p);raise Failure('E_STAGE：上方已列出失败阶段和原始原因；使用 logs 查看对应日志。保护/清理程序会继续运行。')
  if action=='prepare' and row['ready']:
   print('[S4_READY] 1200节点路由验收通过；下一步执行 benchmark。',flush=True);return
  if row['cleanup']:
   show(p)
   if row['cleanup']['cleanup_returncode']!=0:raise Failure('E_CLEANUP：资源释放未通过核验')
   if action=='clean':return
   if action=='benchmark' and row['measurement'] and row['measurement']['returncode']==0:
    q=row['quality'] or {}
    if read(p/'resource-admission.json',{}).get('workload')=='sixteen':
     if q.get('status')=='completed' and q.get('paired_load_valid'):
      print('[S7_COMPLETE_EXPERIMENTAL] 16源汇总测量完成；未执行原24流的阶段稳定性或15%目标验收。');return
     raise Failure('E_MEASUREMENT_QUALITY：16源汇总测量未通过配对负载检查')
    if q.get('status')=='completed' and q.get('phase_stable') and q.get('paired_load_valid'):
     print('[S7_COMPLETE] 测量有效性通过；target_met单独表示提升目标。');return
    raise Failure('E_MEASUREMENT_QUALITY：测量流程结束，但阶段稳定性/负载有效性未通过，不能作为有效提升验收')
   raise Failure('E_NOT_READY：本轮已结束，不能继续部署或测量')
  time.sleep(5)

def prepare(probe=False,demo=False,scale='40x30',**kw):
 resources=preflight(probe=probe,demo=demo,scale=scale,**kw)
 if not resources['passed']:raise Failure('S0未通过：没有清理旧拓扑、创建1200节点或修改内核参数。')
 BASE.mkdir(parents=True,exist_ok=True)
 with (BASE/'manual1200-launch.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  old=read(POINTER)
  if old and not (Path(old['directory'])/'supervisor-finished.json').exists():raise Failure('E_ACTIVE_TRIAL：上轮未核验结束，先status/clean')
  token=datetime.now().strftime('%Y%m%dx%H%M%S');p=BASE/('manual1200_'+token);p.mkdir()
  snapshot(p,token,resources);POINTER.write_text(json.dumps(dict(directory=str(p))))
  record(p,'S1_START_PROTECTION',token=token)
  try:
   boot_helper(p,token)
  except BaseException as exc:
   record(p,'S1_FAILED',error=repr(exc))
   # Before launching the deployer no nodes/services/fabric can exist. Remove only
   # the two exact temporary helpers and this trial's empty keeper/slice.
   for role in ['control','guard']:
    subprocess.run(['docker','stop','--timeout','2','bxr1200-'+role+'-'+token],capture_output=True,timeout=15)
   for unit in ['bxr1200-'+token+'-keeper.service']:
    subprocess.run(['docker','run','--rm','--privileged','--pid','host','--network','none','--entrypoint','nsenter','ubuntu:22.04','-t','1','-m','-p','--','/bin/systemctl','stop',unit],capture_output=True,timeout=20)
   group=Path('/sys/fs/cgroup/bxr1200.slice')/('bxr1200-'+token+'.slice')
   empty=not group.exists() or (group/'pids.current').read_text().strip()=='0'
   if empty:
    (p/'supervisor-finished.json').write_text(json.dumps(dict(time=time.time(),cleanup_returncode=0,stage='setup_rollback_no_deployment_started')))
   (p/'launcher-error.json').write_text(json.dumps({'error':repr(exc),'stage':'S1_START_PROTECTION'}));raise
  spawn(p,'supervisor',[PYTHON,'-u',p/'supervise.py'])
  spawn(p,'monitor',[PYTHON,'-u',p/'monitor.py'])
  spawn(p,'diagnostics',['docker','exec','bxr1200-control-'+token,'python3','-u',p/'diagnose.py'])
  if demo:spawn(p,'demo-progress',[PYTHON,'-u',p/'demo_progress.py'])
  if not demo:spawn(p,'admission',['docker','exec','bxr1200-control-'+token,'python3','-u',p/'finish_admission.py'])
  if not demo:spawn(p,'validation',[PYTHON,'-u',p/'validate_and_measure.py'])
  spawn(p,'deploy',[PYTHON,'-u',p/'deploy.py'])
  record(p,'S2_DEPLOY_AND_ROUTE',token=token)
 try:
  wait(p,'demo' if demo else 'prepare')
  if probe:
   (p/'probe-result.json').write_text(json.dumps({'outcome':'all_1200_routes_verified_within_probe_budget','throughput_tested':False}))
   request_abort(p,'Bounded deployment probe completed; no throughput request')
   print('[PROBE_COMPLETE] 部署/路由检查完成，未测吞吐量；正在自动释放本轮资源。',flush=True)
   while not (p/'supervisor-finished.json').exists():time.sleep(5)
   show(p)
 except KeyboardInterrupt:
  request_abort(p,'User interrupted foreground deployment; request protected release')
  raise

def retry_cleanup(p):
 """Retry only an ended failed cleanup, preserving the previous attempt."""
 with (p/'cleanup-retry.lock').open('a') as lock:
  try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:raise Failure('E_CLEANUP_RUNNING：已有清理重试在运行，请查看status')
  previous=read(p/'supervisor-finished.json')
  if not previous or previous.get('cleanup_returncode')==0:raise Failure('E_RETRY_STATE：只对已结束且失败的清理使用--retry')
  for name in ['before-containers.json','supervise.py','cleanup.py','redis_archive.py','abort_request.py']:
   if not (p/name).is_file():raise Failure('E_SETUP：缺少本轮清理依赖 '+name)
  helper='bxr1200-cleanup-'+p.name.removeprefix('manual1200_')
  if cmd(['docker','ps','--filter','name=^/'+helper+'$','--format','{{.Names}}']).strip():raise Failure('E_CLEANUP_RUNNING：本轮清理容器仍在运行，不重复启动')
  sessions=cmd(['ss','-tin','state','established','( sport = :22 )'])
  rtts=[float(v) for v in re.findall(r'\brtt:([0-9.]+)/',sessions)]
  if not rtts or max(rtts)>=250:raise Failure('E_CLEANUP_CONNECTION：当前SSH缺失或RTT不低于250ms；保持现场，连接恢复后重试')
  guard=read(p/'guard-latest.json',{})
  if not (p/'guard-triggered.json').exists() and (time.time()-guard.get('time',0)>=25 or guard.get('consecutive_bad')):
   raise Failure('E_CLEANUP_GUARD：当前轮次保护监测不可用，暂不重启原清理器')
  audit=p/'cleanup-attempts'/datetime.now().strftime('%Y%m%d_%H%M%S_%f');audit.mkdir(parents=True)
  for name in ['supervisor-finished.json','supervisor-error.json','cleanup.log','cleanup-state.json','guard-triggered.json','cleanup-containers.jsonl','trial-containers-before-cleanup.json','final-resources.json','cleanup-verification.json','redis-final.json','etcd-final-keys.json']:
   source=p/name
   if source.is_file():shutil.copy2(source,audit/name)
  (audit/'retry-request.json').write_text(json.dumps(dict(time=time.time(),trial=p.name,ssh_rtt_ms=rtts,previous_result=previous),ensure_ascii=False,indent=2))
  # These active status files are now preserved in the attempt archive. The
  # original supervisor writes a fresh result and log for this explicit retry.
  (p/'supervisor-finished.json').unlink()
  if (p/'supervisor-error.json').exists():(p/'supervisor-error.json').unlink()
  proc=spawn(p,'supervisor-retry',[PYTHON,'-u',p/'supervise.py'])
  print('[S8_RETRY] 旧记录保留在 '+str(audit)+'；仅重试本轮原始清理器。',flush=True)
  while not (p/'supervisor-finished.json').exists():
   error=read(p/'supervisor-error.json')
   if error:raise Failure('E_CLEANUP_RETRY：'+json.dumps(error,ensure_ascii=False))
   if proc.poll() is not None and not (p/'supervisor-finished.json').exists():raise Failure('E_CLEANUP_RETRY：监督进程退出但未写入清理结果，查看supervisor-retry日志')
   print('[S8_CLEANUP] '+str(read(p/'cleanup-state.json',{'stage':'waiting'})),flush=True);time.sleep(10)
  row=show(p);return 0 if row['cleanup']['cleanup_returncode']==0 else 2

def main():
 parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=['preflight','prepare','probe','demo','status','benchmark','logs','clean']);parser.add_argument('--retry',action='store_true',help='仅clean：保留旧记录后重试已失败的本轮清理');parser.add_argument('--scale',choices=SCALES,help='preflight/prepare/probe/demo的拓扑规模，默认40x30');parser.add_argument('--unlock-pcores',action='store_true',help='显式扩展13900K实验CPU至8-31（默认不变）');parser.add_argument('--allow-current-ram',action='store_true',help='仅放宽历史内存准入，继续检查SSH和所有运行时保护');parser.add_argument('--isl-mbps',type=float,help='星间链路带宽(Mbps)');parser.add_argument('--ground-mbps',type=float,help='星地馈电链路带宽(Mbps)');parser.add_argument('--workload',choices=['24','sixteen'],default='24',help='业务负载类型');parser.add_argument('--load-mbps',type=float,help='目标总发送负载(Mbps)');parser.add_argument('--protocol',dest='protocols',action='append',choices=['udp-native','tcp-native','udp','tcp'],help='24流模式可重复指定；udp/tcp为iperf3；默认udp-native');args=parser.parse_args()
 if args.scale and args.action not in ('preflight','prepare','probe','demo'):parser.error('本轮规模由启动时确定；status/benchmark/logs/clean无需--scale')
 scale=args.scale or '40x30'
 if args.retry and args.action!='clean':parser.error('--retry仅适用于clean')
 kw={k:v for k,v in dict(unlock_pcores=args.unlock_pcores,allow_current_ram=args.allow_current_ram,isl_mbps=args.isl_mbps,ground_mbps=args.ground_mbps,workload=args.workload if args.workload!='24' else None,load_mbps=args.load_mbps,protocols=args.protocols).items() if v is not None and v is not False}
 if kw and args.action not in ('preflight','prepare','probe','demo'):parser.error('资源和业务选项必须在启动时确定')
 if args.action=='preflight':return 0 if preflight(scale=scale,**kw)['passed'] else 2
 if args.action=='prepare':prepare(scale=scale,**kw);return 0
 if args.action=='probe':prepare(probe=True,scale=scale,**kw);return 0
 if args.action=='demo':prepare(demo=True,scale=scale,**kw);return 0
 p=current()
 if args.action=='status':return 2 if show(p)['errors'] else 0
 if args.action=='logs':
  for name in ['deploy','demo-progress','control','admission','validation','benchmark','supervisor','supervisor-retry','cleanup']:
   f=p/(name+'.log')
   if f.exists():print('\n['+name+']\n'+'\n'.join(f.read_text(errors='replace').splitlines()[-20:]))
  f=p/'demo-node-errors.jsonl'
  if f.exists():print('\n[demo-node-errors]\n'+'\n'.join(f.read_text(errors='replace').splitlines()[-20:]))
  return 0
 if args.action=='clean':
  if args.retry:return retry_cleanup(p)
  if (p/'supervisor-finished.json').exists():
   row=show(p)
   if row['cleanup']['cleanup_returncode']!=0:print('[S8_FAILED] 上次清理失败；连接恢复后运行 ./lab1200.sh clean --retry。',flush=True)
   return 0 if row['cleanup']['cleanup_returncode']==0 else 2
  if not (p/'before-containers.json').exists():raise Failure('E_SETUP：启动阶段未建立部署清单；查看status，不猜测删除')
  request_abort(p,'Explicit lab1200 clean request');(p/'validation-finished').touch()
  # Existing errors remain evidence; clean waits for cleanup rather than rethrowing them.
  while not (p/'supervisor-finished.json').exists():
   print('[S8_CLEANUP] '+str(read(p/'cleanup-state.json',{'stage':'waiting'})),flush=True);time.sleep(10)
  show(p);return 0 if read(p/'supervisor-finished.json')['cleanup_returncode']==0 else 2
 if read(p/'resource-admission.json',{}).get('mode')=='progressive_demo':raise Failure('E_DEMO_ONLY：演示仅展示部署进度，不能绕过正式路由与测量准入')
 if read(p/'resource-admission.json',{}).get('mode')=='bounded_probe':raise Failure('E_PROBE_ONLY：受限尝试禁止吞吐量测量；不能使用probe绕过正式准入')
 if not (p/'all-node-fib-passed').exists() or not (p/'fib-gate-released').exists():raise Failure('E_NOT_READY：必须先完成1200节点与临时过滤移除验收')
 if (p/'ABORT').exists() or (p/'supervisor-finished.json').exists():raise Failure('E_TRIAL_ENDED：旧轮次已结束，不能使用历史ready标记重测')
 (p/'benchmark-requested').touch()
 try:wait(p,'benchmark')
 except KeyboardInterrupt:
  request_abort(p,'User interrupted measurement; protected cleanup requested');raise
 return 0
if __name__=='__main__':
 try:raise SystemExit(main())
 except KeyboardInterrupt:print('已请求停止新增工作；用 status/clean 核对资源释放。',file=sys.stderr);raise SystemExit(130)
 except Exception as exc:print('[FAILED] '+str(exc),file=sys.stderr);raise SystemExit(2)
