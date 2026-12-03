import ast,json,tempfile,unittest
from pathlib import Path
from scripts import lab1200
from deployment.scale1200.memory_policy import formal_host_memory

class FormalMemoryPolicyTests(unittest.TestCase):
 def test_previous_eight_gib_crossing_can_continue(self):
  self.assertEqual(formal_host_memory(7.95),dict(warnings=[],reasons=[],critical=False))
 def test_six_to_four_gib_warns_without_requesting_abort(self):
  for available in [5.99,4.0]:
   result=formal_host_memory(available)
   self.assertTrue(result['warnings']);self.assertEqual(result['reasons'],[]);self.assertFalse(result['critical'])
  self.assertEqual(formal_host_memory(6)['warnings'],[])
 def test_four_to_two_gib_uses_sustained_guard_path(self):
  for available in [3.99,2.0]:
   result=formal_host_memory(available)
   self.assertEqual(result['reasons'],['host memory headroom below 4GiB']);self.assertFalse(result['critical'])
 def test_below_two_gib_requests_immediate_protection(self):
  result=formal_host_memory(1.99)
  self.assertTrue(result['critical']);self.assertTrue(any(r.startswith('E_MEMORY_CRITICAL:') for r in result['reasons']))
 def test_full_snapshot_wires_policy_but_keeps_other_limits(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'manual1200_memory';p.mkdir();lab1200.snapshot(p,'memory',{'total_memory_gib':62})
   guard=(p/'guard.py').read_text();ast.parse(guard)
   self.assertIn('from memory_policy import formal_host_memory',guard)
   self.assertIn("row['memory_warnings']=memory_policy['warnings']",guard)
   self.assertIn("if bad>=3 or any(r.startswith('E_MEMORY_CRITICAL:')",guard)
   self.assertIn("if row['disk_free_gib']<12",guard)
   self.assertIn('max(rtts)>250',guard);self.assertIn('trial cgroup OOM',guard)
   setup=(p/'setup_host.sh').read_text()
   self.assertIn('CPUQuota=1600%',setup);self.assertIn('MemoryHigh=46G MemoryMax=54G',setup);self.assertIn('MemorySwapMax=0',setup)
   self.assertTrue((p/'memory_policy.py').is_file())
 def test_warning_is_exposed_without_becoming_stage_failure(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);warnings=formal_host_memory(5.1)['warnings']
   (p/'guard-latest.json').write_text(json.dumps({'memory_warnings':warnings}))
   result=lab1200.stage_status(p)
   self.assertEqual(result['memory_warnings'],warnings);self.assertEqual(result['errors'],[])

if __name__=='__main__':unittest.main()
