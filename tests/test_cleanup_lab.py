import copy,json,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from scripts import cleanup_lab,lab


def node(iid,status='running',source=None):
 return {'Id':'id-'+iid,'Name':'/Satellite_'+iid,'State':{'Status':status},'Config':{'Labels':{}},'Mounts':[{'Destination':'/share','Source':source or str(lab.LAB/'runtime/example/share')}]}

class CleanupSafetyTests(unittest.TestCase):
 def test_current_only_preserves_old_exited(self):
  a=node('11111111');old=node('22222222','exited')
  self.assertEqual(cleanup_lab.select_nodes([a,old],{'11111111'}),[a])
  self.assertEqual(cleanup_lab.select_nodes([a,old],{'11111111'},True),[a,old])
 def test_history_flag_never_selects_another_running_topology(self):
  a=node('11111111');other=node('22222222')
  self.assertEqual(cleanup_lab.select_nodes([a,other],{'11111111'},True),[a])
 def test_foreign_mount_and_label_rejected(self):
  with self.assertRaisesRegex(RuntimeError,'其他目录'):
   cleanup_lab.select_nodes([node('11111111',source='/another-project/share')],{'11111111'},True)
  row=node('11111111');row['Config']['Labels']['opensn.lab']='/another-project'
  with self.assertRaisesRegex(RuntimeError,'归属标签'):
   cleanup_lab.select_nodes([row],{'11111111'},True)
 def test_changed_identity_stops_before_any_command(self):
  plan={'nodes':[node('11111111')],'services':[],'bridges':[],'instances':[{'instance_id':'11111111'}],'include_exited':False}
  changed=copy.deepcopy(plan);changed['nodes'][0]['Id']='replacement'
  with patch.object(cleanup_lab,'build_plan',return_value=changed),patch.object(lab,'command') as run:
   with self.assertRaisesRegex(RuntimeError,'范围已变化'):cleanup_lab.apply(plan)
   run.assert_not_called()
 def test_backup_failure_prevents_removal(self):
  plan={'nodes':[node('11111111')],'services':[],'bridges':[],'instances':[{'instance_id':'11111111'}],'include_exited':False}
  with tempfile.TemporaryDirectory() as d,patch.object(lab,'RUNTIME',Path(d)),patch.object(cleanup_lab,'build_plan',return_value=plan),patch.object(lab,'redis_client',side_effect=RuntimeError('backup unavailable')),patch.object(lab,'command') as run:
   with self.assertRaisesRegex(RuntimeError,'backup unavailable'):cleanup_lab.apply(plan)
   run.assert_not_called()
 def test_archive_precedes_selected_removal(self):
  from scripts import fixed_neighbors
  class Redis:
   def __init__(self,**kw):pass
   def scan_iter(self):return []
  plan={'nodes':[node('11111111')],'services':[],'bridges':[],'instances':[{'instance_id':'11111111'}],'include_exited':False}
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);removed=[]
   def run(argv,**kw):
    if argv[:3]==['docker','rm','-f']:
     archive=next(root.glob('cleanup-*'));self.assertTrue((archive/'plan.json').exists());self.assertTrue((archive/'redis.json').exists());removed.append(argv[-1]);return ''
    if argv[:2]==['docker','ps']:return ''
    if argv[:2]==['ip','-j']:return '[]'
    raise AssertionError(argv)
   with patch.object(lab,'RUNTIME',root),patch.object(cleanup_lab,'build_plan',return_value=plan),patch.object(lab,'redis_client',return_value=Redis()),patch.object(fixed_neighbors,'ACTIVE',root/'inactive'),patch.object(lab,'command',side_effect=run):
    cleanup_lab.apply(plan)
   self.assertEqual(removed,['id-11111111'])
 def test_default_cli_is_preview(self):
  with tempfile.TemporaryDirectory() as d,patch.object(lab,'RUNTIME',Path(d)/'runtime'),patch.object(lab,'LAB',Path(d)),patch.object(sys,'argv',['lab.sh','clean']),patch.object(cleanup_lab,'build_plan',return_value={}),patch.object(cleanup_lab,'summary',return_value={'mode':'preview'}),patch.object(cleanup_lab,'apply') as apply:
   lab.main();apply.assert_not_called()

if __name__=='__main__':unittest.main()
