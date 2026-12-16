import json
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1]/'throughput/bin/throughput_summary.py'


class TestMissingThroughput(unittest.TestCase):
    def test_missing_flow_is_zero_without_aborting_other_flows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); evidence=root/'evidence'; evidence.mkdir()
            demands=[{'id':'measured','demand':4000}, {'id':'missing','demand':4000,
                       'rx_result':str(root/'not-present.json')}]
            (root/'demands.json').write_text(json.dumps(demands))
            for flow,role in [('measured','rx'),('measured','tx'),('missing','tx')]:
                record={'format':'leo-throughput-sample-v1','run_id':'test','flow_id':flow,
                        'measurement_role':role,'measurement_type':'udp-probe-payload',
                        'windows':[{'start':100+i,'end':101+i,'seconds':1,'bytes':500000,'mbps':4} for i in range(3)]}
                (evidence/f'{flow}.{role}.json').write_text(json.dumps(record))
            out=root/'summary.json'
            subprocess.run(['python3','-B',str(SCRIPT),'--demands',str(root/'demands.json'),
                            '--evidence-dir',str(evidence),'--duration','3','--output',str(out)],check=True,capture_output=True)
            result=json.loads(out.read_text())
            self.assertEqual(result['R_mbps'],4)
            self.assertEqual(result['intervals_mbps'],[4,4,4])
            self.assertEqual(result['flows']['missing']['received_intervals_mbps'],[0,0,0])
            self.assertTrue(result['flows']['missing']['rx_missing'])
            self.assertEqual(result['receive_coverage']['missing_flows'],['missing'])
            self.assertEqual(result['offered_validation']['status'],'passed')

    def test_all_missing_with_known_demands_does_not_invent_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); (root/'d.json').write_text(json.dumps([{'id':'missing','demand':4000}]))
            out=root/'summary.json'
            subprocess.run(['python3','-B',str(SCRIPT),'--demands',str(root/'d.json'),
                            '--duration','2','--output',str(out)],check=True,capture_output=True)
            result=json.loads(out.read_text())
            self.assertEqual(result['R_mbps'],0)
            self.assertEqual(result['receive_coverage']['status'],'missing')
            self.assertIsNone(result['windows'][0]['reference_start'])


if __name__=='__main__':
    unittest.main()
