import json
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from integration.benchmark_workflow_integrate import node_map, prepare_demands, local_node, wait_workers, wait_plan, ready_key
from integration.lsdb_integrate import parse_lsdb


class TestBenchmarkWorkflow(unittest.TestCase):
    def test_observed_loopbacks(self):
        raw = json.loads((Path(__file__).parents[1]/'integration/fixtures/node66-level1.json').read_text())
        topology = parse_lsdb(raw)
        topology['nodes'].append({'id':'L9999','loopback':'fc00:1:1::1'})
        self.assertEqual(node_map(topology), {'L0101':'fc00:1:1::1','L0102':'fc00:1:2::1'})

    def test_only_canonical_usable_demands(self):
        demand = {'id':'a','src':'L0101','dst':'L0102','class':'class_2_embb','demand':100,'rate_kbps':10000}
        accepted, skipped = prepare_demands([demand,dict(demand,id='b'),dict(demand,id='c',dst='L0201')],
                                            {'L0101':'fc00:1:1::1','L0102':'fc00:1:2::1'}, {'class_2_embb':{}})
        self.assertEqual(accepted,[{k:v for k,v in demand.items() if k!='rate_kbps'}])
        self.assertEqual(len(skipped),2)
        with self.assertRaises(ValueError):
            prepare_demands([dict(demand,demand=float('nan'))],{'L0101':'a','L0102':'b'},{'class_2_embb':{}})

    @patch('integration.benchmark_workflow_integrate.local_addresses',return_value={'fc00:3c:14::1','fe80::1','127.0.0.1'})
    @patch('integration.benchmark_workflow_integrate.Path.read_text',side_effect=FileNotFoundError)
    def test_identity_1200(self, read, addresses):
        self.assertEqual(local_node(),'L6020')

    def test_worker_registers_before_receiving_plan(self):
        client=Mock()
        client.get.return_value=json.dumps({'run_id':'r'})
        self.assertEqual(wait_plan(client,'plan',1,'L0102','r'),{'run_id':'r'})
        client.set.assert_called_once_with(ready_key('r','L0102'),'ready',ex=15)

    def test_ready_report_checks_all_nodes_and_business_endpoints(self):
        client=Mock()
        client.mget.return_value=['ready',None]
        report=wait_workers(client,'r',{'L0101':'a','L0102':'b','L0103':'c'},
                            [{'src':'L0101','dst':'L0103'}],'L0101',0)
        self.assertEqual(report['ready_workers'],['L0102'])
        self.assertEqual(report['missing_prepared_workers'],['L0103'])
        self.assertEqual(report['missing_business_workers'],['L0103'])
