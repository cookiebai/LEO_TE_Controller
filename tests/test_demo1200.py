import ast,importlib.util,json,sys,tempfile,unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch
from scripts import lab1200
from deployment.scale1200 import demo_runtime as demo, demo_progress

class DemoTests(unittest.TestCase):
 def test_soft_pressure_does_not_abort_or_freeze_and_can_resume(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);(p/'resource-admission.json').write_text(json.dumps({'mode':'progressive_demo','demo_soft_memory_gib':12}))
   def sample(mem):return {'time':1,'available_gib':14,'disk_free_gib':8,'parent':{'memory.current':str(mem*2**30)}}
   (p/'guard-latest.json').write_text(json.dumps(sample(13)))
   def recover(_):(p/'guard-latest.json').write_text(json.dumps(sample(9)))
   with patch.object(demo.time,'sleep',side_effect=recover):demo.checkpoint(p,lambda:None)
   self.assertFalse((p/'ABORT').exists());self.assertEqual(json.loads((p/'demo-state.json').read_text())['stage'],'resuming')
 def test_progress_uses_running_state_not_requested_start(self):
  result=demo_progress.collect([{'Names':'Satellite_a','State':'created'},{'Names':'Satellite_b','State':'running'},{'Names':'GroundStation_c','State':'exited'}])
  self.assertEqual(result['created'],3);self.assertEqual(result['running_satellites'],1);self.assertEqual(result['running_grounds'],0)
 def test_demo_snapshot_keeps_live_web_and_no_benchmark_worker(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'manual1200_demo';p.mkdir();binary=Path(d)/'new-binary';binary.write_bytes(b'demo-only-binary')
   with patch.object(lab1200,'verified_binary',return_value=binary):lab1200.snapshot(p,'demo',{'mode':'progressive_demo','demo_memory_max_gib':16,'demo_soft_memory_gib':12,'total_memory_gib':31})
   self.assertEqual((p/'NodeDaemon').read_bytes(),b'demo-only-binary')
   self.assertFalse((p/'demo_web.py').exists())
   guard=(p/'guard.py').read_text();deploy=(p/'deploy.py').read_text()
   self.assertIn('E_DEMO_HARD',guard);self.assertIn("disk_free_gib']<2",guard);self.assertNotIn('E_PROBE_BUDGET',guard)
   self.assertIn('demo_runtime.checkpoint(ROOT,guard)',deploy);self.assertNotIn('8081',deploy);self.assertIn('OPENSN_DEMO_PROGRESS_FILE',deploy)
   for f in p.glob('*.py'):ast.parse(f.read_text())
 def test_stall_keeps_waiting_until_manual_exit(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)
   def stop(_):raise KeyboardInterrupt()
   with patch.object(demo.time,'sleep',side_effect=stop):
    with self.assertRaises(KeyboardInterrupt):demo.hold(p,lambda:None,'batch did not start')
   self.assertEqual(json.loads((p/'demo-state.json').read_text())['stage'],'stalled');self.assertFalse((p/'ABORT').exists())
 def test_demo_denies_benchmark(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);(p/'resource-admission.json').write_text(json.dumps({'mode':'progressive_demo'}))
   with patch.object(lab1200,'current',return_value=p),patch.object(sys,'argv',['lab1200.sh','benchmark']):
    with self.assertRaisesRegex(lab1200.Failure,'E_DEMO_ONLY'):lab1200.main()
 def test_available_nodes_start_even_if_another_node_is_missing_or_fails(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);running=set();requests=[]
   ordered=[SimpleNamespace(instance_id=k) for k in ['missing','bad','good']]
   def rows():return [{'Names':'Satellite_'+k,'State':'running' if k in running else 'created'} for k in ['bad','good']]
   def api(_,payload):
    k=payload['instance_id'];requests.append(k)
    if k=='bad':raise RuntimeError('test node start failure')
    running.add(k)
   def sleep(seconds):
    if seconds==5:raise KeyboardInterrupt()
   with patch.object(demo.time,'sleep',side_effect=sleep):
    with self.assertRaises(KeyboardInterrupt):demo.start_available(p,lambda:None,lambda *a,**kw:None,rows,api,None,0,ordered,{})
   self.assertEqual(requests,['bad','good']);self.assertEqual(running,{'good'})
   self.assertIn('test node start failure',(p/'demo-node-errors.jsonl').read_text())
   self.assertFalse((p/'ABORT').exists())
 def test_dead_guard_requests_abort_instead_of_unprotected_hold(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)
   def broken():raise RuntimeError('guard stale')
   with self.assertRaisesRegex(RuntimeError,'guard stale'):demo.hold(p,broken,'keep nodes')
   self.assertIn('guard stale',(p/'ABORT').read_text())
 def test_demo_waives_historical_memory_but_preserves_initial_protection(self):
  def command(argv):
   if argv[:2]==['docker','ps']:return ''
   if argv[0]=='ss':return '100.75.217.62:40000'
   return 'local-image'
  sample={'cpu_model':'i9-13900K','status':'not_started_memory_admission_failed','available_memory_gib':24.5,'total_memory_gib':31}
  disk=SimpleNamespace(f_bavail=6*2**30,f_frsize=1)
  with patch.object(lab1200,'verified_binary'),patch.object(lab1200,'check',side_effect=lambda _:dict(sample)),patch.object(lab1200,'cmd',side_effect=command),patch.object(lab1200.os,'sched_getaffinity',return_value=set(range(32))),patch.object(lab1200.os,'statvfs',return_value=disk):
   result=lab1200.preflight(demo=True)
   self.assertTrue(result['passed'],result['errors']);self.assertTrue(result['historical_peak_admission_waived'])
   self.assertEqual(result['demo_memory_max_gib'],18);self.assertEqual(result['demo_soft_memory_gib'],14)
   self.assertEqual(result['demo_host_soft_gib'],8);self.assertEqual(result['demo_host_hard_gib'],6)
   sample['available_memory_gib']=10
   self.assertTrue(any('E_DEMO_HEADROOM' in e for e in lab1200.preflight(demo=True)['errors']))
 def test_lower_host_soft_line_keeps_a_two_gib_guard_margin(self):
  settings={'demo_soft_memory_gib':14,'demo_host_soft_gib':8}
  sample={'available_gib':9.5,'disk_free_gib':10,'parent':{'memory.current':str(11*2**30)}}
  self.assertEqual(demo.reasons(sample,settings),[])
  sample['available_gib']=7.9
  self.assertTrue(any('8GiB' in reason for reason in demo.reasons(sample,settings)))
 def test_demo_snapshot_applies_lower_host_hard_line_only_for_demo(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);binary=p/'fixture';binary.write_bytes(b'demo')
   with patch.object(lab1200,'verified_binary',return_value=binary):lab1200.snapshot(p,'t',{'mode':'progressive_demo','demo_memory_max_gib':18,'demo_host_hard_gib':6})
   self.assertIn("if row['available_gib']<6:",(p/'guard.py').read_text())
   self.assertIn('MemoryHigh=16G MemoryMax=18G',(p/'setup_host.sh').read_text())

if __name__=='__main__':unittest.main()
