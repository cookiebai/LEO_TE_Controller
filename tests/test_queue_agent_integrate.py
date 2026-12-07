import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from integration.lsdb_integrate import parse_lsdb
from integration.queue_agent_integrate import configured_ports, counters, neighbor_ports, publish, sample


class TestQueueAgentIntegrate(unittest.TestCase):
    def test_configured_business_interfaces(self):
        text = ('interface lo\n ipv6 router isis SRv6\n!\n'
                'interface eth0\n ipv6 router isis SRv6\n!\n'
                'interface eth1\n ipv6 router isis SRv6\n!\n'
                'interface eth2\n ipv6 router isis SRv6\n!\n'
                'interface eth3\n description unused\n!\n')
        self.assertEqual(configured_ports(text), ['eth1', 'eth2'])

    def test_neighbor_uses_actual_interface(self):
        raw = json.loads((Path(__file__).resolve().parents[1] / 'integration/fixtures/node66-level1.json').read_text())
        topo = parse_lsdb(raw)
        other = next(n for n in topo['nodes'] if not n['own'])
        text = f'Area SRv6:\n {other["hostnames"][0]} eth7 1 Up 8 2020.2020.2020\n'
        self.assertEqual(neighbor_ports(topo, text), ('L0101', {'eth7':'L0102'}))

    def test_noqueue_not_a_zero_measurement(self):
        value = counters([dict(root=True, kind='noqueue', backlog=0)])
        self.assertFalse(value['measured'])
        self.assertIsNone(value['queue_bytes'])

    def test_parent_child_backlog_not_summed(self):
        value = counters([dict(root=True, kind='tbf', backlog=1200, drops=4, qlen=3),
                          dict(kind='netem', backlog=1200, drops=2, qlen=3)])
        self.assertEqual(value['queue_bytes'], 1200)
        self.assertEqual(value['drops_total'], 4)

    def test_publish_one_expiring_node_snapshot(self):
        client = Mock()
        report = {'node':'L0101','links':[{'queue_bytes':0}]}
        publish(report, client, 'leo:queue:', 1)
        key, value = client.set.call_args.args
        self.assertEqual(key, 'leo:queue:L0101')
        self.assertEqual(json.loads(value), report)
        self.assertEqual(client.set.call_args.kwargs['ex'], 5)

    @patch('integration.queue_agent_integrate.json_command')
    @patch('integration.queue_agent_integrate.tc_rows')
    def test_partial_sampling_uses_zero_only_for_missing_inputs(self, tc, ip):
        tc.return_value = [dict(dev='eth1', kind='tbf', root=True, backlog=1200, qlen=2, drops=0),
                           dict(dev='eth2', kind='noqueue', root=True, backlog=0)]
        ip.return_value = [dict(ifname=n, flags=['UP','LOWER_UP']) for n in ('eth1','eth2','eth3')]
        report = sample('L0101', {'eth1':'L0102','eth2':'L0111'}, expected_ports=['eth1','eth2','eth3'])
        self.assertEqual([r['queue_bytes'] for r in report['links']], [1200,0,0])
        self.assertEqual([r['raw_queue_bytes'] for r in report['links']], [1200,None,None])
        self.assertEqual(report['fallback_links'], 2)
        self.assertFalse(report['complete'])

    @patch('integration.queue_agent_integrate.json_command')
    @patch('integration.queue_agent_integrate.tc_rows', side_effect=OSError('tc unavailable'))
    def test_total_tc_failure_still_produces_snapshot(self, tc, ip):
        ip.return_value = [dict(ifname='eth1', flags=['UP','LOWER_UP'])]
        report = sample('L0101', {'eth1':'L0102'})
        self.assertEqual(report['links'][0]['queue_bytes'], 0)
        self.assertIsNone(report['links'][0]['raw_queue_bytes'])
        self.assertTrue(report['warnings'])

    @patch('integration.queue_agent_integrate.json_command')
    @patch('integration.queue_agent_integrate.tc_rows')
    def test_rate_based_score_matches_previous_drop_cost(self, tc, ip):
        ip.return_value = [dict(ifname='eth1',ifindex=12,flags=['UP','LOWER_UP'])]
        row = dict(dev='eth1',kind='tbf',root=True,handle='1:',backlog=1200,qlen=2,drops=50,packets=1000)
        tc.return_value = [row]
        previous = {}
        sample('L0101',{'eth1':'L0102'},previous)
        row.update(drops=60,packets=1490)
        result=sample('L0101',{'eth1':'L0102'},previous)['links'][0]
        self.assertEqual(result['qdisc_loss_rate'],0.02)
        self.assertEqual(result['loss_sample_packets'],500)
        self.assertEqual(result['queue_score_bytes'],1200+10*1500)


if __name__ == '__main__':
    unittest.main()
