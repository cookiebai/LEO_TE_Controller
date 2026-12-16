import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import redis

from integration.queue_db_integrate import automatic_bind, local_queue_url, make_url, start, stop


class TestQueueDB(unittest.TestCase):
    @patch('integration.queue_db_integrate.subprocess.run')
    def test_automatic_bind_uses_configured_loopback(self, run):
        rows=[{'addr_info':[{'family':'inet6','local':'::1','prefixlen':128},
                            {'family':'inet6','local':'fc00:3:5::1','prefixlen':128}]}]
        run.return_value=subprocess.CompletedProcess([],0,json.dumps(rows),'')
        self.assertEqual(automatic_bind(),'fc00:3:5::1')

    def test_ipv6_url_uses_brackets_and_escaped_password(self):
        url=make_url('fc00:3:5::1',6380,'a:b@c')
        options=redis.Redis.from_url(url).connection_pool.connection_kwargs
        self.assertEqual(options['host'],'fc00:3:5::1')
        self.assertEqual(options['port'],6380)
        self.assertEqual(options['password'],'a:b@c')

    def test_passwordless_url_uses_no_auth(self):
        self.assertEqual(make_url('fc00:3:5::1',6380),'redis://[fc00:3:5::1]:6380/0')
        self.assertEqual(make_url('127.0.0.1',6380,''),'redis://127.0.0.1:6380/0')
        self.assertNotIn('password',redis.Redis.from_url(make_url('127.0.0.1',6380)).connection_pool.connection_kwargs)

    @patch('integration.queue_db_integrate.port_open',return_value=True)
    @patch('integration.queue_db_integrate.subprocess.run')
    def test_occupied_port_is_not_reused(self, run, port):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError,'already in use'):
                start(temp,'127.0.0.1')
            run.assert_not_called()

    def test_wildcard_bind_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError,'specific local'):
                start(temp,'0.0.0.0')

    def test_shared_password_must_be_valid(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError,'Shared queue password'):
                start(temp,'127.0.0.1',queue_password='too-short')

    @patch('integration.queue_db_integrate.owned_running',return_value=True)
    @patch('integration.queue_db_integrate.enable_throughput_access')
    def test_running_custom_port_is_idempotent(self, upgrade, running):
        with tempfile.TemporaryDirectory() as temp:
            state={'bind':'fc00:3:5::1','port':6381,'run_id':'owned','local_url':'redis://example'}
            (Path(temp)/'connection.json').write_text(json.dumps(state))
            self.assertEqual(start(temp),state)
            upgrade.assert_called_once_with(state)
            self.assertEqual(local_queue_url(temp),'redis://example')

    @patch('integration.queue_db_integrate.owned_running',return_value=False)
    @patch('integration.queue_db_integrate.admin_client')
    def test_stop_never_touches_unowned_redis(self, client, running):
        with tempfile.TemporaryDirectory() as temp:
            self.assertFalse(stop(temp))
            client.assert_not_called()


if __name__ == '__main__':
    unittest.main()
