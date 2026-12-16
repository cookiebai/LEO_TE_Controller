"""Run the completed task-4 stages using one platform-wide batch command."""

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

import yaml

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from integration.lsdb_integrate import parse_lsdb, read_lsdb, write_json
from integration.feeder_lsdb_integrate import (
    add_feeder_arguments, feeder_config, read_feeder_topology, solver_arguments, unicast_ipv6,
)
from integration.queue_db_integrate import start, make_url, STATE_DIR, PORT

RUNTIME = Path('/run/leo-te')


def controller_address(value):
    match = re.fullmatch(r'[Ll](\d{2})(\d{2})', value)
    if match:
        ring, node = map(int, match.groups())
        if not ring or not node:
            raise ValueError('Invalid controller node ID')
        return f'fc00:{ring:x}:{node:x}::1'
    address = ipaddress.ip_address(value)
    if address.is_unspecified or address.is_loopback or address.is_multicast or address.is_link_local:
        raise ValueError('Give a reachable controller address, not a loopback/wildcard')
    return str(address)


def local_addresses():
    reply = subprocess.run(['ip','-j','addr','show'], capture_output=True, text=True, check=True, timeout=5)
    return {str(ipaddress.ip_address(addr['local'])) for row in json.loads(reply.stdout)
            for addr in row.get('addr_info', []) if 'local' in addr and addr.get('family') in ('inet','inet6')}


def run_module(name, arguments, env, timeout=180):
    return subprocess.run([sys.executable,str(ROOT/'integration'/f'{name}.py'),*map(str,arguments)],env=env,timeout=timeout).returncode


def monitor_command(pid):
    try:
        raw=Path(f'/proc/{pid}/cmdline').read_bytes()
        return raw.decode().split('\0') if raw else []
    except (OSError, UnicodeError):
        return []


def launch_monitor(runtime, url, env):
    pidfile = runtime/'queue-monitor.pid'
    target = str(ROOT/'integration/queue_agent_integrate.py')
    try:
        pid = int(pidfile.read_text())
    except (ValueError,OSError):
        pid = 0
    args = monitor_command(pid) if pid > 1 else []
    if target in args and 'monitor' in args:
        # Reuse the existing collector only if it targets the same database.
        try:
            previous_env = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
        except OSError:
            previous_env = []
        if ('TE_QUEUE_REDIS_URL='+url).encode() in previous_env or url in args:
            return pid
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not monitor_command(pid):
                break
            time.sleep(.1)
        else:
            raise RuntimeError('Previous owned queue monitor did not exit')
    env=dict(env,TE_QUEUE_REDIS_URL=url)
    with (runtime/'queue-monitor.log').open('a') as log:
        process=subprocess.Popen([sys.executable,target,'monitor'],env=env,stdin=subprocess.DEVNULL,
                                 stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    pidfile.write_text(str(process.pid)+'\n')
    return process.pid


def wait_for_reports(url, cfg, lsdb_file, timeout, *, ground_address=None, feeder=None):
    # Import the numerical solver dependencies only in the controller process.
    from integration.lyapunov_solver_integrate import get_queues, fresh
    deadline=time.monotonic()+timeout
    primary={'nodes':[], 'links':[]}
    try:
        if ground_address and feeder and not lsdb_file:
            primary = read_feeder_topology(ground_address, feeder, cfg['topology'], {})
        elif lsdb_file or not ground_address:
            raw=json.loads(Path(lsdb_file).read_text()) if lsdb_file else read_lsdb()
            primary=parse_lsdb(raw,**cfg['topology'])
    except (OSError,ValueError,TypeError,KeyError,AttributeError,subprocess.SubprocessError):
        pass
    expected={node['id'] for node in primary['nodes']}
    current=set()
    while True:
        queues,_=get_queues(primary,cfg['queue'],url,all_nodes=True)
        now=time.time()
        current={node for node,row in queues.items() if fresh(row.get('timestamp'),now,cfg['queue']['max_age_seconds'])}
        if expected and primary['links'] and expected <= current:
            break
        if time.monotonic()>=deadline:
            break
        time.sleep(min(1,max(0,deadline-time.monotonic())))
    return {'reported_nodes':len(current),'expected_from_lsdb':len(expected),
            'missing_nodes':sorted(expected-current)}


def smoke_demands(plan):
    links=plan.get('topology',{}).get('links',[])
    edge=next((e for e in links if e.get('src') and e.get('dst') and e['src']!=e['dst']),None)
    if not edge:
        return []
    return [{'id':'workflow_test001','src':edge['src'],'dst':edge['dst'],
             'class':'class_2_embb','demand':4000}]


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--controller',required=True,help='Controller satellite ID (L0305) or its reachable IP')
    p.add_argument('--port',type=int,default=PORT)
    p.add_argument('--wait-seconds',type=float,default=45)
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--smoke-test',action='store_true',help='Use one test demand from the observed topology')
    mode.add_argument('--demands-file',type=Path,help='Real business demand file on the controller')
    p.add_argument('--lsdb-file',type=Path,help='Explicit LSDB snapshot for offline tests')
    p.add_argument('--ground',action='store_true',help='Run the controller on a ground station')
    add_feeder_arguments(p)
    a=p.parse_args()
    if not 1<=a.port<=65535 or not 0<=a.wait_seconds<=600:
        p.error('Invalid port or wait duration')
    password=os.getenv('TE_QUEUE_DB_PASSWORD','')
    if password and not re.fullmatch(r'[A-Za-z0-9_-]{16,128}',password):
        p.error('If set, use the same TE_QUEUE_DB_PASSWORD (16–128 URL-safe characters) on every node')
    address=controller_address(a.controller)
    try:
        feeder = feeder_config(a)
        ground = a.ground or bool(feeder)
        if ground:
            address = unicast_ipv6(address)
    except ValueError as exc:
        p.error(str(exc))
    RUNTIME.mkdir(parents=True,exist_ok=True)
    report={'status':'STARTING','controller':address,'started_at':time.time()}
    with (RUNTIME/'workflow.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            p.error('A workflow is already running on this node')
        try:
            is_controller=address in local_addresses()
            if ground and not is_controller:
                raise ValueError('Ground and feeder arguments belong on the controller')
            report['role']='controller' if is_controller else 'queue-worker'
            env=os.environ.copy()
            url=make_url(address,a.port,password)
            if is_controller:
                state=start(STATE_DIR,address,a.port,password)
                url=state['local_url']
            # Configuration failures are reported, not allowed to block other nodes.
            if not ground:
                try:
                    report['queue_config_exit']=run_module('queue_agent_integrate',['configure'],env,timeout=90)
                except subprocess.SubprocessError as exc:
                    report['queue_config_error']=type(exc).__name__
                report['monitor_pid']=launch_monitor(RUNTIME,url,env)
            report['status']='WORKER_STARTED'
            if is_controller:
                cfg=yaml.safe_load((ROOT/'config/controller_integrate.yaml').read_text())
                report.update(wait_for_reports(url,cfg,a.lsdb_file,a.wait_seconds,
                                               ground_address=address if ground else None,feeder=feeder))
                env['TE_QUEUE_REDIS_URL']=url
                if not (env.get('TE_METRICS_REDIS_URL') or env.get('TE_METRICS_REDIS_URLS') or
                        cfg['telemetry'].get('redis_url') or cfg['telemetry'].get('redis_urls')):
                    env['TE_METRICS_REDIS_URL']='redis://127.0.0.1:6379/0'
                solver_args=solver_arguments(a.lsdb_file,address,feeder)
                if a.smoke_test:
                    initial=RUNTIME/'workflow-input.json'
                    empty=RUNTIME/'workflow-empty-demands.json';write_json(empty,[])
                    if run_module('lyapunov_solver_integrate',[*solver_args,'--demands-file',empty,'--output',initial],env):
                        raise RuntimeError('Initial topology collection failed')
                    demands=smoke_demands(json.loads(initial.read_text()))
                    demand_path=RUNTIME/'workflow-smoke-demands.json';write_json(demand_path,demands)
                else:
                    demand_path=a.demands_file.resolve()
                    if not demand_path.is_file():
                        raise ValueError('Business demand file is missing on the controller')
                # Do not publish a stale plan if the solver process itself failed.
                if run_module('lyapunov_solver_integrate',[*solver_args,'--demands-file',demand_path],env,timeout=300):
                    raise RuntimeError('Solver process failed; previous policy files left intact')
                plan=json.loads((RUNTIME/'plan.json').read_text())
                report['plan_status']=plan['status']
                if run_module('sr_policy_sender_integrate',[],env):
                    raise RuntimeError('Policy export process failed')
                exported=json.loads((RUNTIME/'policy-export.json').read_text())
                report.update(status=exported['status'],policy_count=exported['count'],execution_status='not_verified')
        except (OSError,ValueError,RuntimeError,KeyError,TypeError,subprocess.SubprocessError) as exc:
            report.update(status='WORKFLOW_ERROR',error=str(exc))
        report['finished_at']=time.time()
        write_json(RUNTIME/'workflow.json',report)
        print(json.dumps(report,ensure_ascii=False,indent=2))
    if report['status']=='WORKFLOW_ERROR':
        raise SystemExit(1)


if __name__=='__main__':
    main()
