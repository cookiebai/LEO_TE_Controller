"""Explicit isolated acceptance network, created inside the test container only."""
import time

from .common import call, save, inside, put
from .discovery import scan, choose


def create(s, count=3, ipv4=False):
    if s.get('changes') and any(c['status'] in ('pending', 'applied') for c in s['changes']) or s.get('lab'):
        raise ValueError('Undo the current test before creating a new isolated lab')
    token = s['token'][:6]
    names = ['A', 'B', 'C'][:count]
    s['lab'] = dict(namespaces=[], links=[], count=count, isolated=True, created_at=time.time())
    save(s)
    nodes = {}
    for index, name in enumerate(names):
        namespace = f'lf-{token}-{name}'
        s['lab']['namespaces'].append(namespace);save(s)
        call(['ip', 'netns', 'add', namespace])
        node = dict(key=name, container=namespace, namespace=namespace, backend='netns')
        nodes[name] = node
        inside(node, ['ip', 'link', 'set', 'lo', 'up'])
        inside(node, ['ip', '-6', 'addr', 'add', f'fd40:{token[:4]}:{token[2:6]}::{index+1}/128', 'dev', 'lo'])
        inside(node, ['ip', '-4', 'addr', 'add', f'10.251.0.{index+1}/32', 'dev', 'lo'])
        inside(node, ['sysctl', '-w', 'net.ipv6.conf.all.forwarding=1'])
        inside(node, ['sysctl', '-w', 'net.ipv4.ip_forward=1'])
    pairs = [('A', 'B')] + ([('A', 'C'), ('C', 'B')] if count == 3 else [])
    direct = {}
    for index, (left, right) in enumerate(pairs):
        host_a, host_b = f'f{token}{index}a', f'f{token}{index}b'
        s['lab']['links'].append([host_a, host_b]);save(s)
        call(['ip', 'link', 'add', host_a, 'type', 'veth', 'peer', 'name', host_b])
        for name, host, side in [(left, host_a, 1), (right, host_b, 2)]:
            call(['ip', 'link', 'set', host, 'netns', nodes[name]['namespace']])
            iface = f'eth{index+1}'
            inside(nodes[name], ['ip', 'link', 'set', host, 'name', iface])
            inside(nodes[name], ['ip', 'link', 'set', iface, 'up'])
            inside(nodes[name], ['ip', '-6', 'addr', 'add', f'fd41:{token[:4]}:{token[2:6]}:{index+1}::{side}/64', 'dev', iface, 'nodad'])
            inside(nodes[name], ['ip', '-4', 'addr', 'add', f'10.252.{index+1}.{side}/30', 'dev', iface])
            peer = right if name == left else left
            direct[(name, peer)] = dict(interface=iface,
                ipv6=f'fd41:{token[:4]}:{token[2:6]}:{index+1}::{3-side}', ipv4=f'10.252.{index+1}.{3-side}')
    for name, node in nodes.items():
        for target in names:
            if name == target:
                continue
            route = direct[(name, target)]
            index = names.index(target)+1
            inside(node, ['ip', '-6', 'route', 'add', f'fd40:{token[:4]}:{token[2:6]}::{index}/128',
                          'via', route['ipv6'], 'dev', route['interface']])
            inside(node, ['ip', '-4', 'route', 'add', f'10.251.0.{index}/32',
                          'via', route['ipv4'], 'dev', route['interface']])
    discovered = scan(preset=list(nodes.values()))
    selection = choose(discovered, 'A', 'B',
        src_ip='10.251.0.1' if ipv4 else None, dst_ip='10.251.0.2' if ipv4 else None)
    s.update(nodes=discovered, selected=list(discovered), selection=selection,
             rate_kbps=4000, port=30000+int(s['token'][:5], 16)%15000)
    save(s)
    put('lab.json', s['lab'])
    print('ISOLATED LAB READY:', count, 'real network namespaces; NOT the task-1 field topology', flush=True)
    return s


def cleanup(s):
    lab = s.get('lab')
    if not lab:
        return
    for namespace in reversed(lab['namespaces']):
        # Names are unique to this session and only live in this controller's /run/netns.
        call(['ip', 'netns', 'del', namespace], check=False)
    for pair in lab['links']:
        for link in pair:
            call(['ip', 'link', 'del', link], check=False)
    s['lab'] = None;save(s)
