import fcntl,json,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from scripts import cleanup_legacy_lab as c

class LegacyCleanupTests(unittest.TestCase):
 def fixture(self,root):
  work=root/'runtime/deployment-test';share=str(work/'runtime/share')
  service=lambda name:dict(Id=name+'-id',Name='/'+name,Config={'Labels':{'opensn.lab':str(root)},'WorkingDir':str(work)},HostConfig={'NetworkMode':'host'})
  node=dict(Id='node-id',Image='sha256:local-image',Name='/Satellite_aaaaaaaa',Config={'Labels':{}},HostConfig={'AutoRemove':False},Mounts=[{'Destination':'/share','Source':share}])
  return dict(project_root=str(root),share=share,nodes=[node],services=[service('opensn_node_daemon'),service('opensn_etcd')],instances=[{'instance_id':'aaaaaaaa','type':'Satellite','node_index':0}],links=[],bridges=['1234abcd'],archive=None)
 def test_foreign_service_and_wrong_share_are_rejected(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);plan=self.fixture(root)
   with self.assertRaisesRegex(RuntimeError,'服务不属于'):c.owned_service(plan['services'][0],root/'other')
   with self.assertRaisesRegex(RuntimeError,'共享目录'):c.owned_node(plan['nodes'][0],root,'/other/share')
   plan['nodes'][0]['Config']['Labels']={'opensn.trial':'manual1200_x'}
   with self.assertRaisesRegex(RuntimeError,'归属不符'):c.owned_node(plan['nodes'][0],root,plan['share'])
 def test_reject_link_with_foreign_endpoint(self):
  with self.assertRaisesRegex(RuntimeError,'链路身份'):
   c.validate_topology([{'type':'Satellite','instance_id':'aaaaaaaa'}],[{'link_id':'1234abcd','connect_instance':['aaaaaaaa','bbbbbbbb']}])
 def test_cli_refuses_cleanup_while_experiment_lock_is_held(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);(root/'runtime').mkdir();cwd=root/'LEO_TE_Controller';cwd.mkdir()
   with (root/'runtime/experiment.lock').open('a') as lock:
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    with patch.object(c.Path,'cwd',return_value=cwd),patch.object(sys,'argv',['cleanup','--apply']),patch.object(c,'build_plan',return_value={}),patch.object(c,'apply') as apply:
     with self.assertRaisesRegex(RuntimeError,'实验锁'):c.main()
     apply.assert_not_called()
 def test_build_selects_api_nodes_and_ignores_other_exited_history(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);plan=self.fixture(root);lookup={r['Name'].lstrip('/'):r for r in plan['nodes']+plan['services']};inspected=[]
   def inspect(names):inspected.extend(names);return [lookup[n] for n in names]
   def command(argv):return '\n'.join(list(lookup)+(['Satellite_cccccccc'] if '-a' in argv else []))
   with patch.object(c,'command',side_effect=command),patch.object(c,'inspect',side_effect=inspect),patch.object(c,'api',side_effect=lambda p:plan['instances'] if p=='instance/' else []),patch.object(c,'bridges',return_value=['1234abcd']),patch.object(c,'refresh'):
    result=c.build_plan(root)
   self.assertEqual([r['Id'] for r in result['nodes']],['node-id']);self.assertNotIn('Satellite_cccccccc',inspected)
 def test_failed_backup_stops_before_any_container_stop(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);plan=self.fixture(root);running={r['Name'].lstrip('/') for r in plan['nodes']+plan['services']}
   with patch.object(c,'refresh',return_value=(set(),running)),patch.object(c,'command',side_effect=RuntimeError('archive failed')) as command:
    with self.assertRaisesRegex(RuntimeError,'archive failed'):c.apply(plan,root)
   self.assertTrue(all(call.args[0][:2]!=['docker','stop'] for call in command.call_args_list));self.assertFalse((root/'runtime/cleanup-legacy-current.json').exists())
 def test_apply_stops_exact_ids_retains_nodes_and_checks_bridges(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);plan=self.fixture(root);running={r['Name'].lstrip('/') for r in plan['nodes']+plan['services']};calls=[]
   def command(argv,**kw):
    calls.append(argv)
    return '{"header":{},"kvs":[{"key":"YQ==","value":"Yg=="}]}' if argv[:2]==['docker','exec'] else ''
   with patch.object(c,'refresh',side_effect=[(set(),running),(set(),running),(set(),set())]),patch.object(c,'bridges',side_effect=[['1234abcd'],[]]),patch.object(c,'command',side_effect=command),patch.object(c.subprocess,'run'),patch.object(c.time,'sleep'):
    c.apply(plan,root)
   stopped=[argv[-1] for argv in calls if argv[:2]==['docker','stop']]
   self.assertEqual(stopped,['opensn_node_daemon-id','node-id','opensn_etcd-id'])
   self.assertFalse(any(argv[:2]==['docker','rm'] for argv in calls));self.assertFalse(any('prune' in argv for argv in calls))
   archive=Path(plan['archive']);self.assertTrue((archive/'etcd.json').exists())
   self.assertEqual(json.loads((archive/'verification.json').read_text())['remaining_running'],[])

if __name__=='__main__':unittest.main()
