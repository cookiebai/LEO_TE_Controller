import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from integration.lyapunov_solver_integrate import fuse, validate_demands, get_queues, get_telemetry, read_optional_file, main
from integration.sr_policy_sender_integrate import publish


class TestSolverIntegrate(unittest.TestCase):
    def setUp(self):
        self.topology = {'nodes':[{'id':'A'}, {'id':'B'}],
                         'links':[{'src':'A','dst':'B','igp_metric':10}, {'src':'B','dst':'A','igp_metric':10}]}
        self.cfg = {'defaults':{'capacity_mbps':16,'delay_ms':10,'loss_rate':0},
                    'queue':{'max_age_seconds':5}, 'telemetry':{'max_age_seconds':15}, 'loss_penalty_ms':100}

    def test_long_physical_path_from_lsdb_to_policy_file(self):
        # A synthetic bidirectional line has exactly one route between endpoints.
        # Exercise the real LSDB parser, numerical solver and file exporter.
        count = 41
        path = [f'L01{i:02d}' for i in range(1, count+1)]
        lsps = []
        for i in range(1, count+1):
            lsps.append({
                'lsp': {'id': f'0000.0001.{i:04x}.00-00', 'ownLSP': i == 1},
                'holdtime': 1200,
                'ipv6Reach': [{'prefix': f'fc00:1:{i:x}::1/128'}],
                'extReach': [{'id': f'0000.0001.{j:04x}.00', 'metric': 10}
                             for j in (i-1, i+1) if 1 <= j <= count],
            })
        lsdb = {'areas': [{'area': {'name': 'SRv6'}, 'levels': [{'id': 1, 'lsps': lsps}]}]}
        demand = {'id': 'long', 'src': path[0], 'dst': path[-1], 'class': 'class_2_embb', 'demand': 1000}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for filename, document in [('lsdb.json', lsdb), ('demands.json', [demand]),
                                       ('queues.json', {}), ('metrics.json', {})]:
                (root/filename).write_text(json.dumps(document))
            argv = ['solver', '--lsdb-file', str(root/'lsdb.json'), '--demands-file', str(root/'demands.json'),
                    '--queues-file', str(root/'queues.json'), '--telemetry-file', str(root/'metrics.json'),
                    '--output', str(root/'plan.json')]
            with patch('sys.argv', argv):
                main()
            plan = json.loads((root/'plan.json').read_text())
            self.assertEqual(plan['status'], 'PLAN_READY')
            self.assertEqual(plan['routes']['long'][0]['path'], path)
            self.assertEqual(plan['routes']['long'][0]['segment_nodes'], path[1:])
            report = publish(plan, root/'path.cmd')
            self.assertEqual(report['status'], 'FILES_EXPORTED')
            policy = json.loads((root/'path.cmd/leo_te_long.json').read_text())
            self.assertEqual(policy, {'biz_id': 'leo_te_long', 'src': path[0], 'dst': path[-1],
                                      'mode': 'end', 'priority': 10, 'via': path[1:]})
            self.assertEqual(len(policy['via']), 40)

    def test_direction_and_loss_penalty(self):
        telemetry = {'timestamp':100, 'links':[{'src':'A','dst':'B','capacity_mbps':16,'delay_ms':2,'loss_rate':0.01}]}
        queues = {'A':{'node':'A','timestamp':100,'links':[{'src':'A','dst':'B','measured':True,'carrier':'up','queue_bytes':1200}]}}
        graph, rows = fuse(self.topology, telemetry, queues, self.cfg, now=100)
        self.assertEqual(graph['A']['B']['queue'],3200)  # 1200 bytes + 1 ms equivalent at 16 Mbps
        self.assertEqual(graph['A']['B']['queue_bytes'],1200)
        self.assertFalse(rows[0]['fallbacks'])
        self.assertEqual(graph['B']['A']['queue'],0)
        self.assertIn('queue_bytes', rows[1]['fallbacks'])

    def test_stale_data_and_invalid_loss_fall_back(self):
        telemetry = {'timestamp':100, 'links':[{'src':'A','dst':'B','capacity_mbps':0,'delay_ms':2,'loss_rate':5}]}
        queues = {'A':{'node':'A','timestamp':90,'links':[{'src':'A','dst':'B','measured':True,'carrier':'up','queue_bytes':1200}]}}
        graph, rows = fuse(self.topology, telemetry, queues, self.cfg, now=100)
        self.assertEqual(graph['A']['B']['capacity'],16)
        self.assertEqual(graph['A']['B']['loss_rate'],0)
        self.assertEqual(graph['A']['B']['queue'],0)
        self.assertEqual(rows[0]['fallbacks'],{'capacity_mbps':16,'loss_rate':0,'queue_bytes':0})

    def test_zero_default_does_not_replace_known_queue(self):
        self.cfg['loss_penalty_ms']=0
        queues={'A':{'node':'A','timestamp':100,'links':[{'src':'A','dst':'B','measured':True,'carrier':'up','queue_bytes':800}]}}
        graph, _ = fuse(self.topology, {}, queues, self.cfg, now=100)
        self.assertEqual(graph['A']['B']['queue'],800)
        self.assertEqual(graph['B']['A']['queue'],0)

    def test_empty_demand_template(self):
        graph, _ = fuse(self.topology, {}, {}, self.cfg, now=100)
        self.assertEqual(validate_demands([],graph,{}), ([],[]))

    def test_independent_interface_recovers_measured_queue(self):
        self.topology['links'][0]['local_iface']='eth1'
        queues={'A':{'node':'A','timestamp':100,'links':[{'src':'A','dst':None,'interface':'eth1',
                'measured':True,'carrier':'up','raw_queue_bytes':1200,'queue_bytes':0,'fallback_to_zero':True}]}}
        graph, _ = fuse(self.topology,{},queues,self.cfg,now=100)
        self.assertEqual(graph['A']['B']['queue_bytes'],1200)

    @patch('integration.lyapunov_solver_integrate.database', side_effect=ValueError('bad URL'))
    def test_invalid_redis_url_does_not_block(self, db):
        self.assertEqual(get_queues(self.topology, {'redis_prefix':'leo:queue:'}, 'invalid')[0], {})
        self.assertEqual(get_telemetry({'redis_key':'leo:link_metrics'}, 'invalid')[0], {})

    def test_missing_optional_input_file(self):
        data, warnings = read_optional_file('/nonexistent/leo-test.json',dict,{},'Telemetry')
        self.assertEqual(data,{})
        self.assertTrue(warnings)

    def test_rate_with_sample_count_preserves_old_penalty(self):
        telemetry = {'timestamp':100,'links':[{'src':'A','dst':'B','capacity_mbps':16,'delay_ms':2,
                                             'loss_rate':0.02,'loss_sample_packets':500}]}
        queues = {'A':{'node':'A','timestamp':100,'links':[{'src':'A','dst':'B','measured':True,'carrier':'up','queue_bytes':1200}]}}
        graph, rows = fuse(self.topology,telemetry,queues,self.cfg,now=100)
        self.assertEqual(graph['A']['B']['queue'],1200+10*1500)
        self.assertEqual(rows[0]['loss_penalty_source'],'telemetry-rate-window')

    def test_qdisc_rate_window_fallback(self):
        self.cfg['loss_penalty_ms']=0
        telemetry = {'timestamp':100,'links':[{'src':'A','dst':'B','loss_rate':0.03}]}
        queues={'A':{'node':'A','timestamp':100,'links':[{'src':'A','dst':'B','measured':True,'carrier':'up','queue_bytes':1200,
                                                       'qdisc_loss_rate':0.01,'loss_sample_packets':500}]}}
        graph, rows = fuse(self.topology,telemetry,queues,self.cfg,now=100)
        self.assertEqual(graph['A']['B']['queue'],1200+5*1500)
        self.assertEqual(rows[0]['loss_penalty_source'],'qdisc-rate-window')


if __name__ == '__main__':
    unittest.main()
