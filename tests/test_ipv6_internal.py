"""Regression checks for the IPv6-only business plane."""
import importlib.util
import ipaddress
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from deployment.scale1200.control_isis import batch_for, net_for, readback_ok
from deployment.scale1200.isis_state import up_interfaces
from python_bgp_gateway import sr_policy_sender as sender

class IPv6InternalTests(unittest.TestCase):
    def test_allocator_unique_1200_topology_and_restarts(self):
        source = Path(__file__).resolve().parents[2] / 'OpenSN-Library/TopoConfigurators/Standard/address_allocator.py'
        spec = importlib.util.spec_from_file_location('address_allocator', source)
        allocator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(allocator)
        prefixes = set()
        for _ in range(2382):
            a, b = map(ipaddress.IPv6Interface, allocator.alloc_ipv6())
            self.assertEqual(a.network, b.network)
            self.assertEqual(int(b.ip) - int(a.ip), 1)
            self.assertNotIn(a.network, prefixes)
            prefixes.add(a.network)
        spec.loader.exec_module(allocator)
        allocator.reserve_ipv6(str(b))
        self.assertNotIn(ipaddress.IPv6Interface(allocator.alloc_ipv6()[0]).network, prefixes)

    def test_batch_keeps_interface_passive_until_activation(self):
        row = {'instance_id':'1234abcd','interfaces': ['1234abcd', '5678abcd']}
        passive, active = batch_for(row, False), batch_for(row, True)
        self.assertIn('router isis OPENSN', active)
        self.assertIn('fd10::/16', active)
        self.assertIn('redistribute ipv6 connected level-2 route-map OPENSN_CONNECTED', active)
        self.assertEqual(passive.count(' no ipv6 router isis OPENSN'), 2)
        self.assertEqual(active.count(' ipv6 router isis OPENSN'), 2)

    def test_unique_net_for_all_1200_satellites(self):
        ids = [net_for(f"{i:08x}") for i in range(1200)]
        self.assertEqual(len(set(ids)), 1200)
        self.assertEqual(ids[0], "49.0001.0001.0000.0000.00")
        self.assertEqual(net_for("aabbccdd"), "49.0001.0001.aabb.ccdd.00")
        with self.assertRaises(ValueError):
            net_for("bad-id")

    def test_neighbor_summary_requires_correct_domain_level_and_state(self):
        output = """Area OPENSN:
  System Id           Interface   L  State        Holdtime SNPA
 00000002            eth0        2  Up            29       2020.2020.2020
 00000003            eth1        2  Initializing  15       2020.2020.2020
 00000004            eth2        1  Up            29       2020.2020.2020
Area OTHER:
 00000005            eth3        2  Up            29       2020.2020.2020
"""
        self.assertEqual(up_interfaces(output), {"eth0"})
        self.assertEqual(up_interfaces("Invalid system id json"), set())

    def test_readback_rejects_wrong_level_or_hidden_active_interface(self):
        row = {"instance_id":"00000001", "interfaces":["eth0"]}
        correct = batch_for(row, True).replace(" no isis passive\n","")
        self.assertTrue(readback_ok(row, True, correct))
        self.assertFalse(readback_ok(row, False, correct))
        self.assertFalse(readback_ok(row, True, correct.replace("is-type level-2-only","is-type level-1")))
        self.assertFalse(readback_ok(row, True, correct + "\ninterface eth1\n ipv6 router isis OPENSN\nexit\n"))
        self.assertFalse(readback_ok(row,True,correct.replace("fd30::/16","fd01::/16")))

    def test_stale_cached_destination_rejected(self):
        with patch.object(sender, 'r', Mock()), patch.object(sender, 'get_node_business_ips', return_value=['fd10:1::2']), patch.object(sender, 'get_route_src_ip', return_value=''):
            sender.r.hget.return_value = '10.0.0.2'
            self.assertEqual(sender.get_policy_dest_ipv6({'flow_id':'test','dst':'Satellite_00000001'}), 'fd10:1::2')
            sender.r.hget.return_value = 'fd10:2::2'
            self.assertEqual(sender.get_policy_dest_ipv6({'flow_id':'test','dst':'Satellite_00000001'}), 'fd10:1::2')

if __name__ == '__main__':
    unittest.main()
