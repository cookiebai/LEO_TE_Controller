"""Manual, bounded four-container IPv6 dataplane verification. No production Redis or host network."""
import argparse,json,subprocess,time,sys,uuid
from pathlib import Path
from unittest.mock import Mock
ctrl=Path(__file__).resolve().parents[1]
token=uuid.uuid4().hex[:6]
sys.path.insert(0,str(ctrl))
from python_bgp_gateway import sr_policy_sender as sender
from deployment.scale1200 import control_isis as control
from deployment.scale1200.isis_state import up_interfaces
sys.path.insert(0,str(ctrl/'deployment/scale1200'))
from deployment.scale1200 import fib_admission as fib
names={f"Satellite_{i:08x}":f"bxr-ipv6-verify-{token}-{i}" for i in (1,2,3)}
names["GroundStation_00000004"]=f"bxr-ipv6-verify-{token}-4"
nodes=list(names)
nets=[]
owned=[]
def cmd(*argv,timeout=20,check=True,input=None):
 p=subprocess.run(argv,text=True,input=input,capture_output=True,timeout=timeout)
 if p.returncode and check: raise RuntimeError(f"{argv}: {p.stderr} {p.stdout}")
 return p.stdout.strip()
def dx(node,*argv,**kwargs):
 return cmd('docker','exec',names[node],*argv,**kwargs)
def wait(predicate,seconds):
 end=time.monotonic()+seconds;last=None
 while time.monotonic()<end:
  try:
   if predicate():return
  except RuntimeError as exc:last=exc
  time.sleep(1)
 raise RuntimeError(f"Timed out waiting for test convergence: {last}")
def main(ordinary=False):
 for i in range(1,5 if ordinary else 4):
  net=f"bxr-ipv6-verify-{token}-link-{i}"
  cmd('docker','network','create','--internal','--ipv4=false','--ipv6','--subnet',f'fd99:{token[:4]}:{i}::/64',net)
  nets.append(net)
 for i,n in enumerate(nodes,1):
  role='satellite-router' if i<=3 else 'ground-station'
  first=nets[min(i-1,2)]
  cmd('docker','run','-d','--name',names[n],'--hostname',n.split('_')[1],'--privileged','--network',first,'--memory','256m','--cpus','0.5','--pids-limit','128',f'realssd/{role}:'+('isis-ipv6-staged-20261207' if i<=3 and not ordinary else 'isis-ipv6-20261207'))
  owned.append(names[n])
  if i in (2,3):cmd('docker','network','connect',nets[i-2],names[n])
 if ordinary:
  for n in (nodes[0],nodes[2]):cmd('docker','network','connect',nets[3],names[n])
 time.sleep(3)
 configs={node:{'instance_id':node.split('_')[1],'link_infos':{},'end_infos':{}} for node in nodes}
 ifaces={}
 edges=list(zip(nodes,nodes[1:]))
 if ordinary:edges.append((nodes[0],nodes[2]))
 for i,(a,b) in enumerate(edges,1):
  for n,peer,host in [(a,b,1),(b,a,2)]:
   rows=json.loads(dx(n,'ip','-j','-6','addr','show','scope','global'))
   iface=next(row['ifname'] for row in rows if any(v.get('local','').startswith(f'fd99:{token[:4]}:{i}:') for v in row['addr_info']))
   configs[n]['link_infos'][iface]={'IPV6':f'fd10:{i}::'+str(host)+'/64'}
   configs[n]['end_infos'][iface]={'instance_id':peer.split('_')[1],'type':peer.split('_')[0]}
   ifaces[n,peer]=iface
 for node,cfg in configs.items():
  dx(node,'mkdir','-p','/share/topo')
  cmd('docker','exec','-i',names[node],'sh','-c',f"cat > /share/topo/{cfg['instance_id']}",input=json.dumps(cfg))
 def ack():
  for n in nodes[:3]:
   f=dx(n,'cat','/share/isis-ready/'+configs[n]['instance_id']+'.json',check=False)
   if not f:return False
   a=json.loads(f)
   if not a['passive'] or len(a['networks'])!=sum(v['type']=='Satellite' for v in configs[n]['end_infos'].values()):return False
  return True
 def full():
  return all(up_interfaces(dx(n,'vtysh','-c','show isis neighbor'))=={k for k,v in configs[n]['end_infos'].items() if v['type']=='Satellite'} for n in nodes[:3])
 if not ordinary:
  wait(ack,45)
  print("PASS: agent IPv6 address configuration and passive readiness",flush=True)
  rows={n:{'instance_id':configs[n]['instance_id'],'interfaces':[k for k,v in configs[n]['end_infos'].items() if v['type']=='Satellite']} for n in nodes[:3]}
  for n,row in rows.items():
   assert control.readback_ok(row,False,dx(n,'vtysh','-c','show running-config'))
   assert not up_interfaces(dx(n,'vtysh','-c','show isis neighbor'))
   cmd('docker','exec','-i',names[n],'sh','-c','cat > /tmp/isis-test.cfg',input=control.batch_for(row,False))
   dx(n,'vtysh','-d','isisd','-f','/tmp/isis-test.cfg')
   assert control.readback_ok(row,False,dx(n,'vtysh','-c','show running-config'))
  for n in nodes[:3]:
   cmd('docker','exec','-i',names[n],'sh','-c','cat > /tmp/fib-hold.cfg',input='\n'.join(fib.commands({},True))+'\n')
   dx(n,'vtysh','-d','zebra','-f','/tmp/fib-hold.cfg')
   config=dx(n,'vtysh','-d','zebra','-c','show running-config')
   assert 'ipv6 protocol isis route-map OPENSN_STARTUP_HOLD' in config
  for n,row in rows.items():
   dx(n,'touch','/share/isis-active')
   cmd('docker','exec','-i',names[n],'sh','-c','cat > /tmp/isis-test.cfg',input=control.batch_for(row,True))
   dx(n,'vtysh','-d','isisd','-f','/tmp/isis-test.cfg')
   assert control.readback_ok(row,True,dx(n,'vtysh','-c','show running-config'))
  wait(full,60)
  assert 'fd10:3::/64' not in dx(nodes[0],'ip','-6','route','show')
  print('PASS: IPv6 FIB admission holds IS-IS Level-2 routes while adjacencies converge',flush=True)
  for n in nodes[:3]:
   cmd('docker','exec','-i',names[n],'sh','-c','cat > /tmp/fib-release.cfg',input='\n'.join(fib.commands({},False))+'\n')
   dx(n,'vtysh','-d','zebra','-f','/tmp/fib-release.cfg')
 else:
  wait(full,60)
  for n in nodes[:3]:
   row={'instance_id':configs[n]['instance_id'],'interfaces':[k for k,v in configs[n]['end_infos'].items() if v['type']=='Satellite']}
   assert control.readback_ok(row,True,dx(n,'vtysh','-c','show running-config'))
  print('PASS: regular satellite image starts and converges without staging controller',flush=True)
 expected={f'fd10:{i}::/64' for i in range(1,5 if ordinary else 4)}
 def ready():
  return all(expected.issubset({r.get('dst') for r in json.loads(dx(n,'ip','-j','-6','route','show'))}) for n in nodes[:3])
 wait(ready,60)
 for n in nodes[:3]:
  print(n,dx(n,'vtysh','-c','show isis neighbor'),flush=True)
  print(dx(n,'ip','-6','route','show'),flush=True)
 print('PASS: IS-IS Level-2 route convergence (all expected prefixes on every satellite)',flush=True)
 for n in nodes[:3]:
  assert not dx(n,'ip','-4','route','show','proto','isis')
  processes=dx(n,'ps','-e','-o','comm=')
  assert 'isisd' in processes.splitlines() and not {'ospfd','ospf6d'}.intersection(processes.splitlines())
 print('PASS: isisd only, no IS-IS IPv4 routes',flush=True)
 print(dx(nodes[0],'ping','-6','-c','2','-W','2','fd10:3::2'),flush=True)
 print('PASS: ground station IPv6 default route + multi-hop reachability',flush=True)
 if ordinary:
  # Exercise the same connected and kernel redistribution used by the
  # 16-source workload, without creating thousands of flows.
  a,c,g=nodes[0],nodes[2],nodes[3]
  dx(a,'ip','link','add','accsmoke','type','dummy')
  dx(a,'ip','link','set','accsmoke','up')
  dx(a,'ip','-6','addr','replace','fd30:1::1/64','dev','accsmoke','nodad')
  dx(g,'ip','-6','addr','replace','fd31::1/128','dev','lo','nodad')
  dx(c,'ip','-6','route','replace','fd31::1/128','via','fd10:3::2','dev',ifaces[c,g])
  dx(c,'vtysh','-d','isisd','-c','configure terminal',
     '-c','ipv6 prefix-list OPENSN_GROUND seq 10 permit fd31::/16 le 128',
     '-c','route-map OPENSN_GROUND permit 10','-c','match ipv6 address prefix-list OPENSN_GROUND',
     '-c','exit','-c','router isis OPENSN','-c','redistribute ipv6 kernel level-2 route-map OPENSN_GROUND','-c','end')
  wait(lambda:'fd31::1' in dx(a,'ip','-6','route','show','proto','isis') and 'fd30:1::/64' in dx(c,'ip','-6','route','show','proto','isis'),60)
  print(dx(a,'ping','-6','-c','2','-W','2','fd31::1'),flush=True)
  print('PASS: 16-source access prefix and ground /128 IS-IS redistribution',flush=True)
  route=dx(a,'ip','-6','route','get','fd10:3::1')
  assert 'dev '+ifaces[a,c] in route,route
  print('PASS: baseline chooses direct A-C link; TE will choose A-B-C',flush=True)
 # Baseline is normal IPv6 forwarding, before installing a SRH.
 assert 'encap seg6' not in dx(nodes[0],'ip','-6','route','get','fd10:3::1')
 # Run the production sender on isolated namespaces with an in-memory Redis stand-in only.
 def execute(n,c):
  p=subprocess.run(['docker','exec',names[n],'sh','-c',c],capture_output=True,text=True,timeout=20)
  if p.returncode:
   print('FAILED COMMAND:',c, p.stderr,p.stdout,flush=True)
   print(dx(n,'ip','-6','route','show'),flush=True)
   print(dx(n,'ip','-6','route','get','fd10:3::1',check=False),flush=True)
   print(dx(n,'ip','-6','route','get','fd00:0:3::1',check=False),flush=True)
  return p.returncode==0,p.stdout if p.returncode==0 else p.stderr
 sender.execute_command_in_container=execute
 sender._topology_iface_cache=ifaces
 sender.r=Mock()
 sender.r.hget.return_value='fd10:3::1'
 # Deliver both identity and business address via actual SRv6 policy.
 assert sender.send_sr_policy_to_kernel({'flow_id':'smoke','src':nodes[0],'dst':nodes[2],'path':nodes[:3]})
 print(dx(nodes[0],'ip','-6','route','get','fd10:3::1'),flush=True)
 capture=subprocess.Popen(['docker','exec',names[nodes[1]],'timeout','12','tcpdump','-l','-nn','-vv','-i',ifaces[nodes[1],nodes[0]],'-c','2','ip6 and ip6[6] == 43'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
 try:
  time.sleep(0.5)
  print(dx(nodes[0],'ping','-6','-c','3','-W','2','fd10:3::1'),flush=True)
  captured,err=capture.communicate(timeout=15)
  if capture.returncode:raise RuntimeError(err)
  print(captured,flush=True)
  assert 'RT6' in captured or 'routing' in captured.lower() or 'segleft' in captured.lower()
  assert 'fd10:3::1' in captured
  print('PASS: captured SRH and inner IPv6 destination',flush=True)
 finally:
  if capture.poll() is None:capture.terminate();capture.wait()
 print('PASS: IPv6-over-SRv6 route installed and IPv6 business ping',flush=True)
 # Native UDP and TCP probes over the installed IPv6 SR policy.
 for n in (nodes[0],nodes[2]):
  cmd('docker','cp',str(ctrl/'udp_flow_probe.py'),names[n]+':/tmp/udp_flow_probe.py')
 for protocol,port in [('udp',5201),('tcp',5202)]:
  start=str(time.time()+2)
  # See actual CLI help for option values.
  server=subprocess.Popen(['docker','exec',names[nodes[2]],'python3','/tmp/udp_flow_probe.py','server','--transport',protocol,'--port',str(port),'--duration','3','--start-at',start,'--output','/tmp/recv.json'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
  try:
   out=dx(nodes[0],'python3','/tmp/udp_flow_probe.py','client','--transport',protocol,'--destination','fd10:3::1','--port',str(port),'--source-port','0','--rate-kbps','800','--payload-bytes','1000','--duration','3','--start-at',start,'--output','/tmp/send.json',timeout=15)
   _,err=server.communicate(timeout=15)
   if server.returncode:raise RuntimeError(err)
   sent=json.loads(dx(nodes[0],'cat','/tmp/send.json'))
   recv=json.loads(dx(nodes[2],'cat','/tmp/recv.json'))
   print(protocol,sent,recv,flush=True)
   assert recv['total_bytes']>0
   print('PASS: IPv6-over-SRv6 native '+protocol,flush=True)
  finally:
   if server.poll() is None:server.terminate();server.wait()
 for protocol,port in [('udp',5203),('tcp',5204)]:
  server=subprocess.Popen(['docker','exec',names[nodes[2]],'iperf3','-6','-s','-1','-B','fd10:3::1','-p',str(port)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
  try:
   time.sleep(0.5)
   args=['iperf3','-6','-c','fd10:3::1','-p',str(port),'-t','2','-b','800K','-J']
   if protocol=='udp':args+=['-u','-l','1000']
   else:args+=['-M','1200']
   report=json.loads(dx(nodes[0],*args,timeout=25))
   assert not report.get('error'),report.get('error')
   server.communicate(timeout=10)
   if server.returncode:raise RuntimeError('iperf3 server failed')
   print('PASS: IPv6-over-SRv6 iperf3 '+protocol,report['end'].get('sum_received',report['end'].get('sum')),flush=True)
  finally:
   if server.poll() is None:server.terminate();server.wait()
parser=argparse.ArgumentParser()
parser.add_argument("--ordinary",action="store_true",help="Use regular images with a triangle and access-prefix test")
args=parser.parse_args()
try:main(args.ordinary)
except BaseException:
 for container in owned:print('NODE LOG',container,cmd('docker','logs','--tail','20',container,check=False),flush=True)
 raise
finally:
 for container in owned:cmd('docker','rm','-f',container,check=False)
 for net in nets:cmd('docker','network','rm',net,check=False)
