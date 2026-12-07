import ast,json,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from scripts import lab1200
from deployment.scale1200.measurement_profile import measurement_profile
from types import SimpleNamespace

class Protected1200Tests(unittest.TestCase):
 def test_iperf_mixed_protocol_is_available_at_prepare(self):
  with patch.object(lab1200,'prepare') as prepare,patch.object(sys,'argv',['lab1200.sh','prepare','--scale','60x20','--protocol','udp','--protocol','tcp']):
   self.assertEqual(lab1200.main(),0)
   prepare.assert_called_once_with(scale='60x20',protocols=['udp','tcp'])
  result=measurement_profile({'protocols':['udp','tcp']},'60x20',lab1200.ROOT,lab1200.LAB,Path('/trial'))
  self.assertEqual(result['protocols'],'udp tcp')
 def test_preflight_rejects_mixing_iperf_and_native_before_deployment(self):
  with patch.object(lab1200,'check',return_value={}),patch.object(lab1200,'cmd') as command:
   with self.assertRaisesRegex(lab1200.Failure,'不能混用'):lab1200.preflight(protocols=['udp','tcp-native'])
   command.assert_not_called()
 def test_legacy_measurement_profile_preserves_24_udp_72mbps_and_cpu_quota(self):
  for scale in ('40x30','60x20'):
   result=measurement_profile({},scale,lab1200.ROOT,lab1200.LAB,Path('/trial'))
   self.assertEqual(result['command'],[str(lab1200.ROOT/'lab.sh'),'benchmark','--scale',scale,'--load','72000','--cycles','3','--seconds','60'])
   self.assertEqual((result['quota'],result['protocols'],result['flows']),('200%','udp-native',24))
  alternate=measurement_profile({'workload':'sixteen'},'60x20',lab1200.ROOT,lab1200.LAB,Path('/trial'))
  self.assertEqual((alternate['flows'],alternate['seconds_per_phase'],alternate['quota']),(6784,30,'800%'))
 def test_memory_override_does_not_waive_ssh_or_other_container_checks(self):
  sample={'status':'not_started_memory_admission_failed','cpu_model':'i9-13900K','historical_trial_cgroup_peak_gib':42,'available_memory_gib':30,'total_memory_gib':62}
  def command(argv):
   if argv[:2]==['docker','ps']:return json.dumps({'Names':'opensn-iperf-source-zky'})
   if argv[0]=='ss':return ''
   return 'local-image'
  with patch.object(lab1200,'check',return_value=sample),patch.object(lab1200,'cmd',side_effect=command),patch.object(lab1200.os,'sched_getaffinity',return_value=set(range(32))),patch.object(lab1200.os,'statvfs',return_value=SimpleNamespace(f_bavail=30*2**30,f_frsize=1)):
   result=lab1200.preflight(allow_current_ram=True)
   self.assertFalse(result['passed']);self.assertNotIn('relax_net_guard',result)
   self.assertTrue(any('E_SSH_PEER' in e for e in result['errors']))
   self.assertTrue(any('E_OLD_DEPLOYMENT' in e for e in result['errors']))
 def test_60x20_topology_and_trial_scale(self):
  parameters=lab1200.scale_parameters('60x20')
  self.assertEqual(parameters['expected_physical_links'],2382)
  config=lab1200.LAB/'OpenSN-Library/example/test_topologies/topology_config_60_20.json'
  lab1200.validate_scale_config(config,parameters)
  with self.assertRaises(ValueError):lab1200.validate_scale_config(config,lab1200.scale_parameters('40x30'))
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'manual1200_60x20';p.mkdir()
   lab1200.snapshot(p,'scale60',{'total_memory_gib':62,'scale':'60x20'})
   resources=json.loads((p/'resource-admission.json').read_text())
   self.assertEqual(resources['expected_physical_links'],2382)
   self.assertEqual(lab1200.stage_status(p)['scale'],'60x20')
   self.assertEqual(measurement_profile(resources,'60x20',lab1200.ROOT,lab1200.LAB,p)['command'][3],'60x20')
   self.assertIn('len(links)==EXPECTED_LINKS',(p/'deploy.py').read_text())
  with patch.object(lab1200,'preflight',return_value={'passed':True}) as check,patch.object(sys,'argv',['lab1200.sh','preflight','--scale','60x20']):
   self.assertEqual(lab1200.main(),0);check.assert_called_once_with(scale='60x20')
 def test_285k_layout_applies_to_all_trial_cpu_bindings(self):
  layout=lab1200.select_cpu_layout('Intel(R) Core(TM) Ultra 9 285K',range(24))
  self.assertEqual((layout['reserved'],layout['experiment']),('0-7','8-23'))
  with self.assertRaises(ValueError):lab1200.select_cpu_layout('285K',range(23))
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'manual1200_285k';p.mkdir()
   lab1200.snapshot(p,'test285k',{'total_memory_gib':62,'cpu_layout':layout})
   for name in ('deploy.py','cleanup.py','supervise.py','validate_and_measure.py','demo_progress.py','setup_host.sh'):
    source=(p/name).read_text()
    self.assertNotIn('16-31',source,name);self.assertNotIn('range(16,32)',source,name)
   self.assertIn('AllowedCPUs=8-23',(p/'setup_host.sh').read_text())
   self.assertIn('range(8,24)',(p/'deploy.py').read_text())
   self.assertIn('cpu(?:0|1|2|3|4|5|6|7) ',(p/'guard.py').read_text())
   (p/'guard-latest.json').write_text(json.dumps({'reserved_cpu_busy_fraction':0.1}))
   with patch.object(lab1200,'cmd') as command:lab1200.boot_helper(p,'test285k')
   bindings=[args[0][args[0].index('--cpuset-cpus')+1] for args,kwargs in command.call_args_list]
   self.assertEqual(bindings,['8-23','0-7','8-23'])
 def test_rejected_resources_never_start_helpers_or_jobs(self):
  with patch.object(lab1200,'preflight',return_value={'passed':False}),patch.object(lab1200,'boot_helper') as boot,patch.object(lab1200,'spawn') as spawn:
   with self.assertRaisesRegex(lab1200.Failure,'S0未通过'):lab1200.prepare()
   boot.assert_not_called();spawn.assert_not_called()
 def test_snapshot_uses_unique_labels_and_automatic_fib_gate(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'manual1200_test';p.mkdir();lab1200.snapshot(p,'testtoken',{'total_memory_gib':64})
   for f in p.glob('*.py'):ast.parse(f.read_text())
   deploy=(p/'deploy.py').read_text();self.assertIn("TRIAL='manual1200_test'",deploy);self.assertIn('bxr1200-testtoken.slice',deploy)
   control=(p/'control_ospf.py').read_text();self.assertIn('fib_admission.run(True)',control)
   self.assertNotIn('activation-pause.json',(p/'finish_admission.py').read_text())
   validator=(p/'validate_and_measure.py').read_text();self.assertLess(validator.index("while not (ROOT/'benchmark-requested')"),validator.index("state('benchmark_starting'"))
   self.assertIn('MemoryMax=56G',(p/'setup_host.sh').read_text())
 def test_probe_has_bounded_memory_cpu_and_early_guard(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'manual1200_probe';p.mkdir()
   lab1200.snapshot(p,'probe',{'total_memory_gib':31,'mode':'bounded_probe','probe_memory_max_gib':14})
   setup=(p/'setup_host.sh').read_text();guard=(p/'guard.py').read_text()
   self.assertIn('CPUQuota=800%',setup);self.assertIn('MemoryHigh=12G MemoryMax=14G',setup);self.assertIn('MemorySwapMax=0',setup)
   self.assertIn('E_PROBE_BUDGET',guard);self.assertIn('if bad>=1:',guard);self.assertIn("available_gib']<10",guard)
   ast.parse(guard)
 def test_probe_never_allows_benchmark_even_with_ready_markers(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)
   for name in ['all-node-fib-passed','fib-gate-released']:(p/name).touch()
   (p/'resource-admission.json').write_text(json.dumps({'mode':'bounded_probe'}))
   with patch.object(lab1200,'current',return_value=p),patch.object(sys,'argv',['lab1200.sh','benchmark']):
    with self.assertRaisesRegex(lab1200.Failure,'E_PROBE_ONLY'):lab1200.main()
   self.assertFalse((p/'benchmark-requested').exists())
 def test_abort_replaces_readonly_stop_marker(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);flag=p/'ABORT';flag.write_text('original guard reason');flag.chmod(0o444)
   lab1200.request_abort(p,'cleanup requested')
   self.assertEqual(flag.read_text(),'cleanup requested')
   self.assertEqual(list(p.glob('.abort-*')),[])
 def test_snapshot_uses_atomic_stop_requests_and_reports_supervisor_errors(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'manual1200_permission';p.mkdir();lab1200.snapshot(p,'permission',{'total_memory_gib':64})
   for name in ['guard.py','supervise.py','cleanup.py','finish_admission.py','validate_and_measure.py']:
    text=(p/name).read_text();self.assertNotIn("(ROOT/'ABORT').write_text(",text)
   self.assertIn('supervisor-error.json',(p/'supervise.py').read_text())
   ast.parse((p/'supervise.py').read_text())
 def test_status_does_not_reuse_global_latest(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);row=lab1200.stage_status(p)
   self.assertIsNone(row['measurement']);self.assertIsNone(row['quality']);self.assertFalse(row['ready'])
 def test_old_ready_marker_cannot_restart_ended_trial(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)
   for name in ['all-node-fib-passed','fib-gate-released','ABORT']:(p/name).touch()
   with patch.object(lab1200,'current',return_value=p),patch.object(sys,'argv',['lab1200.sh','benchmark']):
    with self.assertRaisesRegex(lab1200.Failure,'E_TRIAL_ENDED'):lab1200.main()
   self.assertFalse((p/'benchmark-requested').exists())
 def test_failure_source_preserved_in_status(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);(p/'admission-failed').write_text('missing neighbor at node-X')
   row=lab1200.stage_status(p);self.assertEqual(row['errors'][0]['source'],'admission-failed');self.assertIn('node-X',row['errors'][0]['detail'])
 def retry_fixture(self,p):
  for name in ['before-containers.json','supervise.py','cleanup.py','redis_archive.py','abort_request.py','guard-triggered.json']:(p/name).write_text('{}')
  (p/'supervisor-finished.json').write_text(json.dumps({'cleanup_returncode':1,'time':123}))
  (p/'cleanup.log').write_text('original connection failure')
 def test_cleanup_retry_preserves_old_evidence_and_uses_only_current_supervisor(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'manual1200_retry';p.mkdir();self.retry_fixture(p)
   def spawn(root,name,argv):
    self.assertEqual(root,p);self.assertEqual(argv[-1],p/'supervise.py');self.assertFalse((p/'supervisor-finished.json').exists())
    (p/'cleanup.log').write_text('retry complete')
    (p/'supervisor-finished.json').write_text(json.dumps({'cleanup_returncode':0}))
   with patch.object(lab1200,'cmd',side_effect=['','rtt:5.5/1']),patch.object(lab1200,'spawn',side_effect=spawn):
    self.assertEqual(lab1200.retry_cleanup(p),0)
   archives=list((p/'cleanup-attempts').iterdir());self.assertEqual(len(archives),1)
   self.assertEqual((archives[0]/'cleanup.log').read_text(),'original connection failure')
   self.assertEqual(json.loads((archives[0]/'supervisor-finished.json').read_text())['cleanup_returncode'],1)
 def test_cleanup_retry_unhealthy_ssh_starts_nothing_and_keeps_result(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);self.retry_fixture(p)
   with patch.object(lab1200,'cmd',side_effect=['','rtt:300/1']),patch.object(lab1200,'spawn') as spawn:
    with self.assertRaisesRegex(lab1200.Failure,'E_CLEANUP_CONNECTION'):lab1200.retry_cleanup(p)
    spawn.assert_not_called()
   self.assertFalse((p/'cleanup-attempts').exists());self.assertEqual(json.loads((p/'supervisor-finished.json').read_text())['cleanup_returncode'],1)
 def test_cleanup_retry_refuses_an_existing_helper(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);self.retry_fixture(p)
   with patch.object(lab1200,'cmd',return_value='bxr1200-cleanup-current'),patch.object(lab1200,'spawn') as spawn:
    with self.assertRaisesRegex(lab1200.Failure,'E_CLEANUP_RUNNING'):lab1200.retry_cleanup(p)
    spawn.assert_not_called()
 def test_default_clean_does_not_retry_a_failed_cleanup(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d);self.retry_fixture(p)
   with patch.object(lab1200,'current',return_value=p),patch.object(sys,'argv',['lab1200.sh','clean']),patch.object(lab1200,'spawn') as spawn:
    self.assertEqual(lab1200.main(),2);spawn.assert_not_called()

if __name__=='__main__':unittest.main()
