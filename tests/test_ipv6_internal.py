"""Regression checks for the IPv6-only business plane."""
import importlib.util
import ipaddress
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from deployment.scale1200.control_ospf import batch_for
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
        row = {'interfaces': ['1234abcd', '5678abcd']}
        passive, active = batch_for(row, False), batch_for(row, True)
        self.assertIn('router ospf6', active)
        self.assertIn('fd10::/16', active)
        self.assertIn('redistribute connected route-map OPENSN_CONNECTED', active)
        self.assertEqual(passive.count(' ipv6 ospf6 passive'), 2)
        self.assertEqual(active.count(' no ipv6 ospf6 passive'), 2)

    def test_stale_cached_destination_rejected(self):
        with patch.object(sender, 'r', Mock()), patch.object(sender, 'get_node_business_ips', return_value=['fd10:1::2']), patch.object(sender, 'get_route_src_ip', return_value=''):
            sender.r.hget.return_value = '10.0.0.2'
            self.assertEqual(sender.get_policy_dest_ipv6({'flow_id':'test','dst':'Satellite_00000001'}), 'fd10:1::2')
            sender.r.hget.return_value = 'fd10:2::2'
            self.assertEqual(sender.get_policy_dest_ipv6({'flow_id':'test','dst':'Satellite_00000001'}), 'fd10:1::2')

if __name__ == '__main__':
    unittest.main()
