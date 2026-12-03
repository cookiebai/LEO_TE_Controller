import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import uuid
from contextlib import contextmanager

ROOT = Path(os.environ.get('FLEX_OUTPUT', '/output'))
APP = Path(__file__).resolve().parents[1]


def read(name, default=None):
    path = ROOT / name
    return json.loads(path.read_text()) if path.exists() else default


def put(name, value):
    path = ROOT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    os.replace(temporary, path)
    return value


def state():
    return read('state.json', {'token': uuid.uuid4().hex, 'selected': [], 'nodes': {},
                              'changes': [], 'policy': None, 'traffic': None})


def save(value):
    return put('state.json', value)


def call(args, text=None, check=True, timeout=25):
    result = subprocess.run([str(v) for v in args], input=text, text=True,
                            capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f'{args}: {result.stderr.strip() or result.stdout.strip()}')
    return result.stdout if check else result


def inside(node, args, text=None, check=True, timeout=25, original=False):
    backend = node.get('backend', 'docker')
    if backend == 'docker':
        if not original and not node.get('tool_container_id') and node.get('address_reader') and args[0] in ('ip', 'ping', 'tc'):
            image = os.environ.get('FLEX_TOOL_IMAGE', 'leo-te-flex-controller:20261118')
            return call(['docker', 'run', '--rm', '--network', 'container:'+node['container_id'],
                         '--entrypoint', args[0], image]+list(args[1:]), text=text, check=check, timeout=timeout)
        container = (None if original else node.get('tool_container_id')) or node.get('container_id') or node['container']
        prefix = ['docker', 'exec', '--user', '0'] + (['-i'] if text is not None else []) + [container]
    elif backend == 'netns':
        prefix = ['ip', 'netns', 'exec', node['namespace']]
    else:
        prefix = []
    return call(prefix + list(args), text=text, check=check, timeout=timeout)


def jinside(node, args, default=None, timeout=25, original=False):
    try:
        return json.loads(inside(node, args, timeout=timeout, original=original))
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
        return default


def identity(node):
    if node.get('backend', 'docker') == 'docker':
        actual = json.loads(call(['docker', 'inspect', node['container']]))[0]
        if actual['Id'] != node['container_id'] or not actual['State']['Running']:
            raise RuntimeError(f'{node["container"]}: container replaced/stopped; refusing stale state')
    else:
        inode = inside(node, ['stat', '-Lc', '%i', '/proc/self/ns/net']).strip()
        if node.get('netns_inode') and inode != node['netns_inode']:
            raise RuntimeError('Network namespace identity changed')


def short(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:12]


def log(event, **details):
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / 'events.jsonl').open('a') as stream:
        stream.write(json.dumps(dict(time=time.time(), event=event, **details), ensure_ascii=False) + '\n')


@contextmanager
def locked():
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / '.lock').open('w') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another command is running; wait for it to finish')
        yield
