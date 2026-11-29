#!/usr/bin/env python3
"""Portable, standard-library-only cleanup for a legacy local OpenSN project."""
import argparse,fcntl,json,re,subprocess,time,urllib.request
from pathlib import Path

NODE=re.compile(r'(Satellite|GroundStation)_[0-9a-f]{8}')
HTTP=urllib.request.build_opener(urllib.request.ProxyHandler({}))

def command(argv,timeout=60):
 p=subprocess.run(list(map(str,argv)),capture_output=True,text=True,timeout=timeout)
 if p.returncode:raise RuntimeError('命令失败: '+' '.join(map(str,argv[:4]))+' '+p.stderr[-1000:])
 return p.stdout

def inspect(names):
 return json.loads(command(['docker','inspect',*names])) if names else []

def api(path):
 with HTTP.open('http://127.0.0.1:8080/api/'+path,timeout=15) as response:row=json.load(response)
 if row.get('code')!=0:raise RuntimeError('拓扑API失败: '+str(row))
 return row.get('data') or []

def owned_service(row,root):
 labels=row['Config'].get('Labels') or {}
 if labels.get('opensn.lab')!=str(root) or labels.get('opensn.trial'):
  raise RuntimeError('服务不属于本目录普通实验: '+row['Name'])

def owned_node(row,root,share):
 labels=row['Config'].get('Labels') or {}
 if labels.get('opensn.lab',str(root))!=str(root) or labels.get('opensn.trial'):
  raise RuntimeError('节点归属不符: '+row['Name'])
 if row['HostConfig'].get('AutoRemove'):raise RuntimeError('节点自动删除配置不满足保留要求: '+row['Name'])
 if not any(m.get('Destination')=='/share' and m.get('Source')==share for m in row.get('Mounts',[])):
  raise RuntimeError('节点共享目录不属于当前部署: '+row['Name'])

def bridges(ids):
 rows=json.loads(command(['ip','-j','-d','link','show']))
 return sorted(r['ifname'] for r in rows if r['ifname'] in ids and r.get('linkinfo',{}).get('info_kind')=='bridge')

def validate_topology(instances,links):
 names={}
 for row in instances:
  name=row['type']+'_'+row['instance_id']
  if not NODE.fullmatch(name) or row.get('node_index',0)!=0:raise RuntimeError('不支持的节点/分布式拓扑')
  names[name]=row['instance_id']
 if not names:raise RuntimeError('缺少当前拓扑元数据，拒绝猜测清理范围')
 ids=set(names.values());link_ids=[]
 for row in links:
  if not re.fullmatch('[0-9a-f]{8}',row['link_id']) or row.get('node_index',0)!=0 or not set(row['connect_instance'])<=ids:
   raise RuntimeError('链路身份或端点不完整')
  link_ids.append(row['link_id'])
 return names,link_ids

def refresh(plan,root):
 if plan['project_root']!=str(root):raise RuntimeError('归档不属于本目录')
 existing=set(command(['docker','ps','-a','--no-trunc','--format','{{.ID}}']).splitlines())
 for row in inspect([r['Id'] for r in plan['nodes'] if r['Id'] in existing]):owned_node(row,root,plan['share'])
 by_name={r['Name']:r for r in plan['services']}
 current_names=set(command(['docker','ps','-a','--format','{{.Names}}']).splitlines())
 for row in inspect([n for n in ['opensn_node_daemon','opensn_etcd'] if n in current_names]):
  owned_service(row,root)
  if row['Name'] not in by_name or row['Id']!=by_name[row['Name']]['Id']:raise RuntimeError('管理服务已经更换，拒绝操作新实验')
 running=command(['docker','ps','--format','{{.Names}}']).splitlines()
 selected={r['Name'].lstrip('/') for r in plan['nodes']}
 if any(NODE.fullmatch(n) and n not in selected for n in running):raise RuntimeError('存在另一套运行节点，拒绝停止共享管理服务')
 return existing,set(running)

def build_plan(root):
 running=set(command(['docker','ps','--format','{{.Names}}']).splitlines())
 if 'opensn_node_daemon' not in running:
  pointer=root/'runtime/cleanup-legacy-current.json'
  if not pointer.is_file():raise RuntimeError('NodeDaemon未运行且没有本工具清理归档，拒绝猜测')
  archive=Path(json.loads(pointer.read_text())['archive']).resolve()
  if not archive.is_relative_to((root/'runtime').resolve()):raise RuntimeError('清理归档路径不属于本目录')
  plan=json.loads((archive/'plan.json').read_text());refresh(plan,root);return plan
 services=inspect([n for n in ['opensn_node_daemon','opensn_etcd'] if n in running])
 for row in services:owned_service(row,root)
 daemon=next(r for r in services if r['Name']=='/opensn_node_daemon')
 if daemon['HostConfig']['NetworkMode']!='host':raise RuntimeError('私有网络实验应使用lab1200专用清理器')
 work=Path(daemon['Config']['WorkingDir'])
 if not work.is_relative_to(root/'runtime'):raise RuntimeError('部署工作目录不属于本项目')
 share=str(work/'runtime/share');instances=api('instance/');links=api('link/')
 names,link_ids=validate_topology(instances,links)
 all_names=set(command(['docker','ps','-a','--format','{{.Names}}']).splitlines())
 nodes=inspect(sorted(set(names)&all_names))
 for row in nodes:owned_node(row,root,share)
 plan=dict(project_root=str(root),share=share,nodes=nodes,services=services,instances=instances,links=links,bridges=bridges(link_ids),archive=None)
 refresh(plan,root);return plan

BRIDGE_CODE='''import pathlib,subprocess,sys,time
for name in sys.argv[1:]:
 path=pathlib.Path('/sys/class/net')/name
 if not path.exists():continue
 ports=path/'brif'
 if not ports.is_dir() or list(ports.iterdir()):raise RuntimeError('Bridge has ports or changed identity: '+name)
 subprocess.run(['ip','link','del',name],check=True);time.sleep(.05)
'''

def summary(plan,root):
 _,running=refresh(plan,root)
 return dict(mode='preview',project_root=str(root),selected_nodes=len(plan['nodes']),running_nodes=sum(r['Name'].lstrip('/') in running for r in plan['nodes']),services=[r['Name'].lstrip('/') for r in plan['services'] if r['Name'].lstrip('/') in running],bridges=len(bridges(plan['bridges'])),preserved=['退出的数据节点容器及其日志','源码/结果/运行记录','镜像/卷','Redis数据','其他项目容器'],execute='确认归属和数量后，使用同一命令加 --apply')

def apply(plan,root):
 existing,running=refresh(plan,root)
 if not any(r['Name'].lstrip('/') in running for r in plan['nodes']+plan['services']) and not bridges(plan['bridges']):
  print('本轮已停止且没有剩余业务桥，无需重复清理。');return
 if plan.get('archive'):archive=Path(plan['archive'])
 else:
  archive=root/'runtime'/('cleanup-legacy-'+str(time.time_ns()));archive.mkdir(parents=True)
  plan['archive']=str(archive);(archive/'plan.json').write_text(json.dumps(plan,ensure_ascii=False,indent=2))
  # Required logical etcd backup happens before any container stop.
  etcd=next((r for r in plan['services'] if r['Name']=='/opensn_etcd' and r['Name'].lstrip('/') in running),None)
  if etcd:
   data=command(['docker','exec',etcd['Id'],'etcdctl','--endpoints=http://127.0.0.1:2379','get','','--prefix','-w','json'],timeout=30)
   snapshot=json.loads(data)
   if 'header' not in snapshot or not snapshot.get('kvs'):raise RuntimeError('etcd备份缺少有效拓扑数据，未停止容器')
   (archive/'etcd.json').write_text(data)
  for row in plan['services']:
   if row['Name'].lstrip('/') in running:
    with (archive/(row['Name'].lstrip('/')+'.log')).open('w') as output:
     subprocess.run(['docker','logs','--timestamps',row['Id']],stdout=output,stderr=subprocess.STDOUT,timeout=30,check=True)
  (root/'runtime/cleanup-legacy-current.json').write_text(json.dumps(dict(archive=str(archive))))
 refresh(plan,root)
 for row in plan['services']:
  if row['Name']=='/opensn_node_daemon' and row['Name'].lstrip('/') in running:command(['docker','stop','--time','5',row['Id']])
 for index,row in enumerate(plan['nodes'],1):
  if row['Name'].lstrip('/') in running:command(['docker','stop','--time','2',row['Id']]);time.sleep(.1)
  if index%20==0:print(f'已处理节点 {index}/{len(plan["nodes"])}',flush=True)
 pending=bridges(plan['bridges'])
 if pending:
  if not plan['nodes']:raise RuntimeError('缺少已核对的节点镜像')
  command(['docker','run','--pull','never','--rm','--network','host','--cap-add','NET_ADMIN','--cpus','.5','--memory','128m','--label','opensn.lab='+str(root),'--entrypoint','python3',plan['nodes'][0]['Image'],'-c',BRIDGE_CODE,*pending],timeout=max(120,len(pending)))
 for row in plan['services']:
  if row['Name']=='/opensn_etcd' and row['Name'].lstrip('/') in running:command(['docker','stop','--time','5',row['Id']])
 _,left=refresh(plan,root);remaining=[r['Name'] for r in plan['nodes']+plan['services'] if r['Name'].lstrip('/') in left];remaining_bridges=bridges(plan['bridges'])
 result=dict(time=time.time(),remaining_running=remaining,remaining_bridges=remaining_bridges,archive=str(archive))
 (archive/'verification.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
 if remaining or remaining_bridges:raise RuntimeError('回收核验未通过，查看归档')
 print(json.dumps(result,ensure_ascii=False,indent=2))

def main():
 parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--apply',action='store_true');args=parser.parse_args()
 cwd=Path.cwd().resolve()
 if cwd.name!='LEO_TE_Controller':parser.error('请先进入要清理的项目的LEO_TE_Controller目录')
 root=cwd.parent;plan=build_plan(root)
 if args.apply:
  with (root/'runtime/experiment.lock').open('a') as lock:
   try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
   except BlockingIOError:raise RuntimeError('实验锁被占用；先让本项目的测量结束，再清理')
   apply(plan,root)
 else:print(json.dumps(summary(plan,root),ensure_ascii=False,indent=2))

if __name__=='__main__':
 try:main()
 except Exception as exc:raise SystemExit('ERROR: '+str(exc))
