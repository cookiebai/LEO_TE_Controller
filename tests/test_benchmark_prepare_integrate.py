import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from integration.benchmark_prepare_integrate import prepare


class TestPreparation(unittest.TestCase):
    def test_worker_detaches_and_returns_without_wait(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch('integration.benchmark_prepare_integrate.RUNTIME',Path(tmp)), \
                patch('integration.benchmark_prepare_integrate.local_node',return_value='L0102'), \
                patch('integration.benchmark_prepare_integrate.local_addresses',return_value={'fc00:1:2::1'}), \
                patch('integration.benchmark_prepare_integrate.subprocess.Popen') as spawn:
            spawn.return_value.pid=123
            r=prepare('fc00:1:1::1','r',6380,7200,'')
            self.assertEqual(r['status'],'WORKER_LAUNCHED')
            self.assertEqual(r['pid'],123)
            self.assertTrue(spawn.call_args.kwargs['start_new_session'])
            self.assertIn('--worker-only',spawn.call_args.args[0])
            spawn.return_value.wait.assert_not_called()
            with patch('integration.benchmark_prepare_integrate.owned_worker',return_value=True):
                self.assertEqual(prepare('fc00:1:1::1','r',6380,7200,''),r)
                spawn.assert_called_once()
