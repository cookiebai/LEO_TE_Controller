#!/usr/bin/env python3
"""Create an isolated local 6×11 FRR lab matching configure_node66.py."""

import argparse
import json
import os
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IMAGE = 'integration:latest'
CONFIG = ROOT / '课题一' / 'configure_node66.py'
STATE = ROOT / 'lab66-state.json'
LABEL = 'leo.lab66.owner'


def run(*args, timeout=120, capture=False):
    result = subprocess.run(args, text=True, capture_output=capture, check=True, timeout=timeout)
    return result.stdout.strip() if capture else None


def node(r, n):
    return f'L{r:02d}{n:02d}'


def layout():
    nodes = [node(r,n) for r in range(1,7) for n in range(1,12)]
    # Configure_node66 connects ring-local eth1 -> next eth2, including wrap;
    # ring-to-ring eth4 -> next ring eth3, without an outer-ring wrap.
    links = []
    for r in range(1,7):
        for n in range(1,12):
            links.append((node(r,n),'eth1',node(r,n%11+1),'eth2'))
            if r < 6:
                links.append((node(r,n),'eth4',node(r+1,n),'eth3'))
    return nodes, links


def write_state(state):
    temp = STATE.with_suffix('.tmp')
    temp.write_text(json.dumps(state, indent=2)+'\n')
    temp.replace(STATE)


def inspect(name):
    return json.loads(run('docker','inspect',name,capture=True))[0]


def start(image, network_setup='task1'):
    if os.geteuid() != 0:
        raise SystemExit('Run this on the server with sudo: sudo python3 start_lab66.py')
    if STATE.exists():
        raise SystemExit('A lab66 state file exists. Inspect the previous deployment first.')
    if network_setup == 'task1' and not CONFIG.is_file():
        raise SystemExit(f'Missing {CONFIG}')
    nodes, links = layout()
    image_id = run('docker','image','inspect','--format','{{.Id}}',image,capture=True)
    existing=set(run('docker','ps','-a','--format','{{.Names}}',capture=True).splitlines())
    conflict=existing.intersection(nodes)
    if conflict:
        raise SystemExit('Existing containers left untouched: '+', '.join(sorted(conflict)))
    if network_setup == 'task4':
        run('docker','run','--rm','--network','none','--entrypoint','sh',image_id,
            '/LEO_TE_Controller/run_integrate.sh','network','--help',capture=True)
    owner=uuid.uuid4().hex
    state={'owner':owner,'image':image,'image_id':image_id,'network_setup':network_setup,
           'containers':{},'host_interfaces':[]}
    write_state(state)
    pids={}
    for i,name in enumerate(nodes,1):
        # All nodes use the same resolved image. Start FRR only after wiring.
        cid=run('docker','run','-d','--name',name,'--hostname',name,
                '--label',f'{LABEL}={owner}','--network','none','--privileged',
                '--sysctl','net.ipv6.conf.all.disable_ipv6=0',
                '--sysctl','net.ipv6.conf.all.forwarding=1',
                '--entrypoint','sleep',image_id,'infinity',capture=True)
        state['containers'][name]=cid
        write_state(state)
        pids[name]=str(inspect(name)['State']['Pid'])
        if i%11==0:
            print(f'Containers created: {i}/66',flush=True)
    for i,(a,pa,b,pb) in enumerate(links,1):
        # Short, unique temporary names exist only until the pair enters netns.
        va=f'l6{owner[:5]}{i:03d}a';vb=f'l6{owner[:5]}{i:03d}b'
        run('ip','link','add',va,'type','veth','peer','name',vb)
        state['host_interfaces'].extend([va,vb]);write_state(state)
        for dev,name,port in [(va,a,pa),(vb,b,pb)]:
            run('ip','link','set',dev,'netns',pids[name])
            run('nsenter','-t',pids[name],'-n','ip','link','set',dev,'name',port)
            run('nsenter','-t',pids[name],'-n','ip','link','set',port,'up')
        if i%20==0 or i==len(links):
            print(f'Point-to-point links: {i}/{len(links)}',flush=True)
    # Both configuration paths use the node identity and the same port layout.
    with tempfile.TemporaryDirectory(prefix='leo-lab66-') as tmp:
        for i,name in enumerate(nodes,1):
            cfg=Path(tmp)/f'{name}.json'
            cfg.write_text(json.dumps({'name':name})+'\n')
            run('docker','cp',str(cfg),f'{name}:/cfg.sh',capture=True)
            if network_setup == 'task4':
                run('docker','exec',name,'sh','/LEO_TE_Controller/run_integrate.sh',
                    'network','prepare',timeout=120)
            else:
                run('docker','cp',str(CONFIG),f'{name}:/configure_node66.py',capture=True)
                run('docker','exec',name,'python3','/configure_node66.py',
                    '--configure-link-addresses',timeout=120)
            if i%11==0:
                print(f'FRR configured: {i}/66',flush=True)
    print('Waiting for real IS-IS convergence (up to 180 seconds)...',flush=True)
    deadline=time.monotonic()+180
    while time.monotonic()<deadline:
        p=subprocess.run(['docker','exec','L0305','sh','/LEO_TE_Controller/run_integrate.sh',
                          'lsdb','--expected-nodes','66','--expected-links','242','--strict'],
                         capture_output=True,text=True,timeout=30)
        if p.returncode==0:
            try:
                result=json.loads(p.stdout)
                if result['node_count']==66 and result['directed_link_count']==242 and result['connected']:
                    print('Network ready: 66 nodes, 121 bidirectional links.',flush=True)
                    print('Controller: docker exec -it L0305 bash')
                    return
            except (ValueError,KeyError):
                pass
        time.sleep(5)
    raise SystemExit('FRR convergence not confirmed. Inspect L0305 using docker exec L0305 vtysh -c "show isis neighbor". Containers retained for diagnosis.')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--image',default=IMAGE)
    p.add_argument('--network-setup',choices=('task1','task4'),default='task1',
                   help='task1: local configure_node66.py; task4: in-image network prepare')
    p.add_argument('--plan',action='store_true',help='Print topology without changing host')
    a=p.parse_args()
    if a.plan:
        nodes,links=layout()
        print(json.dumps({'nodes':len(nodes),'bidirectional_links':len(links),
                          'directed_links':2*len(links),'sample_links':links[:4],
                          'image':a.image,'network_setup':a.network_setup},indent=2))
        return
    try:
        start(a.image,a.network_setup)
    except (subprocess.SubprocessError,OSError,ValueError) as e:
        raise SystemExit(f'Lab start failed: {e}. Inspect {STATE}; existing containers are not removed automatically.')


if __name__=='__main__':
    main()
