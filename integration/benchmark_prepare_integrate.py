"""Prepare each satellite for a later controller-only benchmark start."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from integration.benchmark_workflow_integrate import local_node
from integration.queue_db_integrate import make_url, start, STATE_DIR, PORT
from integration.workflow_integrate import (
    controller_address, local_addresses, launch_monitor, monitor_command, run_module,
)
from integration.lsdb_integrate import write_json
from integration.throughput_store_integrate import token
from integration.policy_apply_integrate import DEFAULT_POLICY_OWNER, prepare_local
from integration.feeder_lsdb_integrate import unicast_ipv6

RUNTIME = Path('/run/leo-te')
WORKER_SCRIPT = ROOT/'integration/benchmark_workflow_integrate.py'


def owned_worker(pid, run_id):
    args = monitor_command(pid) if pid > 1 else []
    return str(WORKER_SCRIPT) in args and '--worker-only' in args and (
        '--run-id' in args and args.index('--run-id')+1 < len(args) and args[args.index('--run-id')+1] == run_id
    )


def prepare(address, run_id, port, wait_seconds, password, policy_owner=DEFAULT_POLICY_OWNER, *, ground=False, node_override=None):
    if policy_owner not in ('task1', 'task4'):
        raise ValueError('Invalid policy owner')
    is_controller = address in local_addresses()
    if ground:
        if not is_controller:
            raise ValueError('--ground belongs on the controller')
        address = unicast_ipv6(address)
    node = None if ground else local_node(node_override)
    run_root = RUNTIME/'throughput'/run_id
    directory = run_root/'prepare'
    directory.mkdir(parents=True, exist_ok=True)
    record = directory/'status.json'
    with (directory/'launch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not is_controller and record.exists():
            previous = json.loads(record.read_text())
            if owned_worker(previous.get('pid', 0), run_id):
                if previous.get('controller') != address or previous.get('port') != port:
                    raise ValueError('A worker for this run ID is already waiting for another controller')
                if previous.get('policy_owner', DEFAULT_POLICY_OWNER) != policy_owner:
                    raise ValueError('A worker for this run ID already uses another policy owner')
                return previous
        if (run_root/'benchmark').exists():
            raise ValueError('This run ID has already started; choose a new run ID')
        report = dict(run_id=run_id, node=node, controller=address, port=port,
                      role='controller' if is_controller else 'worker', policy_owner=policy_owner, ground=ground)
        if is_controller:
            # Prepare Redis before returning; no traffic or solver runs in this stage.
            with (RUNTIME/'workflow.lock').open('a') as workflow_lock:
                fcntl.flock(workflow_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                state = start(STATE_DIR, address, port, password)
                if ground:
                    report['status'] = 'CONTROLLER_PREPARED'
                    write_json(record, report)
                    return report
                url = state['local_url']
                env = dict(os.environ, TE_QUEUE_REDIS_URL=url, TE_THROUGHPUT_REDIS_URL=url)
                try:
                    report['queue_config_exit'] = run_module('queue_agent_integrate',
                        ['configure', '--output', directory/'queue-config.json'], env, timeout=90)
                    report['queue_ready'] = json.loads((directory/'queue-config.json').read_text())['ready']
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                    report['queue_config_error'] = type(exc).__name__
                report['policy_preparation'] = prepare_local(node, policy_owner)
                report['monitor_pid'] = launch_monitor(RUNTIME, url, env)
                report['status'] = 'CONTROLLER_PREPARED'
        else:
            env = dict(os.environ)
            # A detached, run-specific waiter survives serial platform command dispatch.
            command = [sys.executable, str(WORKER_SCRIPT), '--controller', address,
                       '--run-id', run_id, '--port', str(port), '--worker-only', '--smoke-test',
                       '--prepare-timeout', str(wait_seconds), '--policy-owner', policy_owner]
            if node:
                command += ['--node', node]
            with (directory/'worker.log').open('a') as log:
                process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=subprocess.STDOUT,
                                           start_new_session=True, close_fds=True)
            report.update(status='WORKER_LAUNCHED', pid=process.pid, wait_seconds=wait_seconds)
        write_json(record, report)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--controller', required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--policy-owner', choices=('task1','task4'), default=DEFAULT_POLICY_OWNER)
    parser.add_argument('--ground', action='store_true', help='Prepare a ground controller')
    parser.add_argument('--node', help='Explicit endpoint identity for an independent traffic source')
    parser.add_argument('--prepare-timeout', type=int, default=7200,
                        help='Maximum seconds for prepared workers to wait for the test')
    args = parser.parse_args()
    password = os.getenv('TE_QUEUE_DB_PASSWORD', '')
    if password and not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', password):
        parser.error('If set, use the same TE_QUEUE_DB_PASSWORD on every node')
    if not 1 <= args.port <= 65535 or not 1 <= args.prepare_timeout <= 86400:
        parser.error('Invalid port or preparation wait time')
    try:
        report = prepare(controller_address(args.controller), token(args.run_id), args.port,
                         args.prepare_timeout, password, args.policy_owner, ground=args.ground,
                         node_override=args.node)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'Preparation failed: {exc}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
