"""Configure this satellite's existing interfaces and FRR without task-1 scripts."""
import argparse
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from integration.lsdb_integrate import node_identity, parse_lsdb, read_lsdb, write_json

RUNTIME=Path('/run/leo-te')
CFG=Path('/cfg.sh')
FRR=Path('/etc/frr')
NODE=re.compile(r'L(\d{2})(\d{2})')
IFACE=re.compile(r'[A-Za-z0-9_.-]{1,15}')


def xy(name):
    m=NODE.fullmatch(name)
    if not m or not all(1<=int(v)<=99 for v in m.groups()):
        raise ValueError(f'Invalid LXXYY identity: {name}')
    return tuple(map(int,m.groups()))


def name(r,n):
    return f'L{r:02d}{n:02d}'


def loopback(node):
    r,n=xy(node)
    return f'fc00:{r:x}:{n:x}::1/128'


def locator(node):
    r,n=xy(node)
    return f'fc00:{r:x}:{n:x}::/48'


def locator_base(node):
    return str(ipaddress.IPv6Network(locator(node)).network_address)


def command(*args,timeout=10):
    p=subprocess.run(args,text=True,capture_output=True,timeout=timeout)
    if p.returncode:
        raise RuntimeError(f'{args[0]}: {(p.stderr or p.stdout).strip()}')
    return p.stdout


def local_identity(cfg,addresses,explicit=None):
    claimed=set()
    if cfg.get('name'):
        xy(cfg['name']);claimed.add(cfg['name'])
    if explicit:
        xy(explicit);claimed.add(explicit)
    for row in addresses:
        if row.get('ifname')!='lo':continue
        for a in row.get('addr_info',[]):
            if a.get('family')=='inet6':
                identity=node_identity(a['local']+'/'+str(a['prefixlen']))
                if identity:claimed.add(identity[0])
    if not claimed and NODE.fullmatch(socket.gethostname()):
        claimed.add(socket.gethostname())
    if len(claimed)!=1:
        raise ValueError('Cannot identify one node from cfg.sh/loopback/hostname; use --node LXXYY')
    return claimed.pop()


def link_address(node,peer):
    """Both ends derive the same prefix, following task-1's grid convention."""
    a,b=xy(node),xy(peer)
    if a==b:raise ValueError('Self link')
    if a[0]==b[0]:
        r=a[0];lo,hi=sorted((a[1],b[1]))
        if hi-lo==1:
            start,end=lo,hi
        elif lo==1:
            start,end=hi,lo  # within-ring wrap
        else:
            start=end=None
        if start is not None:
            side=1 if a[1]==start else 2
            return str(ipaddress.IPv6Interface(f'fc00:{r:x}:{start:x}:{end:x}::{side}/64'))
    elif a[1]==b[1]:
        lo,hi=sorted((a[0],b[0]));n=a[1]
        if hi-lo==1:
            start=lo
        elif lo==1:
            start=hi  # only used when provided metadata declares ring wrap
        else:
            start=None
        if start is not None:
            side=1 if a[0]==start else 2
            return str(ipaddress.IPv6Interface(f'fc00:9000:{start-1:x}:{n:x}::{side}/64'))
    # Arbitrary metadata-declared links use a separate, deterministic prefix.
    first,second=sorted((a,b))
    i,j=(r*100+n for r,n in (first,second))
    side=1 if a==first else 2
    return str(ipaddress.IPv6Interface(f'fc00:a000:{i:x}:{j:x}::{side}/64'))


def get_ports(node,cfg,interfaces,rings,cols,wrap):
    actual={v['ifname']:v for v in interfaces}
    by_mac={str(v.get('address','')).lower():v['ifname'] for v in interfaces if v.get('address')}
    selected={};warnings=[]
    metadata=cfg.get('ports')
    source='cfg-linkid' if isinstance(metadata,dict) and metadata else 'interface-grid'
    if source=='cfg-linkid':
        for mac,port in metadata.items():
            if not isinstance(port,dict):continue
            links=port.get('linkid') or []
            if not links:continue # spare ports are not wired business links
            interface=by_mac.get(str(mac).lower(),port.get('eth'))
            if not isinstance(links,list) or len(links)!=1:
                warnings.append(f'{interface}: invalid linkid');continue
            m=re.fullmatch(r'(L\d{4})(L\d{4})',str(links[0]))
            if not m or node not in m.groups() or m[1]==m[2]:
                warnings.append(f'{interface}: invalid peer identity');continue
            peer=m[2] if m[1]==node else m[1]
            try:xy(peer)
            except ValueError:
                warnings.append(f'{interface}: invalid peer identity');continue
            if interface in selected:
                warnings.append(f'{interface}: duplicate interface claim');continue
            selected[interface]=peer
    else:
        r,n=xy(node)
        if not 1<=r<=rings or not 1<=n<=cols:
            raise ValueError('Node outside fallback grid; supply actual --rings and --cols')
        if cols>1:
            selected.update(eth1=name(r,n%cols+1),eth2=name(r,(n-2)%cols+1))
        if r>1:selected['eth3']=name(r-1,n)
        elif wrap and rings>1:selected['eth3']=name(rings,n)
        if r<rings:selected['eth4']=name(r+1,n)
        elif wrap and rings>1:selected['eth4']=name(1,n)
    result={};peers=set()
    for interface,peer in selected.items():
        if (not isinstance(interface,str) or not IFACE.fullmatch(interface) or interface in ('lo','eth0','eth5')):
            warnings.append(f'{interface}: management/invalid interface skipped');continue
        if interface not in actual:
            warnings.append(f'{interface}: existing physical port missing');continue
        if peer in peers:
            warnings.append(f'{interface}: parallel peer {peer} not configured twice');continue
        peers.add(peer)
        result[interface]={'peer':peer,'address':link_address(node,peer)}
    return source,result,warnings


def frr_config(node,ports):
    r,n=xy(node)
    lines=['!','frr defaults traditional',f'hostname {node}','log file /var/log/frr/frr.log',
           'service integrated-vtysh-config','!','ipv6 forwarding','!',
           'interface lo',f' ipv6 address {loopback(node)}',' ipv6 router isis SRv6',
           ' isis passive',' isis circuit-type level-1','!']
    for iface,port in sorted(ports.items()):
        lines += [f'interface {iface}',f' ipv6 address {port["address"]}',' ipv6 router isis SRv6',
                  ' isis circuit-type level-1',' isis network point-to-point',' isis hello-interval 3',
                  ' isis hello-multiplier 3','!']
    lines += ['segment-routing',' srv6','  locators','   locator LOC',
              f'    prefix {locator(node)} block-len 32 node-len 16 func-bits 16',
              '   exit','  exit',' exit','exit','!',
              'router isis SRv6',f' net 49.0001.0000.{r:04x}.{n:04x}.00',
              ' is-type level-1',' metric-style wide',' topology ipv6-unicast',
              ' attached-bit receive ignore',' log-adjacency-changes',
              ' segment-routing on',' segment-routing srv6','  locator LOC','!','line vty','!','end','']
    return '\n'.join(lines)


def configured_addresses(rows):
    return {r['ifname']:{str(ipaddress.IPv6Interface(a['local']+'/'+str(a['prefixlen'])))
                       for a in r.get('addr_info',[]) if a.get('family')=='inet6'} for r in rows}


def isis_running():
    try:
        command('vtysh','-c','show isis neighbor')
        return True
    except (OSError,RuntimeError,subprocess.SubprocessError):
        return False


def sysctl(interface,field,value):
    Path('/proc/sys/net/ipv6/conf',interface,field).write_text(str(value)+'\n')


def start_frr(node,ports):
    backup=RUNTIME/'network-backup';backup.mkdir(parents=True,exist_ok=True)
    FRR.mkdir(parents=True,exist_ok=True)
    for file in ('frr.conf','daemons','vtysh.conf'):
        src=FRR/file
        if src.exists() and not (backup/file).exists():shutil.copy2(src,backup/file)
    active=isis_running()
    (FRR/'frr.conf').write_text(frr_config(node,ports))
    (FRR/'daemons').write_text('zebra=yes\nisisd=yes\nstaticd=yes\nbgpd=no\nospfd=no\nospf6d=no\n'
        'ripd=no\nripngd=no\npimd=no\nldpd=no\nnhrpd=no\neigrpd=no\nbabeld=no\nsharpd=no\npbrd=no\n'
        'bfdd=no\nfabricd=no\nvrrpd=no\nzebra_options=" -s 90000000"\nisisd_options=" -A ::1"\n')
    (FRR/'vtysh.conf').write_text('service integrated-vtysh-config\n')
    init=next((v for v in ('/usr/lib/frr/frrinit.sh','/etc/init.d/frr') if Path(v).is_file()),None)
    if not init:raise RuntimeError('FRR startup script missing in image')
    with (RUNTIME/'network-frr.log').open('w') as log:
        subprocess.run([init,'restart' if active else 'start'],stdout=log,stderr=subprocess.STDOUT,check=True,timeout=90)
    if not isis_running():raise RuntimeError('FRR IS-IS daemon unavailable after startup')


def prepare(args):
    cfg_warning=None
    try:
        cfg=json.loads(CFG.read_text()) if CFG.is_file() else {}
        if not isinstance(cfg,dict):raise ValueError('cfg.sh is not an object')
    except (OSError,ValueError,TypeError) as exc:
        cfg={};cfg_warning=f'cfg.sh unavailable: {exc}'
    interfaces=json.loads(command('ip','-j','link','show'))
    addresses=json.loads(command('ip','-j','-6','addr','show'))
    node=local_identity(cfg,addresses,args.node)
    source,ports,warnings=get_ports(node,cfg,interfaces,args.rings,args.cols,args.wrap_rings)
    if cfg_warning:warnings.append(cfg_warning)
    report={'node':node,'loopback':loopback(node),'source':source,'ports':ports,
            'warnings':warnings,'status':'PREPARING'}
    # Keep already configured and running FRR untouched if the complete
    # expected address set is present.
    existing=configured_addresses(addresses)
    from integration.queue_agent_integrate import local_config
    try:existing_ports=set(local_config())
    except (OSError,ValueError):existing_ports=set()
    if (str(ipaddress.IPv6Interface(loopback(node))) in existing.get('lo',set())
            and set(ports)==existing_ports and all(v['address'] in existing.get(i,set()) for i,v in ports.items())
            and isis_running()):
        report['status']='ALREADY_CONFIGURED'
        return report
    try:
        sysctl('all','forwarding',1)
        sysctl('all','seg6_enabled',1)
        sysctl('default','seg6_enabled',1)
        sysctl('lo','disable_ipv6',0)
        sysctl('lo','seg6_enabled',1)
        command('ip','link','set','lo','up')
        command('ip','-6','addr','replace',loopback(node),'dev','lo','nodad')
        # Satellite loopbacks live inside their fc00:<ring>:<node>::/48 SRv6
        # locator.  The kernel seg6local End route is what actually processes
        # inline SRH packets at intermediate/tail satellites; FRR SRv6 state
        # alone does not create this input route.
        command('ip','-6','route','replace','local',locator_base(node)+'/128','dev','lo')
        command('ip','-6','route','replace',locator(node),'encap','seg6local','action','End','dev','lo')
    except (OSError,RuntimeError,subprocess.SubprocessError) as exc:
        report.update(status='FAILED',error=str(exc));return report
    ready={}
    for iface,port in ports.items():
        try:
            sysctl(iface,'disable_ipv6',0)
            sysctl(iface,'seg6_enabled',1)
            command('ip','link','set',iface,'up')
            command('ip','-6','addr','replace',port['address'],'dev',iface,'nodad')
            ready[iface]=port
        except (OSError,RuntimeError,subprocess.SubprocessError) as exc:
            warnings.append(f'{iface}: {exc}')
    try:
        start_frr(node,ready)
        report['configured_ports']=list(ready)
        report['status']='CONFIGURED' if ready and not warnings else 'PARTIAL'
    except (OSError,RuntimeError,subprocess.SubprocessError) as exc:
        report.update(status='FAILED',error=str(exc))
    return report


def network_status():
    try:
        topology=parse_lsdb(read_lsdb())
        return {k:topology.get(k) for k in ('source','local_node','node_count','directed_link_count',
                                           'connected','checks_passed','warnings')}
    except (OSError,RuntimeError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        return {'status':'WAITING_FOR_ISIS','error':str(exc)}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=('prepare','status'))
    p.add_argument('--node')
    p.add_argument('--rings',type=int,default=6)
    p.add_argument('--cols',type=int,default=11)
    p.add_argument('--wrap-rings',action='store_true')
    a=p.parse_args()
    if not 1<=a.rings<=99 or not 1<=a.cols<=99:p.error('Invalid grid dimensions')
    RUNTIME.mkdir(parents=True,exist_ok=True)
    try:
        report=prepare(a) if a.action=='prepare' else network_status()
    except (OSError,RuntimeError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        report={'status':'FAILED','error':str(exc)}
    write_json(RUNTIME/('network-setup.json' if a.action=='prepare' else 'network-status.json'),report)
    print(json.dumps(report,ensure_ascii=False,indent=2))
    if report.get('status')=='FAILED':raise SystemExit(1)


if __name__=='__main__':
    main()
