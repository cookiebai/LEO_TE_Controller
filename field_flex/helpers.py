"""Use uniform tools in a node's existing network namespace, without rebuilding it."""
import json
import os

from .common import call, inside, save, short, put


def ensure(s):
    image = os.environ.get('FLEX_TOOL_IMAGE', 'leo-te-flex-controller:20261118')
    results = []
    s.setdefault('helpers', [])
    for key, node in s['nodes'].items():
        if node.get('backend', 'docker') != 'docker':
            continue
        if node.get('tool_container_id'):
            try:
                row = json.loads(call(['docker', 'inspect', node['tool_container_id']]))[0]
                if row['State']['Running'] and row['Config']['Labels'].get('leo-flex.owner') == s['token']:
                    results.append(dict(node=key, result='reused', id=row['Id']))
                    continue
            except Exception:
                pass
            raise ValueError('The recorded tool container disappeared; undo before preparing again')
        name = 'leo-flex-tool-'+s['token'][:8]+'-'+short(key)[:6]
        entry = dict(node=key, name=name, id=None, owner=s['token'])
        s['helpers'].append(entry);save(s)
        try:
            identifier = call(['docker', 'run', '-d', '--name', name, '--privileged',
                '--network', 'container:'+node['container_id'], '--label', 'leo-flex.owner='+s['token'],
                '--label', 'leo-flex.node='+node['container_id'], image, 'serve']).strip()
            entry['id'] = identifier;node['tool_container_id'] = identifier;save(s)
            before = inside(node, ['stat', '-Lc', '%i', '/proc/self/ns/net'], original=True).strip()
            after = inside(node, ['stat', '-Lc', '%i', '/proc/self/ns/net']).strip()
            if before != after:
                raise RuntimeError('Tool did not join the exact original node network namespace')
            results.append(dict(node=key, result='ready', id=identifier, netns_inode=after))
        except Exception as exc:
            if not entry.get('id'):
                try:
                    row = json.loads(call(['docker', 'inspect', name]))[0]
                    if (row['Config'].get('Labels') or {}).get('leo-flex.owner') == s['token']:
                        entry['id'] = row['Id']
                except Exception:
                    pass
            entry['error'] = str(exc);save(s)
            results.append(dict(node=key, result='unavailable', error=str(exc)))
    put('helpers.json', results)
    return results


def cleanup(s):
    failures = []
    for entry in reversed(s.get('helpers', [])):
        if not entry.get('id') or entry.get('removed'):
            continue
        try:
            records = json.loads(call(['docker', 'inspect', entry['id']]))
            row = records[0]
            if row['Config']['Labels'].get('leo-flex.owner') != s['token']:
                raise RuntimeError('Helper ownership changed')
            call(['docker', 'rm', '-f', entry['id']])
            entry['removed'] = True
            s['nodes'][entry['node']].pop('tool_container_id', None)
            save(s)
        except Exception as exc:
            failures.append(dict(id=entry['id'], error=str(exc)))
    put('helper-cleanup.json', dict(failures=failures, helpers=s.get('helpers', [])))
    if failures:
        raise RuntimeError('Some owned helpers need inspection; see helper-cleanup.json')
