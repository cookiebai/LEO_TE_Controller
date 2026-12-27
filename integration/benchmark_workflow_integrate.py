"""Platform-batched continuous benchmark; only the elected node publishes policies."""

import argparse
import fcntl
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import redis
import yaml

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from integration.workflow_integrate import controller_address,local_addresses,launch_monitor,run_module,wait_for_reports,smoke_demands
from integration.queue_db_integrate import redis_client, start,make_url,STATE_DIR,PORT
from integration.lsdb_integrate import node_identity,write_json
from integration.throughput_store_integrate import sync_run,mark_te,collect,token
from integration.policy_apply_integrate import DEFAULT_POLICY_OWNER, prepare_local, dispatch, wait_worker
from integration.feeder_lsdb_integrate import add_feeder_arguments, feeder_config, solver_arguments, unicast_ipv6

RUNTIME=Path('/run/leo-te')
BIN=ROOT/'throughput/bin'
TRAFFIC_SOURCE_STATUS=Path('/run/traffic-source/status.json')


def redis_now(client):
    s,u=client.time();return int(s)+int(u)/1e6


def endpoint_token(value):
    value=str(value or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,96}',value) or value in ('.','..'):
        raise ValueError('Invalid explicit node/endpoint identifier')
    return value


def satellite_node(node):
    return isinstance(node,str) and re.fullmatch(r'L\d{4}',node) is not None


def satellite_identities():
    identities=set()
    for address in local_addresses():
        if ':' in address:
            identity=node_identity(address+'/128')
            if identity:identities.add(identity[0])
    try:
        name=json.loads(Path('/cfg.sh').read_text()).get('name')
        if re.fullmatch(r'L\d{4}',str(name)):identities.add(name)
    except (OSError,ValueError,TypeError,AttributeError):pass
    return identities


def satellite_neighbor_name(value):
    token=str(value or '').strip().removesuffix('.00')
    match=re.fullmatch(r'[Ll](\d{2})(\d{2})',token)
    if match:
        ring,node=map(int,match.groups())
        if 1<=ring<=99 and 1<=node<=99:return f'L{ring:02d}{node:02d}'
        return None
    parts=token.lower().split('.')
    if len(parts)!=3 or parts[0]!='0000' or any(not re.fullmatch(r'[0-9a-f]{4}',part) for part in parts):
        return None
    ring,node=int(parts[1],16),int(parts[2],16)
    if 1<=ring<=99 and 1<=node<=99:return f'L{ring:02d}{node:02d}'
    return None


def up_satellite_neighbors(neighbor_text,area='SRv6'):
    neighbors=set();current_area=None;area_seen=False
    for raw in str(neighbor_text or '').splitlines():
        line=raw.strip()
        if line.startswith('Area '):
            current_area=line[5:].strip().removesuffix(':')
            area_seen=True
            continue
        fields=line.split()
        if len(fields)<4 or not fields[2].isdigit() or fields[3].lower()!='up':
            continue
        if area_seen and current_area!=area:
            continue
        peer=satellite_neighbor_name(fields[0])
        if peer:neighbors.add(peer)
    return sorted(neighbors)


def isis_neighbor_text(timeout=5):
    try:
        reply=subprocess.run(['vtysh','-c','show isis neighbor'],capture_output=True,text=True,timeout=timeout)
    except (OSError,subprocess.SubprocessError):
        return ''
    return reply.stdout if reply.returncode==0 else ''


def independent_endpoint(value):
    try:
        name=endpoint_token(value)
    except (ValueError,TypeError):
        return None
    return None if satellite_node(name) else name


def traffic_status_node(path=TRAFFIC_SOURCE_STATUS):
    try:
        return independent_endpoint(json.loads(Path(path).read_text()).get('node'))
    except (OSError,ValueError,TypeError,AttributeError):
        return None


def automatic_traffic_source_node(*,neighbor_text=None,status_file=TRAFFIC_SOURCE_STATUS,environ=None):
    text=isis_neighbor_text() if neighbor_text is None else neighbor_text
    neighbors=up_satellite_neighbors(text)
    if len(neighbors)==1:
        return 'SRC_'+neighbors[0]
    env=os.environ if environ is None else environ
    candidates=(traffic_status_node(status_file),env.get('TRAFFIC_NODE_NAME'),env.get('TE_NODE_NAME'),env.get('NODE_NAME'))
    for candidate in candidates:
        name=independent_endpoint(candidate)
        if name:return name
    return None


def resolve_endpoint_identity(explicit=None,*,identities=None,neighbor_text=None,status_file=TRAFFIC_SOURCE_STATUS,environ=None):
    if explicit:
        return endpoint_token(explicit)
    found=satellite_identities() if identities is None else set(identities)
    if len(found)==1:
        return found.pop()
    if len(found)>1:
        raise ValueError('Conflicting local satellite identities; use --node to select the intended endpoint')
    node=automatic_traffic_source_node(neighbor_text=neighbor_text,status_file=status_file,environ=environ)
    if node:
        return node
    raise ValueError('Cannot identify a non-satellite endpoint automatically; pass --node or establish a unique Up IS-IS satellite neighbor first')


def local_node(explicit=None):
    # Independent traffic sources do not have an Lxxxx loopback.  They can
    # explicitly declare a stable endpoint identity while satellites keep the
    # original loopback/cfg.sh derivation unchanged.
    override=explicit or os.getenv('TE_NODE_NAME') or os.getenv('TRAFFIC_NODE_NAME')
    if override:
        return endpoint_token(override)
    identities=satellite_identities()
    if len(identities)==1:
        return identities.pop()
    fallback=os.getenv('NODE_NAME')
    if not identities and fallback and fallback != 'unknown':
        return endpoint_token(fallback)
    raise ValueError('Cannot identify this node uniquely from actual loopback or cfg.sh; use --node or TE_NODE_NAME on independent endpoints')


def node_map(topology):
    result={}
    for node in topology.get('nodes',[]):
        try:
            address=str(ipaddress.IPv6Address(node['loopback']))
            identity=node_identity(address+'/128')
            if identity and identity[0]==node['id']:result[node['id']]=address
        except (ValueError,KeyError,TypeError):continue
    return result


def endpoint_ip(value, field):
    try:
        address=ipaddress.IPv6Address(str(value))
    except ValueError as exc:
        raise ValueError(f'invalid {field}') from exc
    if address.is_multicast or address.is_unspecified or address.is_loopback or address.is_link_local:
        raise ValueError(f'invalid {field}')
    return str(address)


def prepare_demands(requested, addresses, classes):
    if not isinstance(requested,list):raise ValueError('Business demand file must be a list')
    accepted=[];skipped=[];ids=set();pairs=set()
    for d in requested:
        try:
            flow,src,dst,kind=d['id'],d['src'],d['dst'],d['class']
            if not isinstance(flow,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',flow) or flow in ids or (src,dst) in pairs:
                raise ValueError('invalid or duplicate flow/pair')
            if src not in addresses or dst not in addresses or src==dst or kind not in classes:
                raise ValueError('unavailable endpoint or unknown traffic class')
            from integration.lyapunov_solver_integrate import number
            rate=number(d['demand'],1e-9)
            item=dict(id=flow,src=src,dst=dst,**{'class':kind},demand=rate)

            # Optional independent data-plane endpoints.  src/dst remain the
            # satellites used by the optimizer and policy installer; tx/rx
            # names may be non-Lxxxx standalone containers.
            tx_node=endpoint_token(d.get('tx_node') or src)
            rx_node=endpoint_token(d.get('rx_node') or dst)
            tx_ip=d.get('tx_ip')
            rx_ip=d.get('rx_ip')
            if tx_ip is not None:tx_ip=endpoint_ip(tx_ip,'tx_ip')
            if rx_ip is not None:rx_ip=endpoint_ip(rx_ip,'rx_ip')
            if tx_node!=src and tx_node not in addresses and not tx_ip:
                raise ValueError('independent tx_node requires tx_ip')
            if rx_node!=dst and rx_node not in addresses and not rx_ip:
                raise ValueError('independent rx_node requires rx_ip')
            if tx_node!=src or d.get('tx_node') is not None:item['tx_node']=tx_node
            if rx_node!=dst or d.get('rx_node') is not None:item['rx_node']=rx_node
            if tx_ip:item['tx_ip']=tx_ip
            if rx_ip:item['rx_ip']=rx_ip
            if d.get('port') is not None:
                port=int(d['port'])
                if not 1<=port<=65535:raise ValueError('invalid port')
                item['port']=port
            if d.get('source_port') is not None:
                source_port=int(d['source_port'])
                if not 1<=source_port<=65535:raise ValueError('invalid source_port')
                item['source_port']=source_port
            raw_proto=d.get('protocol') if d.get('protocol') is not None else d.get('transport')
            if raw_proto is not None:
                proto=str(raw_proto).strip().lower()
                if proto not in ('udp','tcp'):raise ValueError('invalid protocol')
                item['protocol']=proto
            for meta_key in ('scenario','business_type'):
                if isinstance(d.get(meta_key),str) and d[meta_key].strip():
                    item[meta_key]=d[meta_key].strip()
            policy_prefix=d.get('policy_prefix') or d.get('policy_dst_prefix')
            if policy_prefix is not None:
                try:
                    network=ipaddress.IPv6Network(str(policy_prefix),strict=False)
                except ValueError as exc:
                    raise ValueError('invalid policy_prefix') from exc
                if network.prefixlen<32:
                    raise ValueError('policy_prefix must be /32 or narrower')
                item['policy_prefix']=str(network)
            accepted.append(item)
            ids.add(flow);pairs.add((src,dst))
        except (KeyError,TypeError,ValueError) as exc:
            skipped.append({'id':d.get('id') if isinstance(d,dict) else None,'reason':str(exc)})
    if not accepted:raise ValueError('No usable business demands on the observed topology')
    return accepted,skipped


def wait_until(client,epoch):
    deadline=time.monotonic()+max(0,epoch-redis_now(client))+5
    while True:
        remaining=epoch-redis_now(client)
        if remaining<=0:return
        if time.monotonic()>=deadline:raise RuntimeError("Shared clock did not advance as expected")
        time.sleep(min(.5,remaining))


def ready_key(run_id,node):
    return f'leo:throughput:{run_id}:ready:{node}'


def wait_plan(client,key,timeout,node=None,run_id=None):
    """Register a fresh readiness heartbeat while waiting for the controller."""
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        try:
            active_key=os.getenv('TE_MANUAL_ACTIVE_KEY')
            if active_key and client.get(active_key)!=run_id:
                raise RuntimeError('Manual session superseded by a new experiment')
            if node and run_id:
                client.set(ready_key(run_id,node), 'ready', ex=15)
            raw=client.get(key)
            if raw:return json.loads(raw)
        except redis.RedisError:
            pass
        time.sleep(2)
    raise RuntimeError('Controller did not publish a benchmark plan within the preparation timeout')


def demand_data_endpoints(demand):
    return {str(demand.get('tx_node') or demand['src']),str(demand.get('rx_node') or demand['dst'])}


def wait_workers(client, run_id, addresses, demands, own_node, timeout):
    endpoints=set().union(*(demand_data_endpoints(d) for d in demands)) if demands else set()
    # All satellites are still expected to prepare, as before.  Independent
    # endpoints are added by endpoint name rather than being forced into the
    # Lxxxx satellite namespace.
    expected=(set(addresses)|endpoints)-{own_node,None}
    required=endpoints-{own_node,None}
    nodes=sorted(expected)
    deadline=time.monotonic()+timeout
    while True:
        values=client.mget([ready_key(run_id,n) for n in nodes]) if nodes else []
        ready={n for n,value in zip(nodes,values) if value=='ready'}
        if expected<=ready or time.monotonic()>=deadline:
            return {'ready_workers':sorted(ready),'missing_prepared_workers':sorted(expected-ready),
                    'missing_business_workers':sorted(required-ready)}
        time.sleep(.5)


def run_traffic(plan,node,root,env):
    write_json(root/'demands.json',plan['demands']);write_json(root/'nodes.json',plan['nodes'])
    flags=(['-native'] if plan['native'] else [])+(['-u'] if plan['transport']=='udp' else ['-t'] if plan['transport']=='tcp' else [])
    command=[sys.executable,str(BIN/'leo_throughput_agent.py'),'--node',node,'--demands',str(root/'demands.json'),
             '--node-map',str(root/'nodes.json'),'--run-id',plan['run_id'],'--shared-time','--family','ipv6',*flags]
    log=(root/'traffic.log').open('w')
    try:return subprocess.Popen(command,env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    finally:log.close()


def stop_traffic(process):
    if process and process.poll() is None:
        # The agent owns, and cleans up, its child traffic processes on SIGTERM.
        process.terminate()
        try:process.wait(timeout=10)
        except subprocess.TimeoutExpired:process.kill();process.wait()


def wait_evidence(client,plan,grace):
    expected={(d['id'],r) for d in plan['demands'] for r in ('tx','rx')}
    deadline=time.monotonic()+grace
    while True:
        available=set()
        for raw in client.lrange(f"leo:throughput:{plan['run_id']}:raw",0,-1):
            try:
                row=json.loads(raw)
                if row.get('run_id')==plan['run_id']:available.add((row.get('flow_id'),row.get('measurement_role')))
            except (ValueError,TypeError,AttributeError):pass
        if expected<=available or time.monotonic()>=deadline:return
        time.sleep(.5)


def finish_measurements(client,plan,root,env,report):
    collected=root/'collected'
    result=collect(client,plan['run_id'],collected)
    report['collected_evidence']=result['evidence_count']
    if result.get('te_window'):report['te_window']=result['te_window']
    for phase in ('baseline','te'):
        if phase=='te' and not result.get('te_window'):continue
        output=root/f'{phase}.json'
        command=[sys.executable,str(BIN/'throughput_summary.py'),'--demands',str(root/'demands.json'),
                 '--evidence-dir',str(collected/'evidence'),'--phase-plan',str(collected/'collect-manifest.json'),
                 '--phase',phase,'--output',str(output),'--run-id',plan['run_id']]
        completed=subprocess.run(command,env=env,timeout=60)
        if completed.returncode==0:
            summary=json.loads(output.read_text());report[phase]={'R_mbps':summary['R_mbps'],'receive_coverage':summary['receive_coverage']}
        else:report[phase+'_error']='Summary failed'
    if all(phase in report for phase in ('baseline','te')):
        output=root/'comparison.json'
        subprocess.run([sys.executable,str(BIN/'throughput_compare.py'),'--baseline',str(root/'baseline.json'),
                        '--te',str(root/'te.json'),'--output',str(output)],env=env,timeout=30)
        if output.is_file():
            result=json.loads(output.read_text());report['improvement_percent']=result['improvement_percent']
            report['comparison_valid']=result['valid'];report['status']='MEASUREMENT_COMPLETE'
            return
    report['status']='PARTIAL_MEASUREMENT'


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--controller',required=True);p.add_argument('--run-id',required=True)
    roles=p.add_mutually_exclusive_group()
    roles.add_argument('--controller-only',action='store_true',help='Start the experiment on the prepared control node')
    roles.add_argument('--worker-only',action='store_true',help=argparse.SUPPRESS)
    p.add_argument('--ready-timeout',type=float,default=60)
    mode=p.add_mutually_exclusive_group(required=True);mode.add_argument('--demands-file',type=Path);mode.add_argument('--smoke-test',action='store_true')
    p.add_argument('--total-duration',type=int,default=120);p.add_argument('--warmup',type=int,default=10)
    p.add_argument('--baseline-seconds',type=int,default=20);p.add_argument('--te-seconds',type=int,default=20)
    p.add_argument('--lead-seconds',type=float,default=30);p.add_argument('--settle-seconds',type=float,default=10)
    p.add_argument('--manual-te',action='store_true');p.add_argument('--wait-seconds',type=float,default=30)
    p.add_argument('--policy-transport',choices=('tcp','udp'),default='tcp')
    p.add_argument('--policy-owner',choices=('task1','task4'),default=DEFAULT_POLICY_OWNER)
    p.add_argument('--prepare-timeout',type=float,default=180);p.add_argument('--collect-grace',type=float,default=20)
    p.add_argument('--port',type=int,default=PORT);p.add_argument('--lsdb-file',type=Path)
    p.add_argument('--ground',action='store_true',help='Run the controller on a ground station')
    p.add_argument('--node',help='Explicit local endpoint name for independent traffic-source workers')
    add_feeder_arguments(p)
    p.add_argument('-native','--native',action='store_true');g=p.add_mutually_exclusive_group();g.add_argument('-u',dest='transport',action='store_const',const='udp');g.add_argument('-t',dest='transport',action='store_const',const='tcp');p.set_defaults(transport='mixed')
    a=p.parse_args();run_id=token(a.run_id)
    if not 0<=a.warmup<a.total_duration<=86400 or min(a.baseline_seconds,a.te_seconds)<1 or a.warmup+a.baseline_seconds+a.te_seconds>=a.total_duration:
        p.error('Total duration must include warmup, both phases and a transition budget')
    if not 1<=a.port<=65535 or not 0<=a.wait_seconds<=600 or not 1<=a.prepare_timeout<=86400 or not 0<=a.ready_timeout<=600 or not 0<=a.collect_grace<=120 or not 0<=a.settle_seconds<=600 or not 1<=a.lead_seconds<=3600:
        p.error('Invalid port or timing options')
    password=os.getenv('TE_QUEUE_DB_PASSWORD','')
    if password and not re.fullmatch(r'[A-Za-z0-9_-]{16,128}',password):p.error('If set, use the same TE_QUEUE_DB_PASSWORD on every node')
    try:
        address=controller_address(a.controller)
        feeder=feeder_config(a)
        ground=a.ground or bool(feeder)
        if ground:
            address=unicast_ipv6(address)
    except ValueError as exc:
        p.error(str(exc))
    is_controller=address in local_addresses()
    if ground and not is_controller:p.error('Ground and feeder arguments belong on the controller')
    if a.controller_only and not is_controller:p.error('Start this command only on the selected control node')
    if a.worker_only and is_controller:p.error('Control node does not need a background worker')
    RUNTIME.mkdir(parents=True,exist_ok=True)
    root=RUNTIME/'throughput'/run_id/'benchmark'
    report={'run_id':run_id,'status':'STARTING','controller':address,'policy_execution':'not_verified'}
    process=None;client=None
    with (RUNTIME/'workflow.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:p.error('A workflow already runs on this node')
        preparation=root.parent/'prepare'/'status.json'
        if a.controller_only and preparation.exists():
            try:
                prepared=json.loads(preparation.read_text())
                if prepared.get('policy_owner',DEFAULT_POLICY_OWNER)!=a.policy_owner:
                    p.error('Use the same --policy-owner in benchmark-prepare and benchmark')
                if prepared.get('ground',False)!=ground:
                    p.error('Use ground mode in both benchmark-prepare and benchmark')
            except (OSError,ValueError,AttributeError) as exc:
                p.error(f'Cannot read controller preparation: {exc}')
        try:
            root.mkdir(parents=True,exist_ok=False)
        except FileExistsError:p.error('This run ID already exists locally; choose a new run ID')
        try:
            node=None if ground else local_node(a.node)
            report.update(node=node,role='controller' if is_controller else 'worker',ground=ground)
            url=make_url(address,a.port,password)
            if is_controller:url=start(STATE_DIR,address,a.port,password)['local_url']
            env=dict(os.environ,TE_QUEUE_REDIS_URL=url,TE_THROUGHPUT_REDIS_URL=url)
            endpoint_worker=node is not None and not satellite_node(node)
            if not ground and not endpoint_worker:
                try:
                    report['queue_config_exit']=run_module('queue_agent_integrate',['configure','--output',root/'queue-config.json'],env,timeout=90)
                    report['queue_ready']=json.loads((root/'queue-config.json').read_text())['ready']
                except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:report['queue_config_error']=type(exc).__name__
                report['policy_preparation']=prepare_local(node,a.policy_owner)
                report['monitor_pid']=launch_monitor(RUNTIME,url,env)
            elif endpoint_worker:
                report['endpoint_worker']=True
            client=redis_client(url,decode_responses=True,socket_timeout=3,socket_connect_timeout=2)
            key=f'leo:throughput:{run_id}:benchmark-plan'
            if is_controller:
                if client.get(key):raise ValueError('Run ID already used; choose a new run ID')
                cfg=yaml.safe_load((ROOT/'config/controller_integrate.yaml').read_text())
                report.update(wait_for_reports(url,cfg,a.lsdb_file,a.wait_seconds,
                                               ground_address=address if ground else None,feeder=feeder))
                if not(env.get('TE_METRICS_REDIS_URL') or env.get('TE_METRICS_REDIS_URLS') or cfg['telemetry'].get('redis_url') or cfg['telemetry'].get('redis_urls')):env['TE_METRICS_REDIS_URL']='redis://127.0.0.1:6379/0'
                empty=root/'empty.json';write_json(empty,[]);initial=root/'topology-plan.json'
                solver_args=solver_arguments(a.lsdb_file,address,feeder)
                if run_module('lyapunov_solver_integrate',[*solver_args,'--demands-file',empty,'--output',initial],env):raise RuntimeError('Topology collection failed')
                snapshot=json.loads(initial.read_text());addresses=node_map(snapshot['topology'])
                requested=smoke_demands(snapshot) if a.smoke_test else json.loads(a.demands_file.read_text())
                classes=yaml.safe_load((ROOT/'config/controller.yaml').read_text())['lyapunov_engine']['traffic_classes']
                demands,report['skipped_demands']=prepare_demands(requested,addresses,classes)
                if a.controller_only:
                    report.update(wait_workers(client,run_id,addresses,demands,node,a.ready_timeout))
                schedule=sync_run(client,run_id,a.total_duration-a.warmup,a.warmup,a.lead_seconds,a.baseline_seconds,a.te_seconds)
                plan=dict(run_id=run_id,demands=demands,nodes=addresses,native=a.native,transport=a.transport,clock=schedule,controller_node=node,policy_owner=a.policy_owner)
                if ground:
                    plan['controller_address']=address
                    write_json(root/'demands.json',demands)
                    write_json(root/'nodes.json',addresses)
                if not client.set(key,json.dumps(plan),nx=True):raise ValueError('Benchmark plan already exists')
            else:
                # Start waiting before Redis or the controller experiment exists.
                report['status']='WAITING_FOR_PLAN';write_json(root/'workflow.json',report)
                plan=wait_plan(client,key,a.prepare_timeout,node,run_id)
            if plan.get('run_id')!=run_id:raise ValueError('Shared benchmark plan run ID mismatch')
            if plan.get('policy_owner',DEFAULT_POLICY_OWNER)!=a.policy_owner:raise ValueError('Shared benchmark policy owner mismatch')
            report['clock']=plan['clock']
            if not ground:
                process=run_traffic(plan,node,root,env)
            if is_controller:
                clock=plan['clock'];report['status']='BASELINE_RUNNING';write_json(root/'workflow.json',report)
                wait_until(client,clock['phases']['baseline_end_at'])
                # The live queue snapshots are read while traffic remains active.
                budget=clock['end_at']-redis_now(client)-a.te_seconds-a.settle_seconds-1
                if budget>0:
                    try:
                        if run_module('lyapunov_solver_integrate',[*solver_args,'--demands-file',root/'demands.json','--output',root/'plan.json'],env,timeout=min(300,budget))==0:
                            report['solver_status']=json.loads((root/'plan.json').read_text())['status']
                            if run_module('sr_policy_sender_integrate',['--plan',root/'plan.json','--report',root/'policy-export.json'],env,timeout=min(30,max(.1,clock['end_at']-redis_now(client)-a.te_seconds-a.settle_seconds-1)))==0:
                                export=json.loads((root/'policy-export.json').read_text())
                                report['policy_count']=export['count'];report['policy_status']=export['status']
                                report['status']='POLICIES_EXPORTED'
                                calculation=json.loads((root/'plan.json').read_text())
                                remaining=clock['end_at']-redis_now(client)-a.te_seconds-a.settle_seconds-1
                                result=dispatch(node,plan,calculation,export,root/'policy-install.json',
                                                redis_now(client),a.policy_transport,timeout=max(0,min(15,remaining)))
                                report['policy_install']=result
                                report['policy_execution']=result['execution_status']
                        else:report['solver_error']='Solver process failed; no stale plan published'
                    except (OSError,ValueError,subprocess.SubprocessError) as exc:report['solver_error']=type(exc).__name__
                else:report['solver_error']='Insufficient transition time'
                write_json(root/'workflow.json',report)
                if a.manual_te:
                    mark_deadline=time.monotonic()+max(0,clock['end_at']-a.te_seconds-redis_now(client))+5
                    while time.monotonic()<mark_deadline and redis_now(client)<clock['end_at']-a.te_seconds:
                        if client.get(f'leo:throughput:{run_id}:te-window'):break
                        time.sleep(.5)
                else:
                    try:report['te_window']=mark_te(client,run_id,a.settle_seconds)
                    except ValueError as exc:report['te_error']=str(exc)
                wait_until(client,clock['end_at']);wait_evidence(client,plan,a.collect_grace)
                finish_measurements(client,plan,root,env,report)
            else:report['status']='TRAFFIC_FINISHED' if wait_worker(node,plan,process,redis_now(client),address)==0 else 'TRAFFIC_PARTIAL'
        except (OSError,ValueError,KeyError,TypeError,RuntimeError,redis.RedisError,subprocess.SubprocessError) as exc:
            report.update(status='BENCHMARK_ERROR',error=type(exc).__name__+': '+str(exc))
        finally:
            stop_traffic(process)
            if client:client.close()
        write_json(root/'workflow.json',report);print(json.dumps(report,ensure_ascii=False,indent=2))
    if report['status']=='BENCHMARK_ERROR':raise SystemExit(1)


def handle_termination(signum, frame):
    raise InterruptedError('Benchmark stopped')


if __name__=='__main__':
    signal.signal(signal.SIGTERM,handle_termination)
    main()
