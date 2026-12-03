import json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from deployment.scale1200 import measurement_records as records
from scripts import lab1200

class MeasurementRecordsTests(unittest.TestCase):
 def setup_paths(self,d):
  controller=Path(d)/'controller';runs=controller/'results/runs';runs.mkdir(parents=True)
  trial=Path(d)/'manual1200_current';trial.mkdir()
  return controller,runs,trial
 def announce(self,trial,path):
  (trial/'benchmark.log').write_text('[2026-11-29 20:00:00] 本次运行目录：'+str(path)+'\n')
 def test_failed_start_does_not_reuse_latest_or_modify_historical_result(self):
  with tempfile.TemporaryDirectory() as d:
   controller,runs,trial=self.setup_paths(d);old=runs/'old';old.mkdir()
   result=old/'result.json';result.write_text('{"mean_improvement_percent":15.119}')
   (controller/'results/latest').symlink_to(old)
   before=records.existing_runs(controller)
   (trial/'benchmark.log').write_text('ERROR: foreign exited container\n')
   record=records.measurement_record(trial,controller,1,before)
   self.assertIsNone(record['result_directory']);self.assertTrue(record['result_binding_error'])
   self.assertEqual(result.read_text(),'{"mean_improvement_percent":15.119}')
 def test_new_logged_run_is_bound_to_current_trial(self):
  with tempfile.TemporaryDirectory() as d:
   controller,runs,trial=self.setup_paths(d);before=records.existing_runs(controller)
   new=runs/'fresh';new.mkdir();self.announce(trial,new)
   record=records.measurement_record(trial,controller,0,before)
   self.assertEqual(record['result_directory'],str(new));self.assertEqual(record['trial'],trial.name)
   self.assertIsNone(record['result_binding_error']);self.assertEqual(records.verified_record_directory(record,trial,controller),new)
 def test_preexisting_directory_is_rejected_even_if_printed_in_log(self):
  with tempfile.TemporaryDirectory() as d:
   controller,runs,trial=self.setup_paths(d);old=runs/'old';old.mkdir()
   before=records.existing_runs(controller);self.announce(trial,old)
   record=records.measurement_record(trial,controller,1,before)
   self.assertIsNone(record['result_directory']);self.assertIn('历史结果',record['result_binding_error'])
 def test_ambiguous_and_outside_paths_are_rejected(self):
  with tempfile.TemporaryDirectory() as d:
   controller,runs,trial=self.setup_paths(d);outside=Path(d)/'outside';outside.mkdir();self.announce(trial,outside)
   self.assertIsNone(records.measurement_record(trial,controller,0,set())['result_directory'])
   a=runs/'a';a.mkdir();b=runs/'b';b.mkdir()
   self.announce(trial,a)
   with (trial/'benchmark.log').open('a') as log:log.write('[time] 本次运行目录：'+str(b)+'\n')
   record=records.measurement_record(trial,controller,0,set())
   self.assertIsNone(record['result_directory']);self.assertIn('多个',record['result_binding_error'])
 def test_status_hides_old_failed_reference_without_rewriting_original(self):
  with tempfile.TemporaryDirectory() as d:
   controller,runs,trial=self.setup_paths(d);old=runs/'old';old.mkdir()
   (old/'result.json').write_text('{"status":"completed","mean_improvement_percent":15.119}')
   original=json.dumps({'returncode':1,'result_directory':str(old)})
   (trial/'measurement-result.json').write_text(original)
   (trial/'benchmark.log').write_text('ERROR: foreign exited container\n')
   with patch.object(lab1200,'ROOT',controller):status=lab1200.stage_status(trial)
   self.assertIsNone(status['quality']);self.assertIsNone(status['measurement']['result_directory'])
   self.assertEqual((trial/'measurement-result.json').read_text(),original)
 def test_failed_new_run_keeps_its_logs_but_does_not_claim_valid_quality(self):
  with tempfile.TemporaryDirectory() as d:
   controller,runs,trial=self.setup_paths(d);new=runs/'new';new.mkdir();self.announce(trial,new)
   (new/'result.json').write_text('{"status":"completed","phase_stable":true}')
   records.measurement_record(trial,controller,1,set())
   with patch.object(lab1200,'ROOT',controller):status=lab1200.stage_status(trial)
   self.assertIsNone(status['quality']);self.assertEqual(status['measurement']['result_directory'],str(new))
 def test_success_and_valid_legacy_log_keep_the_correct_quality(self):
  with tempfile.TemporaryDirectory() as d:
   controller,runs,trial=self.setup_paths(d);new=runs/'new';new.mkdir();self.announce(trial,new)
   (new/'result.json').write_text('{"status":"completed","mean_improvement_percent":15.12}')
   (trial/'measurement-result.json').write_text(json.dumps({'returncode':0,'result_directory':str(new)}))
   with patch.object(lab1200,'ROOT',controller):status=lab1200.stage_status(trial)
   self.assertEqual(status['quality']['mean_improvement_percent'],15.12)
 def test_record_with_another_trial_identity_is_rejected(self):
  with tempfile.TemporaryDirectory() as d:
   controller,runs,trial=self.setup_paths(d);new=runs/'new';new.mkdir();self.announce(trial,new)
   record={'trial':'another_trial','returncode':0,'result_directory':str(new)}
   self.assertIsNone(records.verified_record_directory(record,trial,controller))

if __name__=='__main__':unittest.main()
