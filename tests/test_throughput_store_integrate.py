import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from integration.throughput_store_integrate import collect


def sample(run='baseline', role='rx', mbps=4):
    return {'format':'leo-throughput-sample-v1','run_id':run,'flow_id':'flow1',
            'node':'L0101' if role=='tx' else 'L0102','measurement_role':role,
            'windows':[{'start':100,'end':101,'mbps':mbps}]}


class TestThroughputStore(unittest.TestCase):
    def test_separate_runs_and_deduplicate(self):
        client=Mock(); a=sample(); b=sample(role='tx')
        client.lrange.return_value=[json.dumps(v) for v in (a,a,b,sample('te'))]
        with tempfile.TemporaryDirectory() as temp:
            report=collect(client,'baseline',Path(temp)/'result')
            client.lrange.assert_called_once_with('leo:throughput:baseline:raw',0,-1)
            self.assertEqual(report['evidence_count'],2)
            self.assertEqual(report['status'],'PARTIAL')
            self.assertEqual(len(report['rejected']),1)
            self.assertEqual(len(list((Path(temp)/'result/evidence').glob('*.json'))),2)

    def test_conflicting_duplicate_excluded(self):
        client=Mock();client.lrange.return_value=[json.dumps(v) for v in (sample(),sample(mbps=3),sample(role='tx'))]
        with tempfile.TemporaryDirectory() as temp:
            report=collect(client,'baseline',Path(temp)/'result')
            self.assertEqual(report['rx_count'],0)
            self.assertEqual(report['tx_count'],1)
            self.assertEqual(report['conflicts'],[{'flow_id':'flow1','role':'rx'}])

    def test_empty_and_existing_directory(self):
        client=Mock();client.lrange.return_value=[]
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'result'
            self.assertEqual(collect(client,'te',path)['status'],'EMPTY')
            with self.assertRaises(FileExistsError):
                collect(client,'te',path)


if __name__=='__main__':
    unittest.main()
