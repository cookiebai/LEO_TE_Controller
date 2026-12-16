import json
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT=Path(__file__).resolve().parents[1]


class TestTrafficModes(unittest.TestCase):
    def test_six_modes_on_same_demands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'demands.json').write_text(json.dumps([
                {'id':'a','src':'L0101','dst':'L0102','class':'class_2_embb','demand':100},
                {'id':'b','src':'L0101','dst':'L0103','class':'class_2_embb','demand':100}]))
            (root/'nodes.json').write_text(json.dumps({'L0101':'fc00:1:1::1','L0102':'fc00:1:2::1','L0103':'fc00:1:3::1'}))
            for flags in ([],['-u'],['-t'],['-native'],['-native','-u'],['-native','-t']):
                with self.subTest(flags=flags):
                    args=['sh',str(ROOT/'run_integrate.sh'),'traffic','--node','L0101','--demands',str(root/'demands.json'),
                          '--node-map',str(root/'nodes.json'),'--duration','1','--dry-run',*flags]
                    plan=json.loads(subprocess.check_output(args,text=True))
                    expected_tool='probe' if '-native' in flags else 'iperf3'
                    expected=['udp','udp'] if '-u' in flags else ['tcp','tcp'] if '-t' in flags else ['udp','tcp']
                    self.assertEqual([(j['tool'],j['cmd'][j['cmd'].index('--transport')+1]) for j in plan['jobs']],
                                     [(expected_tool,p) for p in expected])


if __name__=='__main__':
    unittest.main()
