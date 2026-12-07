import unittest
from integration.topo_sniffer_integrate import reconstruct_topology, compare_and_select


class TestIndependentTopology(unittest.TestCase):
    def setUp(self):
        self.samples={}
        for i,iface in ((1,'eth1'),(2,'eth2')):
            node=f'L010{i}'
            self.samples[node]={'node':node,'timestamp':100,'local_topology':{
                'node':node,'loopback':f'fc00:1:{i}::1','interfaces':[{
                    'interface':iface,'address':f'fc00:1:1:2::{i}','prefix':'fc00:1:1:2::/64','carrier':'up'}]}}

    def test_two_live_endpoints(self):
        topo=reconstruct_topology(self.samples,now=100)
        self.assertEqual(topo['directed_link_count'],2)
        self.assertEqual(topo['links'][0]['local_iface'],'eth1')
        self.assertEqual(topo['links'][1]['local_iface'],'eth2')
        selected, report=compare_and_select(None,topo)
        self.assertEqual(selected['source'],'node-interface-reports')

    def test_cross_check_preserves_primary_metrics(self):
        topo=reconstruct_topology(self.samples,now=100)
        primary=dict(topo,source='frr-isis-lsdb',checks_passed=True,
                     links=[dict(e,igp_metric=10) for e in topo['links']])
        selected, report=compare_and_select(primary,topo)
        self.assertEqual(report['matching_links'],2)
        self.assertEqual(selected['source'],'frr-isis-lsdb')
        self.assertEqual(selected['links'][0]['igp_metric'],10)

    def test_missing_or_stale_peer_not_inferred(self):
        self.samples['L0102']['timestamp']=90
        self.assertEqual(reconstruct_topology(self.samples,now=100)['directed_link_count'],0)

    def test_three_endpoints_not_inferred(self):
        self.samples['L0103']={'node':'L0103','timestamp':100,'local_topology':{
            'node':'L0103','loopback':'fc00:1:3::1','interfaces':[{
                'interface':'eth4','address':'fc00:1:1:2::3','prefix':'fc00:1:1:2::/64','carrier':'up'}]}}
        self.assertEqual(reconstruct_topology(self.samples,now=100)['directed_link_count'],0)


if __name__ == '__main__':
    unittest.main()
