import json
import fcntl
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import calibrate, lab


class CalibrationRecordsTests(unittest.TestCase):
    def test_concurrent_calibration_is_rejected_before_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'controller'
            runtime = Path(directory) / 'runtime'
            runtime.mkdir()
            with (runtime / 'calibration.lock').open('a') as lock, \
                    patch.object(calibrate, 'ROOT', root), \
                    patch.object(calibrate, 'calibrate') as run:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(RuntimeError, '已有校准'):
                    calibrate.main()
                run.assert_not_called()

    def test_directory_is_taken_from_this_trial_log(self):
        path = calibrate.ROOT / 'results/runs/example'
        self.assertEqual(calibrate.run_directory(f'[time] 本次运行目录：{path}\n'), path)

    def test_failed_launch_does_not_reuse_latest(self):
        with self.assertRaisesRegex(RuntimeError, 'did not start'):
            calibrate.run_directory('错误：已经有实验或部署正在运行\n')

    def test_directory_outside_results_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'Unexpected'):
            calibrate.run_directory('本次运行目录：/tmp/unrelated\n')


class OwnershipTests(unittest.TestCase):
    def test_measurement_ignores_exited_foreign_history_but_strict_check_keeps_it(self):
        owned = {'Name': 'Satellite_11111111', 'Mounts': [
            {'Destination': '/share', 'Source': str(lab.LAB / 'runtime/current/share')}]}
        foreign = {'Name': 'Satellite_22222222', 'Mounts': [
            {'Destination': '/share', 'Source': '/another-lab/runtime/old/share'}]}
        rows = {r['Name']: r for r in [owned, foreign]}
        def names(include_exited=False):
            return list(rows) if include_exited else [owned['Name']]
        def inspect(argv):
            return json.dumps([rows[name] for name in argv[2:]])
        with patch.object(lab, 'nodes', side_effect=names), \
                patch.object(lab, 'command', side_effect=inspect), \
                patch.object(lab, 'has_container', return_value=False):
            lab.verify_ownership(include_exited=False)
            with self.assertRaisesRegex(RuntimeError, '其他目录'):
                lab.verify_ownership()

    def test_measurement_still_rejects_foreign_running_nodes(self):
        foreign = {'Name': 'Satellite_deadbeef', 'Mounts': [
            {'Destination': '/share', 'Source': '/another-lab/share'}]}
        with patch.object(lab, 'nodes', return_value=['Satellite_deadbeef']), \
                patch.object(lab, 'command', return_value=json.dumps([foreign])):
            with self.assertRaisesRegex(RuntimeError, '其他目录'):
                lab.verify_ownership(include_exited=False)

    def test_benchmark_entry_uses_running_ownership_scope(self):
        with tempfile.TemporaryDirectory() as d, \
                patch.object(lab, 'LAB', Path(d)), \
                patch.object(lab, 'RUNTIME', Path(d) / 'runtime'), \
                patch.object(sys, 'argv', ['lab.sh', 'benchmark', '--scale', '40x30', '--load', '72000']), \
                patch.object(lab, 'verify_ownership') as ownership, \
                patch.object(lab, 'complete_nodes', return_value=True), \
                patch.object(lab, 'verify_scale'), patch.object(lab, 'verify_web'), \
                patch.object(lab.os, 'execve') as execute:
            lab.main()
            ownership.assert_called_once_with(include_exited=False)
            execute.assert_called_once()

    def test_same_count_transposed_scale_is_rejected(self):
        data = [{'type': 'Satellite', 'extra': {'OrbitIndex': str(i), 'SatelliteIndex': str(j)}}
                for i in range(20) for j in range(25)]
        with patch.object(lab, 'api', return_value=data):
            lab.verify_scale('20x25')
            with self.assertRaisesRegex(RuntimeError, '不能混用'):
                lab.verify_scale('25x20')

    def test_missing_config_does_not_clean_deployment(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(lab, 'OPEN', Path(directory)), \
                patch.object(lab, 'rebuild_cleanup') as cleanup:
            with self.assertRaisesRegex(RuntimeError, '缺少'):
                lab.prepare('25x20', 500, rebuild=True)
            cleanup.assert_not_called()

    def test_generic_1200_rejected_before_any_mutation(self):
        with patch.object(Path, 'is_file', return_value=True), \
                patch.object(lab, 'rebuild_cleanup') as cleanup, \
                patch.object(lab, 'tune_scale_network') as tune, \
                patch.object(lab, 'verify_ownership') as ownership, \
                patch.object(lab, 'command') as command:
            for rebuild in (False, True):
                with self.assertRaisesRegex(RuntimeError, '普通prepare尚未接入1200'):
                    lab.prepare('40x30', 1200, rebuild=rebuild)
            cleanup.assert_not_called()
            tune.assert_not_called()
            ownership.assert_not_called()
            command.assert_not_called()

    def test_other_workspace_nodes_are_rejected(self):
        info = [{'Name': 'Satellite_deadbeef', 'Mounts': [
            {'Destination': '/share', 'Source': '/home/lenovo/another-lab/share'}]}]
        with patch.object(lab, 'nodes', return_value=['Satellite_deadbeef']), \
                patch.object(lab, 'command', return_value=json.dumps(info)):
            with self.assertRaisesRegex(RuntimeError, '其他目录'):
                lab.verify_ownership()

    def test_unlabelled_service_is_rejected(self):
        with patch.object(lab, 'nodes', return_value=[]), \
                patch.object(lab, 'has_container', return_value=True), \
                patch.object(lab, 'command', return_value='[{"Config":{"Labels":null}}]'):
            with self.assertRaisesRegex(RuntimeError, '归属标签'):
                lab.verify_ownership()


if __name__ == '__main__':
    unittest.main()
