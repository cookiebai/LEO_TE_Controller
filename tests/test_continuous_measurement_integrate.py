import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from integration.throughput_store_integrate import sync_run, mark_te

ROOT=Path(__file__).resolve().parents[1]/'throughput/bin'


class TestContinuousMeasurement(unittest.TestCase):
    def test_mark_only_after_baseline_and_within_cap(self):
        client=Mock();client.time.return_value=(100,0);client.set.return_value=True
        clock=sync_run(client,'r1',50,5,10,10,10)
        metadata={};metadata['leo:throughput:r1:clock']=json.dumps(clock)
        client.get.side_effect=metadata.get
        client.time.return_value=(124,0)
        with self.assertRaises(ValueError):mark_te(client,'r1',3)
        client.time.return_value=(130,200000)
        te=mark_te(client,'r1',3)
        self.assertEqual((te['start_at'],te['end_at']),(134,144))
        client.time.return_value=(160,0)
        with self.assertRaises(ValueError):mark_te(client,'r1',3)

    def test_two_windows_exclude_transition_and_allow_tcp_rate_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);ev=root/'evidence';ev.mkdir()
            (root/'demands.json').write_text(json.dumps([{'id':'tcp','demand':4000},{'id':'missing','demand':4000}]))
            plan={'run_id':'r1','clock':{'run_id':'r1','end_at':108,'phases':{'baseline_start_at':101,'baseline_end_at':103}},
                  'te_window':{'run_id':'r1','start_at':105,'end_at':107}}
            (root/'plan.json').write_text(json.dumps(plan))
            for role in ('tx','rx'):
                # Deliberately large transition values must never enter either mean.
                rates=[1,2,2,99,99,4,4,1]
                item={'format':'leo-throughput-sample-v1','run_id':'r1','flow_id':'tcp','measurement_role':role,
                      'measurement_type':'tcp-probe-payload','transport':'tcp',
                      'windows':[{'start':100+i,'end':101+i,'seconds':1,'mbps':rate,'bytes':int(rate*125000)} for i,rate in enumerate(rates)]}
                (ev/f'tcp.{role}.json').write_text(json.dumps(item))
            for name,value in [('baseline',2),('te',4)]:
                output=root/f'{name}.json'
                subprocess.run(['python3','-B',str(ROOT/'throughput_summary.py'),'--demands',str(root/'demands.json'),
                    '--evidence-dir',str(ev),'--phase-plan',str(root/'plan.json'),'--phase',name,'--output',str(output)],check=True,capture_output=True)
                summary=json.loads(output.read_text())
                self.assertEqual(summary['R_mbps'],value)
                self.assertEqual(summary['receive_coverage']['missing_flows'],['missing'])
            # Missing flow's TX remains unknown, but totals and improvement exist.
            output=root/'compare.json'
            subprocess.run(['python3','-B',str(ROOT/'throughput_compare.py'),'--baseline',str(root/'baseline.json'),
                    '--te',str(root/'te.json'),'--output',str(output)],capture_output=True)
            result=json.loads(output.read_text());self.assertEqual(result['improvement_percent'],100)
            self.assertTrue(result['checks']['same_continuous_run'])


if __name__=='__main__':
    unittest.main()
