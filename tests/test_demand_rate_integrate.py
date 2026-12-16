import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'throughput/lib'))
sys.path.insert(0,str(ROOT/'throughput/bin'))
from leo_throughput.endpoints import demand_rate_kbps
from throughput_summary import configured_mbps


class TestDemandRate(unittest.TestCase):
    def test_algorithm_demand_wins_in_both_tools(self):
        demand={'id':'a','src':'L0101','dst':'L0102','class':'class_2_embb',
                'demand':4000,'rate_kbps':5000,'rate_mbps':6}
        self.assertEqual(demand_rate_kbps(demand),4000)
        self.assertEqual(configured_mbps(demand),4)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'demands.json').write_text(json.dumps([demand]))
            (root/'nodes.json').write_text(json.dumps({'L0101':'fc00:1:1::1','L0102':'fc00:1:2::1'}))
            result=json.loads(subprocess.check_output(['sh',str(ROOT/'run_integrate.sh'),'traffic','--node','L0101',
                '--demands',str(root/'demands.json'),'--node-map',str(root/'nodes.json'),'--duration','1','--dry-run'],text=True))
            cmd=result['jobs'][0]['cmd']
            self.assertEqual(float(cmd[cmd.index('--rate-kbps')+1]),4000)

    def test_alias_only_is_not_a_controller_demand(self):
        with self.assertRaises(ValueError):demand_rate_kbps({'rate_kbps':4000})
        self.assertIsNone(configured_mbps({'rate_mbps':4}))


if __name__=='__main__':
    unittest.main()
