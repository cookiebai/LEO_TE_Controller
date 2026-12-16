import ipaddress
import unittest
from integration.network_fallback_integrate import get_ports, link_address, loopback, frr_config, local_identity


class TestNetworkFallback(unittest.TestCase):
    def test_task1_addresses(self):
        self.assertEqual(link_address('L0305','L0306'),'fc00:3:5:6::1/64')
        self.assertEqual(link_address('L0306','L0305'),'fc00:3:5:6::2/64')
        self.assertEqual(link_address('L0311','L0301'),'fc00:3:b:1::1/64')
        self.assertEqual(link_address('L0301','L0311'),'fc00:3:b:1::2/64')
        self.assertEqual(link_address('L0305','L0405'),'fc00:9000:2:5::1/64')
        self.assertEqual(link_address('L0405','L0305'),'fc00:9000:2:5::2/64')

    def test_metadata_real_ports_and_spare(self):
        cfg={'ports':{'aa':{'eth':'eth1','linkid':['L0101L0102']},
                      'bb':{'eth':'eth5','linkid':[]},
                      'cc':{'eth':'eth4','linkid':['L0101L0201']}}}
        src,ports,warnings=get_ports('L0101',cfg,[{'ifname':'sat1','address':'aa'},
                                     {'ifname':'eth5','address':'bb'}],6,11,False)
        self.assertEqual(src,'cfg-linkid')
        self.assertEqual(set(ports),{'sat1'})
        self.assertEqual(ports['sat1']['peer'],'L0102')
        self.assertTrue(warnings)

    def test_1200_grid_and_no_fixed_node_count(self):
        self.assertEqual(loopback('L6020'),'fc00:3c:14::1/128')
        interfaces=[{'ifname':i} for i in ('eth1','eth2','eth3')]
        _,ports,warnings=get_ports('L6020',{},interfaces,60,20,False)
        self.assertEqual(ports['eth1']['peer'],'L6001')
        self.assertEqual(ports['eth3']['peer'],'L5920')
        self.assertFalse(warnings)

    def test_unusual_pair_deterministic(self):
        a=ipaddress.IPv6Interface(link_address('L0105','L6020'))
        b=ipaddress.IPv6Interface(link_address('L6020','L0105'))
        self.assertEqual(a.network,b.network)
        self.assertNotEqual(a.ip,b.ip)

    def test_generated_frr_config(self):
        conf=frr_config('L0305',{'eth1':{'address':'fc00:3:5:6::1/64'}})
        self.assertIn('net 49.0001.0000.0003.0005.00',conf)
        self.assertIn('interface eth1',conf)
        self.assertNotIn('interface eth2',conf)

    def test_conflicting_node_identity_refused(self):
        rows=[{'ifname':'lo','addr_info':[{'family':'inet6','local':'fc00:1:2::1','prefixlen':128}]}]
        with self.assertRaises(ValueError):
            local_identity({'name':'L0101'},rows)
