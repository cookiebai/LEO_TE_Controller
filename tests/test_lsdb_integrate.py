import json
import unittest
from pathlib import Path

from integration.lsdb_integrate import parse_lsdb


class TestLSDBIntegrate(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / 'integration/fixtures/node66-level1.json'
        self.raw = json.loads(path.read_text())
        self.lsps = self.raw['areas'][0]['levels'][0]['lsps']

    def test_real_level1_snapshot(self):
        result = parse_lsdb(self.raw, expected_nodes=2, expected_links=2)
        self.assertTrue(result['complete'])
        self.assertEqual(result['local_node'], 'L0101')
        self.assertEqual({(e['src'], e['dst']) for e in result['links']},
                         {('L0101', 'L0102'), ('L0102', 'L0101')})
        self.assertEqual(result['nodes'][0]['loopback'], 'fc00:1:1::1')

    def test_no_invented_reverse_adjacency(self):
        self.lsps[0].pop('extReach')
        result = parse_lsdb(self.raw, expected_nodes=2, expected_links=2)
        self.assertEqual(result['directed_link_count'], 1)
        self.assertFalse(result['connected'])
        self.assertFalse(result['complete'])

    def test_expired_lsp(self):
        self.lsps[1]['holdtime'] = 0
        result = parse_lsdb(self.raw, expected_nodes=2)
        self.assertEqual(result['node_count'], 1)
        self.assertFalse(result['checks_passed'])

    def test_fragmented_lsp(self):
        extra = dict(self.lsps[0], lsp={'id': self.lsps[0]['lsp']['id'][:-2]+'01'}, ipv6Reach=[])
        self.lsps[0].pop('extReach')
        self.lsps.append(extra)
        result = parse_lsdb(self.raw, expected_nodes=2, expected_links=2)
        self.assertTrue(result['complete'])

    def test_no_level2_selection(self):
        with self.assertRaises(ValueError):
            parse_lsdb(self.raw, level=2)


if __name__ == '__main__':
    unittest.main()
