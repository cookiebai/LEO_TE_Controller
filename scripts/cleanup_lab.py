"""Preview and archive a bounded cleanup; never prune Docker or flush Redis."""
import base64,json,re,time
from pathlib import Path
from scripts import lab


def select_nodes(inspected, current_ids, include_exited=False):
    selected=[]
    for row in inspected:
        name=row['Name'].lstrip('/')
        if not re.fullmatch(r'(Satellite|GroundStation)_[0-9a-f]{8}',name):
            continue
        owned=any(m.get('Destination')=='/share' and Path(m['Source']).resolve().is_relative_to(lab.LAB.resolve()) for m in row.get('Mounts',[]))
        owner=(row.get('Config',{}).get('Labels') or {}).get('opensn.lab')
        if owner is not None and owner != str(lab.LAB):
            raise RuntimeError('节点归属标签不符: '+name)
        if not owned:
            raise RuntimeError('发现其他目录的节点，拒绝清理: '+name)
        iid=name.rsplit('_',1)[1]
        if iid in current_ids or (include_exited and row['State']['Status']=='exited'):
            selected.append(row)
    return selected


def build_plan(include_exited=False):
    lab.verify_ownership()
    names=lab.nodes(True)
    rows=json.loads(lab.command(['docker','inspect',*names])) if names else []
    services=[]
    for name in ['opensn_node_daemon','opensn_etcd']:
        if lab.has_container(name):
            row=json.loads(lab.command(['docker','inspect',name]))[0]
            if (row['Config'].get('Labels') or {}).get('opensn.lab')!=str(lab.LAB):
                raise RuntimeError('服务归属不符: '+name)
            if name=='opensn_node_daemon' and row['HostConfig']['NetworkMode']!='host':
                raise RuntimeError('专用网络命名空间实验需使用其原始清理器，普通clean不处理')
            services.append(row)
    instances=lab.api('instance/') if lab.has_container('opensn_node_daemon') else []
    links=lab.api('link/') if lab.has_container('opensn_node_daemon') else []
    if any(r['State']['Status']!='exited' for r in rows) and not instances:
        raise RuntimeError('有未退出节点但缺少当前拓扑元数据；先恢复NodeDaemon，不猜测清理范围')
    ids={r['instance_id'] for r in instances}
    if any(r.get('node_index',0)!=0 for r in instances+links):
        raise RuntimeError('普通clean仅处理本机node_0；分布式部署需使用其专用清理器')
    unknown=[r['Name'] for r in rows if r['State']['Status']!='exited' and r['Name'].rsplit('_',1)[-1] not in ids]
    if unknown:
        raise RuntimeError('存在不属于当前拓扑的未退出节点，拒绝停止共享服务: '+str(unknown))
    link_ids=[]
    for row in links:
        if not re.fullmatch('[0-9a-f]{8}',row['link_id']) or not set(row['connect_instance'])<=ids:
            raise RuntimeError('链路端点/身份不完整，拒绝猜测')
        link_ids.append(row['link_id'])
    host=json.loads(lab.command(['ip','-j','-d','link','show']))
    bridges=[r['ifname'] for r in host if r['ifname'] in link_ids and r.get('linkinfo',{}).get('info_kind')=='bridge']
    selected=select_nodes(rows,ids,include_exited)
    # Unknown leftover bridges are deliberately not selected by name alone.
    return dict(nodes=selected,services=services,bridges=sorted(bridges),instances=instances,links=links,include_exited=include_exited)


def identity(plan):
    return sorted(r['Id'] for r in plan['nodes']+plan['services']),plan['bridges'],sorted(r['instance_id'] for r in plan['instances'])


def summary(plan):
    return dict(mode='preview',nodes=len(plan['nodes']),services=[r['Name'].lstrip('/') for r in plan['services']],bridges=len(plan['bridges']),
                node_names=[r['Name'].lstrip('/') for r in plan['nodes']],include_exited=plan['include_exited'],
                preserved=['results','runtime evidence','images','volumes','Redis keys/server','unrelated containers','unidentified old bridges'],
                execute='Add --apply to perform this cleanup; --include-exited additionally selects this project’s exited historical node containers.')


def apply(plan):
    if identity(build_plan(plan['include_exited']))!=identity(plan):
        raise RuntimeError('清理范围已变化，请重新预览')
    if not plan['nodes'] and not plan['services'] and not plan['bridges']:
        print('No selected experiment resources; nothing changed.')
        return
    archive=lab.RUNTIME/('cleanup-'+str(time.time_ns()));archive.mkdir(parents=True)
    (archive/'plan.json').write_text(json.dumps(plan,indent=2))
    # Abort before any container removal if current etcd state cannot be archived.
    if any(r['Name'].lstrip('/')=='opensn_etcd' for r in plan['services']):
        import etcd3
        client=etcd3.client(host='127.0.0.1',timeout=5)
        saved=[dict(key=base64.b64encode(meta.key).decode(),value=base64.b64encode(value).decode()) for value,meta in client.get_all()]
        (archive/'etcd.json').write_text(json.dumps(saved))
    client=lab.redis_client();raw=client.__class__(decode_responses=False,socket_timeout=5)
    saved=[]
    for key in raw.scan_iter():
        value=raw.dump(key)
        if value is not None:saved.append(dict(key=base64.b64encode(key).decode(),dump=base64.b64encode(value).decode(),pttl=raw.pttl(key)))
    (archive/'redis.json').write_text(json.dumps(saved))
    # Restore a prior measurement's explicitly recorded permanent neighbors first.
    from scripts import fixed_neighbors
    if fixed_neighbors.ACTIVE.exists():
        manifest=Path(json.loads(fixed_neighbors.ACTIVE.read_text())['manifest']).resolve()
        if not manifest.is_relative_to((lab.ROOT/'results/runs').resolve()):
            raise RuntimeError('固定邻居恢复清单不在本项目结果目录内')
        fixed_neighbors.restore(manifest)
    if identity(build_plan(plan['include_exited']))!=identity(plan):
        raise RuntimeError('备份后范围已变化，未执行删除')
    for row in plan['services']:
        if row['Name'].lstrip('/')=='opensn_node_daemon':lab.command(['docker','stop','--timeout','10',row['Id']])
    # Sequential stop/removal avoids a large simultaneous link teardown storm.
    for row in plan['nodes']:
        lab.command(['docker','rm','-f',row['Id']],timeout=60)
    if plan['bridges']:
        code='import pathlib,subprocess,sys,time\nfor n in sys.argv[1:]:\n p=pathlib.Path("/sys/class/net")/n/"brif"\n if list(p.iterdir()): raise RuntimeError("Bridge still has ports; refuse deletion: "+n)\n subprocess.run(["ip","link","del",n],check=True)\n time.sleep(.05)'
        lab.command(['docker','run','--rm','--privileged','--network','host','--cpus','0.5','--memory','128m','--entrypoint','python3','realssd/satellite-router','-c',code,*plan['bridges']],timeout=max(120,len(plan['bridges'])))
    for row in plan['services']:
        if row['Name'].lstrip('/')=='opensn_etcd':lab.command(['docker','stop','--timeout','10',row['Id']])
    remaining=set(lab.command(['docker','ps','-a','--no-trunc','--format','{{.ID}}']).splitlines())
    missing=[r['Id'] for r in plan['nodes'] if r['Id'] in remaining]
    host=json.loads(lab.command(['ip','-j','link','show']))
    leftover=sorted(set(plan['bridges']) & {r['ifname'] for r in host})
    result=dict(nodes_removed=len(plan['nodes']),remaining_selected_nodes=missing,remaining_selected_bridges=leftover,archive=str(archive))
    (archive/'verification.json').write_text(json.dumps(result,indent=2))
    if missing or leftover:raise RuntimeError('清理未完成，查看 '+str(archive))
    print(json.dumps(result,ensure_ascii=False,indent=2))
