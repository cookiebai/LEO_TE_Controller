#!/usr/bin/env python3
"""Replay the exported policies only in the locally owned lab66 containers.

Uses IPv6 SRH inline over the advertised node loopbacks; no new locator or
decapsulation SID is needed. This is a local simulation, not task-1's
production encap implementation.
"""
import argparse
import json
import re
import subprocess
from pathlib import Path

from start_lab66 import LABEL, STATE, layout

ROOT=Path(__file__).resolve().parent
POLICY_STATE=ROOT/'lab66-policy-state.json'
TABLE='6004'
PREF='12004'


def run(*args):
    return subprocess.check_output(args,text=True,stderr=subprocess.STDOUT).strip()


def dj(node,*args):
    return run('docker','exec',node,*args)


def address(node):
    if not re.fullmatch(r'L0[1-6](0[1-9]|1[01])',node):
        raise ValueError(f'Not a lab66 node: {node}')
    return f'fc00:{int(node[1:3]):x}:{int(node[3:5]):x}::1'


def lab():
    state=json.loads(STATE.read_text())
    nodes,links=layout()
    if set(state['containers'])!=set(nodes):
        raise ValueError('Incomplete local lab66 deployment')
    info=json.loads(run('docker','inspect',*nodes))
    for row in info:
        name=row['Name'].lstrip('/')
        if (row['Id']!=state['containers'][name] or
                row['Config']['Labels'].get(LABEL)!=state['owner'] or
                not row['State']['Running']):
            raise ValueError(f'Not an owned running lab66 container: {name}')
    ports={(a,b):pa for a,pa,b,pb in links}
    ports.update({(b,a):pb for a,pa,b,pb in links})
    return state,ports


def exported(controller):
    d='/run/leo-te/result'
    plan=json.loads(dj(controller,'cat',d+'/plan.json'))
    report=json.loads(dj(controller,'cat',d+'/policy-export.json'))
    if report['source_plan_time']!=plan['generated_at'] or not report['files']:
        raise ValueError('No current exported policies; run manual publish first')
    policies=[]
    for path in report['files']:
        if not re.fullmatch(r'/path\.cmd/leo_te_[A-Za-z0-9_-]+\.json',path):
            raise ValueError(f'Unexpected policy path: {path}')
        policies.append(json.loads(dj(controller,'cat',path)))
    return policies


def prepare(policies,ports):
    routes=[]
    pairs=set()
    for p in policies:
        src,dst=p['src'],p['dst']
        hops=p['via']
        if not hops or hops[-1]!=dst or len(set([src,*hops]))!=len(hops)+1:
            raise ValueError(f'Invalid physical path: {p["biz_id"]}')
        if (src,dst) in pairs:
            raise ValueError(f'Duplicate business endpoints: {src}, {dst}')
        pairs.add((src,dst))
        path=[src,*hops]
        for a,b in zip(path,path[1:]):
            if (a,b) not in ports:
                raise ValueError(f'Nonadjacent lab path {a} -> {b}')
            # Ensure the real IS-IS next hop is the expected physical port.
            r=json.loads(dj(a,'ip','-j','-6','route','get',address(b)))[0]
            if r.get('dev')!=ports[a,b] or not r.get('gateway'):
                raise ValueError(f'Unexpected route to {b} on {a}: {r}')
            if a==src:
                first=r
        # Inline adds the original destination automatically. Only intermediates
        # belong in segs; a one-hop path needs no SRH.
        segments=[address(n) for n in hops[:-1]]
        route={'biz_id':p['biz_id'],'src':src,'dst':dst,
               'gateway':first['gateway'],'dev':first['dev'],'segments':segments}
        routes.append(route)
    return routes


def rules(node):
    return json.loads(dj(node,'ip','-j','-6','rule','show'))


def preflight(routes):
    for node in sorted({r['src'] for r in routes}):
        if any(str(r.get('priority'))==PREF or str(r.get('table'))==TABLE for r in rules(node)):
            raise ValueError(f'Policy table/rule already used on {node}')
        q=subprocess.run(['docker','exec',node,'ip','-j','-6','route','show','table',TABLE],
                         text=True,capture_output=True)
        if q.returncode==0 and json.loads(q.stdout):
            raise ValueError(f'Policy table already contains routes on {node}')
        if q.returncode and 'FIB table does not exist' not in q.stderr:
            raise ValueError(f'Cannot inspect policy table on {node}: {q.stderr.strip()}')


def clear(state):
    if not POLICY_STATE.is_file():
        print('No installed local simulation policies.')
        return
    p=json.loads(POLICY_STATE.read_text())
    if p['owner']!=state['owner']:
        # Old containers have been replaced; don't touch the new routing tables.
        raise ValueError('Policy state is from a different deployment; move it aside after checking.')
    for node in sorted({r['src'] for r in p['routes']}):
        if any(str(r.get('priority'))==PREF and str(r.get('table'))==TABLE for r in rules(node)):
            dj(node,'ip','-6','rule','del','pref',PREF,'from',address(node)+'/128','lookup',TABLE)
    for r in p['routes']:
        q=subprocess.run(['docker','exec',r['src'],'ip','-j','-6','route','show','table',TABLE,
                          'exact',address(r['dst'])+'/128'],capture_output=True,text=True)
        if q.returncode==0 and json.loads(q.stdout):
            dj(r['src'],'ip','-6','route','del',address(r['dst'])+'/128','table',TABLE,'metric','10')
    POLICY_STATE.unlink()
    print('Local simulation policies removed; main IS-IS routes unchanged.')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--controller',default='L0305')
    g=p.add_mutually_exclusive_group()
    g.add_argument('--check',action='store_true',help='Read-only preflight')
    g.add_argument('--clear',action='store_true',help='Remove only this script’s local test policies')
    a=p.parse_args()
    try:
        state,ports=lab()
        if a.clear:
            clear(state);return
        if POLICY_STATE.exists():
            raise ValueError('Existing local policies; run --clear before a new baseline')
        if a.controller not in state['containers']:
            raise ValueError('Controller is not a lab66 node')
        routes=prepare(exported(a.controller),ports)
        preflight(routes)
        print(f'Checked {len(routes)} policies, all physical hops and next hops valid.')
        if a.check:
            return
        # Save the bounded set of intended changes for cleanup, even if an
        # installation command fails midway. Main routing is never replaced.
        POLICY_STATE.write_text(json.dumps({'owner':state['owner'],'routes':routes},indent=2)+'\n')
        for node in sorted(state['containers']):
            dj(node,'sh','-c','for f in /proc/sys/net/ipv6/conf/eth[1-4]/seg6_enabled; do [ ! -f "$f" ] || echo 1 > "$f" || exit 1; done')
        for r in routes:
            args=['ip','-6','route','add',address(r['dst'])+'/128','table',TABLE]
            if r['segments']:
                args+=['encap','seg6','mode','inline','segs',','.join(r['segments'])]
            args+=['via',r['gateway'],'dev',r['dev'],'metric','10','mtu','1280']
            dj(r['src'],*args)
        for node in sorted({r['src'] for r in routes}):
            dj(node,'ip','-6','rule','add','pref',PREF,'from',address(node)+'/128','lookup',TABLE)
        print(f'Installed {len(routes)} local test policies; IPv6 traffic with explicit source loopback uses table {TABLE}.')
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        p.exit(1,f'Local policy step failed: {exc}\n')


if __name__=='__main__':
    main()
