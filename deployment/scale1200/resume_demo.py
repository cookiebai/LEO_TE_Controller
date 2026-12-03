"""Continue only node startup in the existing owned demo; never recreate topology."""
import fcntl,json,traceback
import deploy as d

def run():
 assert d.DEMO,'Only progressive demos can resume'
 d.guard()
 rows=d.containers()
 assert rows,'No owned containers; refusing to create a new deployment'
 cli=d.EmulatorOperator('127.0.0.1',8080,async_pool_size=2)
 nodes=cli.get_node_map();assert len(nodes)==1
 node_index=next(iter(nodes));models=cli.get_instance_map(node_index);links=cli.get_link_map(node_index)
 assert len(models)==1202 and len(links)==d.EXPECTED_LINKS
 assert {r['Names'].split('_',1)[1] for r in rows}<={i.instance_id for i in models.values()},'Topology ownership mismatch'
 ordered=sorted(models.values(),key=lambda i:(i.type=='Satellite',int(i.extra.get('OrbitIndex','0')),int(i.extra.get('SatelliteIndex','0'))))
 d.state('demo_resuming_existing_topology',created=len(rows),running=sum(r['State']=='running' for r in rows))
 d.demo_runtime.start_available(d.ROOT,d.guard,d.state,d.containers,d.lab.api,cli,node_index,ordered,links)

if __name__=='__main__':
 with (d.LAB/'runtime/experiment.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  try:run()
  except BaseException as exc:
   if not (d.ROOT/'ABORT').exists():d.demo_runtime.hold(d.ROOT,d.guard,'Resume failed: '+repr(exc))
   traceback.print_exc();raise
