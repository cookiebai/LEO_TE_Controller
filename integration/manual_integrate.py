"""Individual field-test stages with one automatically managed current result."""

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import redis
import yaml
import re

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from integration.benchmark_prepare_integrate import prepare, owned_worker
from integration.benchmark_workflow_integrate import (
    local_node, node_map, prepare_demands, redis_now, resolve_endpoint_identity,
    wait_workers, wait_until, run_traffic, wait_evidence, finish_measurements,
)
from integration.queue_db_integrate import redis_client, automatic_bind, start, local_queue_url, make_url, STATE_DIR, PORT
from integration.workflow_integrate import controller_address, local_addresses, run_module, smoke_demands
from integration.throughput_store_integrate import sync_run, mark_te
from integration.policy_apply_integrate import DEFAULT_POLICY_OWNER, dispatch
from integration.lsdb_integrate import write_json
from integration.feeder_lsdb_integrate import add_feeder_arguments, feeder_config, solver_arguments, unicast_ipv6

RUNTIME = Path('/run/leo-te')
RESULT = RUNTIME/'result'
SESSION = RESULT/'session.json'
ACTIVE = 'leo:throughput:manual:active'
FILES = ('session.json', 'empty.json', 'topology.json', 'nodes.json', 'demands.json',
         'clock.json', 'plan.json', 'policy-export.json', 'policy-install.json', 'te-window.json',
         'baseline.json', 'te.json', 'comparison.json', 'workflow.json', 'traffic.log')


def read_json(path):
    return json.loads(Path(path).read_text())


def connection(url):
    return redis_client(url, decode_responses=True, socket_timeout=3, socket_connect_timeout=2)


def clear_measurements():
    # Only the generated current-result files are replaced, never project data.
    for name in ('baseline.json', 'te.json', 'comparison.json', 'workflow.json'):
        (RESULT/name).unlink(missing_ok=True)
    collected = RESULT/'collected'
    if collected.is_dir() and not collected.is_symlink():
        shutil.rmtree(collected)


def ground_sender_name():
    value = os.getenv('GROUND_SENDER_NAME', 'GROUND_CTRL').strip()
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,96}', value) or re.fullmatch(r'L\d{4}', value):
        raise ValueError('Invalid GROUND_SENDER_NAME')
    return value


def initialize(address, policy_owner=DEFAULT_POLICY_OWNER, *, ground=False, feeder=None):
    if address not in local_addresses():
        raise ValueError('Run init on the selected controller')
    node = None if ground else local_node()
    if ground:
        address = unicast_ipv6(address)
    state = start(STATE_DIR, address, PORT, os.getenv('TE_QUEUE_DB_PASSWORD', ''))
    with connection(state['local_url']) as client:
        old = client.get(ACTIVE)
        if old:
            raw = client.get(f'leo:throughput:{old}:clock')
            if raw:
                now=redis_now(client);end=json.loads(raw)['end_at']
                reported=RESULT/'workflow.json'
                complete=reported.is_file() and read_json(reported).get('run_id')==old
                if now<end or (now<end+20 and not complete):
                    raise ValueError('Previous traffic has not finished; wait before starting a new experiment')
        run_id = 'manual-' + uuid.uuid4().hex
        RESULT.mkdir(parents=True, exist_ok=True)
        clear_measurements()
        for name in FILES:
            (RESULT/name).unlink(missing_ok=True)
        session = {'run_id':run_id, 'controller':address, 'node':node,
                   'ground':ground, 'feeder':feeder, 'policy_owner':policy_owner}
        if ground:
            session['controller_sender'] = ground_sender_name()
        write_json(SESSION, session)
        client.set(f'leo:throughput:{run_id}:policy-owner', policy_owner)
        client.set(ACTIVE, run_id)
    report = {'status':'INITIALIZED','controller':address,'ground':ground,'policy_owner':policy_owner,'result':str(RESULT)}
    if ground:
        report['controller_sender'] = ground_sender_name()
    return report


def prepare_node(address, timeout, node_override=None):
    password = os.getenv('TE_QUEUE_DB_PASSWORD','')
    url = make_url(address,PORT,password)
    with connection(url) as client:
        run_id=client.get(ACTIVE)
        if not run_id:
            raise ValueError('Run manual init on the controller first')
        policy_owner=client.get(f'leo:throughput:{run_id}:policy-owner') or DEFAULT_POLICY_OWNER
        if client.get(f'leo:throughput:{run_id}:clock'):
            raise ValueError('Current traffic has already been scheduled')
    if address in local_addresses() and SESSION.is_file():
        session = read_json(SESSION)
        if session['run_id'] == run_id and session.get('ground'):
            return {'status':'CONTROLLER_PREPARED', 'controller':address, 'ground':True,
                    'policy_owner':policy_owner, 'run_id':run_id}
    # Reuse the existing serial preparation and readiness mechanism. An old
    # manual waiter exits when a new generation is published.
    pointer=RUNTIME/'manual-prepared.json'
    if pointer.exists():
        previous=read_json(pointer)
        if previous.get('run_id') != run_id:
            deadline=time.monotonic()+10
            while owned_worker(previous.get('pid',0),previous['run_id']):
                if time.monotonic()>=deadline:
                    raise ValueError('Previous node preparation is still exiting; retry preparation')
                time.sleep(.25)
    os.environ['TE_MANUAL_ACTIVE_KEY']=ACTIVE
    node=resolve_endpoint_identity(node_override)
    report=prepare(address,run_id,PORT,timeout,password,policy_owner,node_override=node)
    write_json(pointer,report)
    return report


def command(a, client, session, env):
    run_id=session['run_id']
    prefix=f'leo:throughput:{run_id}:'
    if client.get(ACTIVE)!=run_id:
        raise ValueError('Current session changed; run init and prepare before starting a new experiment')
    if a.action=='topology':
        if client.get(prefix+'clock'):
            raise ValueError('Traffic already scheduled; do not change business inputs')
        if a.metrics_url:
            session['metrics_url']=a.metrics_url
            write_json(SESSION,session)
            env['TE_METRICS_REDIS_URL']=a.metrics_url
        (RESULT/'demands.json').unlink(missing_ok=True)
        (RESULT/'nodes.json').unlink(missing_ok=True)
        write_json(RESULT/'empty.json',[])
        args=['--demands-file',RESULT/'empty.json','--output',RESULT/'topology.json']
        args += solver_arguments(a.lsdb_file, session['controller'], session.get('feeder'))
        if run_module('lyapunov_solver_integrate',args,env):
            raise RuntimeError('Topology collection failed')
        snapshot=read_json(RESULT/'topology.json')
        addresses=node_map(snapshot['topology'])
        requested=read_json(a.demands_file) if a.demands_file else smoke_demands(snapshot)
        classes=yaml.safe_load((ROOT/'config/controller.yaml').read_text())['lyapunov_engine']['traffic_classes']
        demands,skipped=prepare_demands(requested,addresses,classes)
        write_json(RESULT/'nodes.json',addresses);write_json(RESULT/'demands.json',demands)
        topology_snapshot = snapshot['topology']
        return {'nodes':len(addresses),'links':len(topology_snapshot['links']),
                'node_count':topology_snapshot.get('node_count',len(addresses)),
                'directed_link_count':topology_snapshot.get('directed_link_count',len(topology_snapshot['links'])),
                'ignored_leaf_count':topology_snapshot.get('ignored_leaf_count',0),
                'demands':demands,'skipped':skipped}
    if a.action=='traffic':
        if not 0<=a.warmup<a.total_duration<=86400 or not 0<=a.ready_timeout<=600:
            raise ValueError('Invalid traffic duration or readiness timeout')
        if client.get(prefix+'clock'):
            raise ValueError('This run already has a traffic schedule')
        addresses=read_json(RESULT/'nodes.json');demands=read_json(RESULT/'demands.json')
        report=wait_workers(client,run_id,addresses,demands,session['node'],a.ready_timeout)
        schedule=sync_run(client,run_id,a.total_duration-a.warmup,a.warmup,a.lead_seconds,
                          a.baseline_seconds,a.te_seconds)
        plan=dict(run_id=run_id,demands=demands,nodes=addresses,native=a.native,
                  transport=a.transport,clock=schedule,controller_node=session['node'],
                  policy_owner=session.get('policy_owner',DEFAULT_POLICY_OWNER))
        if session.get('ground'):
            plan['controller_address'] = session['controller']
            plan['controller_sender'] = session.get('controller_sender') or ground_sender_name()
        else:
            run_traffic(plan,session['node'],RESULT,env)
        if not client.set(prefix+'benchmark-plan',json.dumps(plan),nx=True):
            raise RuntimeError('Plan already published')
        write_json(RESULT/'clock.json',schedule)
        return dict(report,status='TRAFFIC_SCHEDULED',clock=schedule)
    if a.action=='publish':
        if not (RESULT/'plan.json').exists():
            raise ValueError('Run manual solve first')
        code=run_module('sr_policy_sender_integrate',['--plan',RESULT/'plan.json',
                        '--report',RESULT/'policy-export.json'],env,timeout=60)
        if code:raise RuntimeError('Policy export failed')
        export=read_json(RESULT/'policy-export.json')
        raw=client.get(prefix+'benchmark-plan')
        if not raw:raise ValueError('Run manual traffic first')
        traffic_plan=json.loads(raw)
        install=dispatch(session['node'],traffic_plan,read_json(RESULT/'plan.json'),
                         export,RESULT/'policy-install.json',redis_now(client),a.policy_transport,
                         post_exit=a.post_exit)
        return {'export_status':export['status'],'files_exported':export['count'],**install}
    raw=client.get(prefix+'clock')
    if not raw:
        if a.action=='status':return {'status':'PREPARING','run_id':run_id,'controller':session['controller']}
        raise ValueError('Run manual traffic first')
    clock=json.loads(raw)
    if a.action=='solve':
        wait_until(client,clock['phases']['baseline_end_at'])
        args=['--demands-file',RESULT/'demands.json','--output',RESULT/'plan.json']
        args += solver_arguments(a.lsdb_file, session['controller'], session.get('feeder'))
        if a.queues_file:
            args += ['--queues-file',str(a.queues_file)]
        if a.as_of is not None:
            args += ['--as-of',str(a.as_of)]
        now=redis_now(client)
        remaining=clock['end_at']-now-clock['phases']['te_seconds']
        if a.post_exit:
            if now<clock['end_at']:
                raise ValueError('Post-exit solve requested before the traffic end time')
            if not a.queues_file or a.as_of is None:
                raise ValueError('Post-exit solve requires --queues-file and --as-of captured during the baseline measurement window')
            timeout=300
        else:
            if remaining<=0:raise ValueError('Insufficient time for the TE window')
            timeout=min(300,remaining)
        (RESULT/'plan.json').unlink(missing_ok=True)
        if run_module('lyapunov_solver_integrate',args,env,timeout=timeout):
            raise RuntimeError('Solver failed; previous policies left intact')
        plan=read_json(RESULT/'plan.json')
        return {'status':plan['status'],'routes':len(plan.get('routes',{})),
                'post_exit':bool(a.post_exit),'solver_input_as_of':plan.get('solver_input_as_of'),
                'queues_file':str(a.queues_file) if a.queues_file else None}
    if a.action=='te':
        window=mark_te(client,run_id,a.settle_seconds)
        write_json(RESULT/'te-window.json',window)
        return window
    if a.action=='measure':
        wait_until(client,clock['end_at'])
        plan=json.loads(client.get(prefix+'benchmark-plan'))
        wait_evidence(client,plan,20)
        clear_measurements()
        report={'run_id':run_id,'policy_execution':'not_verified'}
        if (RESULT/'policy-install.json').exists():
            install=read_json(RESULT/'policy-install.json')
            report['policy_install']=install
            report['policy_execution']=install['execution_status']
        finish_measurements(client,plan,RESULT,env,report)
        write_json(RESULT/'workflow.json',report)
        return report
    return {'run_id':run_id,'traffic_remaining_seconds':max(0,clock['end_at']-redis_now(client)),
            'baseline_remaining_seconds':max(0,clock['phases']['baseline_end_at']-redis_now(client))}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='action',required=True)
    init=sub.add_parser('init');init.add_argument('--controller')
    init.add_argument('--policy-owner',choices=('task1','task4'),default=DEFAULT_POLICY_OWNER)
    init.add_argument('--ground', action='store_true', help='Run on a ground station without a satellite identity')
    add_feeder_arguments(init)
    prep=sub.add_parser('prepare');prep.add_argument('--controller',required=True)
    prep.add_argument('--prepare-timeout',type=int,default=7200)
    prep.add_argument('--node',help='Explicit endpoint identity; overrides satellite detection and automatic SRC_Lxxxx inference')
    topo=sub.add_parser('topology');topo.add_argument('--demands-file',type=Path)
    topo.add_argument('--metrics-url');topo.add_argument('--lsdb-file',type=Path,help=argparse.SUPPRESS)
    traffic=sub.add_parser('traffic')
    traffic.add_argument('--total-duration',type=int,default=180)
    traffic.add_argument('--warmup',type=int,default=10)
    traffic.add_argument('--baseline-seconds',type=int,default=20)
    traffic.add_argument('--te-seconds',type=int,default=20)
    traffic.add_argument('--lead-seconds',type=float,default=30)
    traffic.add_argument('--ready-timeout',type=float,default=60)
    traffic.add_argument('-native','--native',action='store_true')
    g=traffic.add_mutually_exclusive_group()
    g.add_argument('-u',dest='transport',action='store_const',const='udp')
    g.add_argument('-t',dest='transport',action='store_const',const='tcp')
    traffic.set_defaults(transport='mixed')
    solve=sub.add_parser('solve');solve.add_argument('--lsdb-file',type=Path,help=argparse.SUPPRESS)
    solve.add_argument('--queues-file',type=Path,help='Captured queue snapshots keyed by node for post-run replay')
    solve.add_argument('--as-of',type=float,help='Epoch capture time used for queue/telemetry freshness validation')
    solve.add_argument('--post-exit',action='store_true',help='Allow solving after the complete traffic run using captured baseline evidence')
    publish=sub.add_parser('publish')
    publish.add_argument('--policy-transport',choices=('tcp','udp'),default='tcp')
    publish.add_argument('--post-exit',action='store_true',help='Allow policy publication after the traffic clock end for split independent-run experiments')
    te=sub.add_parser('te');te.add_argument('--settle-seconds',type=float,default=3)
    sub.add_parser('measure');sub.add_parser('status')
    a=p.parse_args()
    try:
        RUNTIME.mkdir(parents=True,exist_ok=True)
        # Serialize manual commands on each node; detached traffic runs independently.
        with (RUNTIME/'manual.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if a.action=='init':
                feeder = feeder_config(a)
                ground = a.ground or bool(feeder)
                if ground and not a.controller:
                    raise ValueError('Ground mode requires --controller <local IPv6>')
                report=initialize(controller_address(a.controller) if a.controller else automatic_bind(),
                                  a.policy_owner, ground=ground, feeder=feeder)
            elif a.action=='prepare':
                if not 1<=a.prepare_timeout<=86400:raise ValueError('Invalid prepare timeout')
                report=prepare_node(controller_address(a.controller),a.prepare_timeout,a.node)
            else:
                session=read_json(SESSION)
                if session['controller'] not in local_addresses():
                    raise ValueError('Run this step on the controller')
                url=local_queue_url()
                if not url:raise ValueError('Run manual init first')
                env=dict(os.environ,TE_QUEUE_REDIS_URL=url,TE_THROUGHPUT_REDIS_URL=url,
                         TE_METRICS_REDIS_URL=session.get('metrics_url','redis://127.0.0.1:6379/0'))
                with connection(url) as client:
                    report=command(a,client,session,env)
        print(json.dumps(report,ensure_ascii=False,indent=2))
    except (OSError,ValueError,KeyError,TypeError,RuntimeError,redis.RedisError,subprocess.SubprocessError) as exc:
        p.exit(1,f'Manual step failed: {exc}\n')


if __name__=='__main__':
    main()
