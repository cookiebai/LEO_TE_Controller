import unittest
from unittest.mock import patch
from integration.policy_apply_integrate import validate_policy, compressed_segments, assert_owned, dispatch, wait_worker
from integration.policy_transport_integrate import DeliveryError


class TestPolicyApply(unittest.TestCase):
    def test_restrict_to_current_demand_and_observed_edges(self):
        t={'demands':[{'id':'x','src':'L0101','dst':'L0103'}],
           'nodes':{'L0101':'fc00:1:1::1','L0102':'fc00:1:2::1','L0103':'fc00:1:3::1'}}
        p={'biz_id':'leo_te_x','src':'L0101','dst':'L0103','mode':'end','via':['L0102','L0103']}
        edges={('L0101','L0102'),('L0102','L0103')}
        self.assertEqual(validate_policy(p,t,edges),('L0101','L0103',['L0102','L0103']))
        with self.assertRaises(ValueError):
            validate_policy(dict(p,via=['L0103']),t,edges)
        with self.assertRaises(ValueError):
            validate_policy(dict(p,biz_id='leo_te_other'),t,edges)

    def test_long_physical_path_is_compressed_losslessly_not_truncated(self):
        path=[f'L01{i:02d}' for i in range(1,20)]
        links=[{'src':a,'dst':b,'igp_metric':10} for a,b in zip(path,path[1:])]
        topology={'source':'frr-isis-lsdb','checks_passed':True,'links':links}
        policy={'biz_id':'x','src':path[0],'via':path[1:]}
        self.assertEqual(compressed_segments({'topology':topology},[policy]),{'x':[path[-1]]})
        links[-1]['igp_metric']=20
        self.assertEqual(compressed_segments({'topology':topology},[policy]),{})

    @patch('integration.policy_apply_integrate.rules',return_value=[])
    @patch('integration.policy_apply_integrate.table_routes')
    def test_refuse_foreign_routes(self,table,rules):
        table.side_effect=[[{'dst':'fc00:1:2::1'}],[]]
        with self.assertRaises(ValueError):
            assert_owned({'rule':False,'address':'fc00:1:1::1','routes':{}},)

    def test_default_sends_controller_source_to_task1(self):
        node = 'L0101'
        address = 'fc00:1:1::1'
        policy = {'biz_id': 'leo_te_x', 'src': node, 'dst': 'L0102'}
        plan = {'controller_node': node, 'nodes': {node: address},
                'run_id': 'test', 'clock': {'end_at': 20}, 'demands': [policy]}
        module = 'integration.policy_apply_integrate'
        with (patch(module + '.read_exports', return_value=([policy], [])),
              patch(module + '.local_address', return_value=address),
              patch(module + '.apply_local') as install,
              patch(module + '.send_request') as send,
              patch(module + '.write_json')):
            calculation = {'topology': {}}
            send.return_value = {'installed': [policy['biz_id']], 'failed': []}
            result = dispatch(node, plan, calculation, {}, None, 1)
            request = send.call_args.args
            self.assertEqual(request[:3], (address, address, 'tcp'))
            self.assertEqual(request[3]['policies'], [policy])
            self.assertEqual((result['policy_owner'], result['status']), ('task1', 'INSTALLED'))

            send.side_effect = DeliveryError('No receipt', sent=True)
            result = dispatch(node, plan, calculation, {}, None, 1)
            self.assertEqual((result['sent'], result['installed']), (1, 0))
            self.assertEqual(result['status'], 'SENT_AWAITING_CONFIRMATION')
            install.assert_not_called()

    def test_ground_controller_sends_without_satellite_identity(self):
        address = 'fd01::1'
        policy = {'biz_id': 'leo_te_x', 'src': 'L0101', 'dst': 'L0102'}
        plan = {'controller_node': None, 'controller_address': address,
                'nodes': {'L0101': 'fc00:1:1::1'},
                'run_id': 'test', 'clock': {'end_at': 20}, 'demands': [policy]}
        module = 'integration.policy_apply_integrate'
        with (patch(module + '.read_exports', return_value=([policy], [])),
              patch(module + '.local_addresses', return_value={address}),
              patch(module + '.local_address') as satellite_address,
              patch(module + '.send_request', return_value={'installed': ['leo_te_x'], 'failed': []}) as send,
              patch(module + '.write_json')):
            result = dispatch(None, plan, {'topology': {}}, {}, None, 1)
        request = send.call_args.args
        self.assertEqual(request[:3], (address, 'fc00:1:1::1', 'tcp'))
        self.assertEqual(request[3]['sender'], address)
        self.assertEqual(result['status'], 'INSTALLED')
        satellite_address.assert_not_called()

    def test_fallback_listener_checks_ground_address(self):
        plan = {'controller_node': None, 'controller_address': 'fd01::1', 'run_id': 'test',
                'clock': {'end_at': 20}, 'demands': [{'src': 'L0101'}], 'policy_owner': 'task4'}
        module = 'integration.policy_apply_integrate'
        with (patch(module + '.local_address', return_value='fc00:1:1::1'),
              patch(module + '.serve') as serve,
              patch(module + '.write_json') as report,
              patch(module + '.time.monotonic', return_value=1),
              patch(module + '.subprocess.Popen') as process):
            wait_worker('L0101', plan, process.return_value, 1, 'fd01::1')
            self.assertEqual(serve.call_args.args[:4], ('L0101', 'fd01::1', 'fc00:1:1::1', 'fd01::1'))
            serve.reset_mock()
            wait_worker('L0101', plan, process.return_value, 1, 'fd01::2')
            serve.assert_not_called()
            self.assertIn('Ground controller address', report.call_args.args[1]['error'])
