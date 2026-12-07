import unittest
from unittest.mock import patch

from integration.workflow_integrate import controller_address, smoke_demands, wait_for_reports


class TestWorkflow(unittest.TestCase):
    def test_controller_id_to_ipv6(self):
        self.assertEqual(controller_address('l0305'),'fc00:3:5::1')
        self.assertEqual(controller_address('L6020'),'fc00:3c:14::1')
        self.assertEqual(controller_address('10.0.0.4'),'10.0.0.4')
        with self.assertRaises(ValueError):
            controller_address('127.0.0.1')

    def test_smoke_uses_live_edge(self):
        plan={'topology':{'links':[{'src':'L0305','dst':'L0306'}]}}
        self.assertEqual(smoke_demands(plan),[{'id':'workflow_test001','src':'L0305','dst':'L0306',
                                               'class':'class_2_embb','demand':4000}])
        self.assertEqual(smoke_demands({'topology':{'links':[]}}),[])

    @patch('integration.workflow_integrate.read_lsdb',side_effect=OSError('unavailable'))
    @patch('integration.lyapunov_solver_integrate.get_queues',return_value=({},[]))
    def test_no_lsdb_does_not_force_fixed_node_count(self, queues, lsdb):
        cfg={'topology':{},'queue':{'max_age_seconds':5}}
        self.assertEqual(wait_for_reports('redis://local',cfg,None,0),
                         {'reported_nodes':0,'expected_from_lsdb':0,'missing_nodes':[]})


if __name__=='__main__':
    unittest.main()
