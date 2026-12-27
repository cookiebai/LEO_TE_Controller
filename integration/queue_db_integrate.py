"""Manage the independent task-4 queue Redis on the selected control node."""

import argparse
import ipaddress
import json
import os
import secrets
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import redis

if __package__:
    from .lsdb_integrate import node_identity
else:
    from lsdb_integrate import node_identity

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))
from throughput.lib.leo_throughput.redis_source import redis_source, tcp_connect

STATE_DIR = Path('/run/leo-te/queue-db')
PORT = 6380
DATA_ACL = ('~leo:queue:*', '~leo:throughput:*', '+ping', '+get', '+mget', '+set',
            '+scan', '+type', '+dbsize', '+rpush', '+ltrim', '+lrange', '+time')


def state_path(directory=STATE_DIR):
    return Path(directory)/'connection.json'


def load_state(directory=STATE_DIR):
    path = state_path(directory)
    return json.loads(path.read_text()) if path.is_file() else None


def local_queue_url(directory=STATE_DIR):
    try:
        return (load_state(directory) or {}).get('local_url')
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def private_write(path, text):
    temporary = path.with_suffix(path.suffix+'.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as handle:
        handle.write(text)
    temporary.chmod(0o600)
    temporary.replace(path)


def automatic_bind():
    result = subprocess.run(['ip','-j','-6','addr','show','dev','lo'], capture_output=True, text=True, check=True, timeout=5)
    identities = {identity[2] for row in json.loads(result.stdout) for a in row.get('addr_info', [])
                  if a.get('family') == 'inet6'
                  if (identity := node_identity(a['local']+'/'+str(a['prefixlen'])))}
    if len(identities) != 1:
        raise ValueError('Cannot identify a unique configured node loopback; provide --bind <local reachable IP>')
    return identities.pop()


def make_url(address, port, password=None):
    host = f'[{address}]' if ':' in address else address
    if not password:
        return f'redis://{host}:{port}/0'
    return f'redis://leo-queue:{quote(password,safe="")}@{host}:{port}/0'


class SatelliteConnection(redis.Connection):
    """redis-py 5.0.1 has no source_address argument for TCP connections."""

    def _connect(self):
        source = redis_source(self.host)
        if source is None:
            return super()._connect()
        sock = tcp_connect(self.host, self.port,
                           timeout=self.socket_connect_timeout,
                           source_address=source)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.socket_keepalive:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                for option, value in (self.socket_keepalive_options or {}).items():
                    sock.setsockopt(socket.IPPROTO_TCP, option, value)
            sock.settimeout(self.socket_timeout)
            return sock
        except Exception:
            sock.close()
            raise


def redis_client(url, **options):
    # Keep the native SSL and Unix-domain connection classes intact.
    if urlsplit(url).scheme == 'redis':
        options['connection_class'] = SatelliteConnection
    return redis.Redis.from_url(url, **options)


def admin_client(state):
    return redis.Redis(host='127.0.0.1', port=state['port'], username='leo-admin',
                       password=state['admin_password'], decode_responses=True,
                       socket_connect_timeout=2, socket_timeout=3)


def running_id(state):
    if not state:
        return None
    try:
        return admin_client(state).info('server')['run_id']
    except (redis.RedisError, KeyError):
        return None


def owned_running(state):
    return bool(state and state.get('run_id') and running_id(state) == state['run_id'])


def enable_throughput_access(state):
    """Upgrade only our authenticated, owned instance; retain existing data."""
    client = admin_client(state)
    try:
        client.execute_command('ACL', 'SETUSER', 'leo-queue' if state.get('queue_password') else 'default', *DATA_ACL)
        client.execute_command('ACL', 'SAVE')
    finally:
        client.close()


def port_open(address, port):
    try:
        with socket.create_connection((address,port),timeout=.5):
            return True
    except OSError:
        return False


def redis_runtime():
    packaged = ROOT/'vendor/redis'
    # The original task-3 boot script uses pkill -x redis-server. A distinct
    # executable/comm name keeps our independently managed service out of it.
    binary = packaged/'bin/leo-queue-redis'
    env = os.environ.copy()
    if binary.is_file():
        env['LD_LIBRARY_PATH'] = str(packaged/'lib') + (':'+env['LD_LIBRARY_PATH'] if env.get('LD_LIBRARY_PATH') else '')
        return str(binary), env
    binary = shutil.which('redis-server')
    if not binary:
        raise RuntimeError('Redis server is not installed; use the queue-db integration image')
    return binary, env


def start(directory, bind=None, port=None, queue_password=None):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    old = load_state(directory)
    port = port if port is not None else (old or {}).get('port', PORT)
    if queue_password and not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', queue_password):
        raise ValueError('Shared queue password must contain 16–128 URL-safe characters')
    if owned_running(old):
        if (bind and str(ipaddress.ip_address(bind)) != old['bind']) or port != old['port']:
            raise ValueError('Queue DB is already running with another address; stop it before changing configuration')
        if queue_password is not None and (queue_password or None) != old.get('queue_password'):
            raise ValueError('Queue DB is already running with a different password; use the existing queue credentials')
        enable_throughput_access(old)
        return old
    address = ipaddress.ip_address(bind or (old or {}).get('bind') or automatic_bind())
    if address.is_unspecified or address.is_multicast or address.is_link_local:
        raise ValueError('Bind to a specific local, reachable unicast address, not a wildcard')
    address = str(address)
    if not 1 <= port <= 65535:
        raise ValueError('Invalid port')
    if any(port_open(a, port) for a in {'127.0.0.1', address}):
        raise RuntimeError(f'Port {port} is already in use; existing service left untouched')
    admin = (old or {}).get('admin_password') or secrets.token_urlsafe(32)
    password = (queue_password or None) if queue_password is not None else (old or {}).get('queue_password')
    state = dict(bind=address, port=port, admin_password=admin, queue_password=password,
                 url=make_url(address,port,password), local_url=make_url('127.0.0.1',port,password))
    acl = directory/'users.acl'
    data_rule = (f'user default off\nuser leo-queue on >{password} {" ".join(DATA_ACL)}\n'
                 if password else f'user default reset on nopass {" ".join(DATA_ACL)}\n')
    private_write(acl, data_rule + f'user leo-admin on >{admin} ~* +@all\n')
    config = directory/'redis.conf'
    addresses = '127.0.0.1' + (' '+address if address != '127.0.0.1' else '')
    # Data are expiring snapshots; no disk persistence or interference with task-3's Redis.
    private_write(config, f'bind {addresses}\nport {port}\nprotected-mode yes\n'
                  f'dir "{directory}"\naclfile "{acl}"\nlogfile "{directory}/redis.log"\n'
                  f'pidfile "{directory}/redis.pid"\ndaemonize yes\nsave ""\nappendonly no\n')
    binary, env = redis_runtime()
    subprocess.run([binary, str(config)], env=env, check=True, timeout=10, capture_output=True, text=True)
    for _ in range(20):
        found = running_id(state)
        if found:
            state['run_id'] = found
            private_write(state_path(directory),json.dumps(state,indent=2)+'\n')
            return state
        time.sleep(.2)
    raise RuntimeError(f'Queue DB did not start; inspect {directory}/redis.log')


def stop(directory):
    state = load_state(directory)
    if not owned_running(state):
        return False
    try:
        admin_client(state).shutdown(nosave=True)
    except redis.ConnectionError:
        pass
    return not owned_running(state)


def status(directory):
    state = load_state(directory)
    if not owned_running(state):
        return {'ready':False,'port':(state or {}).get('port',PORT)}
    client=redis.Redis.from_url(state['local_url'],decode_responses=True,socket_timeout=3,socket_connect_timeout=2)
    return dict(ready=client.ping(),bind=state['bind'],port=state['port'],
                authentication='password' if state.get('queue_password') else 'none',
                current_nodes=sum(1 for _ in client.scan_iter('leo:queue:*')))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir',type=Path,default=STATE_DIR)
    sub=parser.add_subparsers(dest='action',required=True)
    st=sub.add_parser('start');st.add_argument('--bind');st.add_argument('--port',type=int)
    for action in ('status','url','local-url','stop'):
        sub.add_parser(action)
    args=parser.parse_args()
    try:
        if args.action=='start':
            start(args.state_dir,args.bind,args.port,os.getenv('TE_QUEUE_DB_PASSWORD'))
            print(json.dumps(status(args.state_dir),ensure_ascii=False))
        elif args.action=='status':
            print(json.dumps(status(args.state_dir),ensure_ascii=False))
        elif args.action in ('url','local-url'):
            state=load_state(args.state_dir)
            if not owned_running(state):
                raise RuntimeError('Queue DB is not running')
            print(state['url' if args.action=='url' else 'local_url'])
        elif args.action=='stop':
            print(json.dumps({'stopped':stop(args.state_dir)}))
    except (OSError,ValueError,RuntimeError,KeyError,redis.RedisError,subprocess.SubprocessError) as exc:
        parser.exit(1,f'Queue DB: {exc}\n')


if __name__=='__main__':
    main()
