"""Pause dispatch without freezing live nodes or closing the web interface."""
import json,os,time
from pathlib import Path

def read(path,default=None):
 try:return json.loads(Path(path).read_text())
 except (OSError,json.JSONDecodeError):return default

def write(path,data):
 path=Path(path);tmp=path.with_name(path.name+'.tmp');tmp.write_text(json.dumps(data,ensure_ascii=False));os.replace(tmp,path)

def reasons(sample,settings):
 result=[]
 used=int(sample.get('parent',{}).get('memory.current') or '0')/2**30
 if used>=settings['demo_soft_memory_gib']:result.append(f"实验内存{used:.2f}GiB接近软停止线{settings['demo_soft_memory_gib']}GiB")
 host_soft=settings.get('demo_host_soft_gib',10)
 if sample.get('available_gib',0)<host_soft:result.append(f'宿主机可用内存低于{host_soft}GiB，暂停新增节点')
 if sample.get('disk_free_gib',0)<3:result.append('磁盘可用空间低于3GiB，暂停新增节点')
 return result

def checked_guard(root,hard_guard):
 try:hard_guard()
 except BaseException as exc:
  if not (Path(root)/'ABORT').exists():
   try:from .abort_request import request_abort
   except ImportError:from abort_request import request_abort
   request_abort(root,'Demo protection unavailable: '+repr(exc))
  raise

def checkpoint(root,hard_guard):
 root=Path(root);settings=read(root/'resource-admission.json',{})
 if settings.get('mode')!='progressive_demo':return
 paused=False
 while True:
  checked_guard(root,hard_guard);settings=read(root/'resource-admission.json',settings);sample=read(root/'guard-latest.json',{});why=reasons(sample,settings)
  if not why:
   if paused:write(root/'demo-state.json',dict(time=time.time(),stage='resuming',message='余量恢复，继续分批启动'))
   return
  paused=True
  write(root/'demo-state.json',dict(time=time.time(),stage='paused_for_resources',reasons=why,message='暂停新增节点；已运行节点与网页保持，使用status查看或clean结束'))
  time.sleep(5)

def hold(root,hard_guard,message,stage='stalled'):
 root=Path(root);write(root/'demo-state.json',dict(time=time.time(),stage=stage,message=message))
 while True:checked_guard(root,hard_guard);time.sleep(5)

def start_available(root,hard_guard,state,containers,api,cli,node_index,ordered,links):
 """Start available containers and keep trying others after one node fails."""
 root=Path(root);attempts={};retry_after={};enabled={lid for lid,link in links.items() if getattr(link,'enable',False)};last_progress=time.monotonic();previous=None
 while True:
  checkpoint(root,hard_guard);checked_guard(root,hard_guard)
  rows=containers();available={r['Names'].split('_',1)[1] for r in rows}
  running={r['Names'].split('_',1)[1] for r in rows if r['State']=='running'}
  progress=(len(available),len(running))
  if progress!=previous:last_progress=time.monotonic();previous=progress
  state('demo_starting_available_nodes',created=len(available),running=len(running),target=len(ordered),start_requests=sum(attempts.values()))
  for lid,link in links.items():
   if lid not in enabled and all(e.instance_id in running for e in link.end_infos):
    checkpoint(root,hard_guard);checked_guard(root,hard_guard)
    try:link.enable=True;cli.put_link(link);enabled.add(lid)
    except Exception as exc:
     with (root/'demo-node-errors.jsonl').open('a') as out:out.write(json.dumps(dict(time=time.time(),link_id=lid,error=repr(exc)))+'\n')
    time.sleep(.2)
  if len(running)==len(ordered):hold(root,hard_guard,'全部目标容器均运行，尚未验收全网路由或吞吐量','all_nodes_running')
  eligible=[i for i in ordered if i.instance_id in available-running and attempts.get(i.instance_id,0)<2 and time.monotonic()>=retry_after.get(i.instance_id,0)]
  batch=eligible[:20];requested=[]
  for i in batch:
   checkpoint(root,hard_guard);checked_guard(root,hard_guard);attempts[i.instance_id]=attempts.get(i.instance_id,0)+1
   try:api('instance/start',{'node_index':node_index,'instance_id':i.instance_id});requested.append(i.instance_id)
   except Exception as exc:
    with (root/'demo-node-errors.jsonl').open('a') as out:out.write(json.dumps(dict(time=time.time(),instance_id=i.instance_id,error=repr(exc)))+'\n')
   retry_after[i.instance_id]=time.monotonic()+30;time.sleep(.15)
  if requested:
   deadline=time.monotonic()+120
   while True:
    checked_guard(root,hard_guard);rows=containers();actual={r['Names'].split('_',1)[1] for r in rows if r['State']=='running'}
    if set(requested)<=actual:break
    if time.monotonic()>deadline:
     with (root/'demo-node-errors.jsonl').open('a') as out:out.write(json.dumps(dict(time=time.time(),error='batch start timed out; continue other available nodes',pending=sorted(set(requested)-actual)))+'\n')
     break
    time.sleep(2)
  if time.monotonic()-last_progress>180 and not batch:
   hold(root,hard_guard,f'连续3分钟无新增进展，已创建{len(available)}，实际运行{len(running)}/{len(ordered)}；保留网页，查看logs后clean结束')
  time.sleep(5)
