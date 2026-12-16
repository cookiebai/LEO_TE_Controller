import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from integration.feeder_lsdb_integrate import discover_peer, read_feeder_topology


class TestFeederLSDB(unittest.TestCase):
    def test_reads_live_route_gateway_and_scope(self):
        reply = Mock(stdout=json.dumps([{'gateway': 'fe80::2', 'dev': 'feeder0'}]))
        with patch('integration.feeder_lsdb_integrate.subprocess.run', return_value=reply) as lookup:
            peer = discover_peer('fd01::1', {'probe': 'fc00:1:1::99', 'interface': 'feeder0'})
        self.assertEqual(peer, ('fe80::2', 'feeder0'))
        self.assertEqual(lookup.call_args.args[0], [
            'ip', '-j', '-6', 'route', 'get', 'fc00:1:1::99', 'from', 'fd01::1', 'oif', 'feeder0'])

    def test_access_manager_file_is_reread(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'peer'
            config = {'peer_file': str(path), 'interface': 'feeder0'}
            path.write_text('fe80::2%feeder0\n')
            self.assertEqual(discover_peer('fd01::1', config), ('fe80::2', 'feeder0'))
            path.write_text('fe80::3\n')
            self.assertEqual(discover_peer('fd01::1', config), ('fe80::3', 'feeder0'))

    def test_retries_failed_read_and_discards_snapshot_from_old_satellite(self):
        old = ('fe80::2', 'feeder0')
        new = ('fe80::3', 'feeder0')
        audit = {}
        module = 'integration.feeder_lsdb_integrate'
        with (patch(module + '.discover_peer', side_effect=[old, old, new, new, new]),
              patch(module + '.request_snapshot', side_effect=[TimeoutError('handover'), 'old', 'new']) as fetch,
              patch(module + '.parse_lsdb', side_effect=[{'local_node': 'L0101'}, {'local_node': 'L0102'}]),
              patch(module + '.time.sleep')):
            result = read_feeder_topology('fd01::1', {}, {}, audit)
        self.assertEqual(result['local_node'], 'L0102')
        self.assertEqual([call.args[1] for call in fetch.call_args_list], [old, old, new])
        self.assertEqual((audit['status'], audit['attempts'], audit['peer']), ('READ', 3, new[0]))

    @patch('integration.feeder_lsdb_integrate.time.sleep')
    @patch('integration.feeder_lsdb_integrate.discover_peer', side_effect=ValueError('no feeder route'))
    def test_retries_are_bounded(self, discover, sleep):
        audit = {}
        with self.assertRaises(ValueError):
            read_feeder_topology('fd01::1', {}, {}, audit)
        self.assertEqual(discover.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(audit['status'], 'UNAVAILABLE')
