import networkx as nx
import unittest
import json
from unittest.mock import Mock
from pathlib import Path
from python_te_solver.sid_compression import SIDCompressor, forwarding_steps
from python_te_solver.lyapunov_solver import LyapunovSolver


class TestSIDCompression(unittest.TestCase):
    def test_more_than_16_physical_hops_encodes_one_segment(self):
        g=nx.DiGraph()
        path=[str(i) for i in range(21)]
        for a,b in zip(path,path[1:]):
            g.add_edge(a,b,delay=1,capacity=16,queue=0)
        solver=LyapunovSolver(Path(__file__).resolve().parents[1]/'config/controller.yaml')
        result=solver.solve_lyapunov_mcf(g,[{'id':'test','src':path[0],'dst':path[-1],
                                          'class':'class_2_embb','demand':1000}])['test'][0]
        self.assertEqual(result['path'],path)
        self.assertEqual(result['segment_nodes'],[path[-1]])
        self.assertEqual(len(forwarding_steps(path,result['segment_nodes'])),20)

    def test_equal_cost_alternative_not_silently_used(self):
        g=nx.DiGraph([('A','B'),('B','D'),('A','C'),('C','D')])
        self.assertEqual(SIDCompressor(g).compress(['A','B','D']),['B','D'])

    def test_direct_shortcut_does_not_change_selected_detour(self):
        g=nx.DiGraph([('A','B'),('B','C'),('C','D'),('A','D')])
        segments=SIDCompressor(g).compress(['A','B','C','D'])
        self.assertGreater(len(segments),1)
        self.assertEqual(forwarding_steps(['A','B','C','D'],segments)[-1],('C','D','D'))

    def test_reuse_only_live_applied_path(self):
        solver=LyapunovSolver(Path(__file__).resolve().parents[1]/'config/controller.yaml')
        solver.r=Mock();solver._replace_queued_policy=Mock()
        solver.r.hget.return_value=json.dumps({'path':['A','B','C']})
        graph=nx.DiGraph([('A','B'),('B','C')]);flow={'id':'old','src':'A','dst':'C'}
        self.assertEqual(solver.recover_previous_policies(graph,[flow],set()),1)
        self.assertEqual(solver._replace_queued_policy.call_args.args[0]['segment_nodes'],['C'])
        graph.remove_edge('B','C')
        self.assertEqual(solver.recover_previous_policies(graph,[flow],set()),0)

    def test_unchanged_but_unapplied_policy_is_retried(self):
        solver=LyapunovSolver(Path(__file__).resolve().parents[1]/'config/controller.yaml')
        solver.r=Mock();solver._replace_queued_policy=Mock()
        policy={'flow_id':'f','src':'A','dst':'C','path':['A','B','C'],'segment_nodes':['C']}
        signature=solver._policy_signature(policy)
        solver.r.hget.side_effect=[signature,None,signature,json.dumps(policy)]
        self.assertTrue(solver._publish_policy_if_changed(policy))
        self.assertFalse(solver._publish_policy_if_changed(policy))
        solver._replace_queued_policy.assert_called_once_with(policy)


if __name__=='__main__':
    unittest.main()
