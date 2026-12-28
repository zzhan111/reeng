"""The scheduled scripts: what goes wrong has to end up in their logs and exit codes, because they run without a
console."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import proactive_digest as digest


class ProactiveDigestTests(unittest.TestCase):
    def test_a_database_that_cannot_be_opened_is_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, 'proactive.log')
            with (
                mock.patch.object(digest, 'LOG_PATH', log),
                mock.patch.object(digest, 'CONFIG_JSON', os.path.join(tmp, 'none.json')),
                mock.patch.object(digest.ri, 'CONFIG_PATH', os.path.join(tmp, 'config.json')),
                mock.patch.object(digest.ri, 'db', side_effect=sqlite3.OperationalError('database is locked')),
            ):
                self.assertEqual(digest.main(['evening']), 1)
            with open(log, encoding='utf-8') as f:
                entry = json.loads(f.read().split(' ', 1)[1])
            self.assertEqual((entry['ok'], entry['error']), (False, 'database is locked'))

    def test_watcher_and_gateway_stop_when_the_database_is_missing(self) -> None:
        # A data directory without reeng.db (REENG_DATA pointing at the wrong place) must not look like a healthy
        # gateway or an idle watcher: both exit non-zero and say why in their logs, and no database appears.
        here = os.path.dirname(os.path.abspath(__file__))
        with tempfile.TemporaryDirectory() as data:
            with open(os.path.join(data, 'mcp_gateway.json'), 'w', encoding='utf-8') as f:
                json.dump({'mcp_token': 'a' * 64, 'port': 0}, f)
            env = {**os.environ, 'REENG_DATA': data}
            for script, log in (('proactive_meeting_watcher.py', 'proactive_watcher.log'),
                                ('mcp_gateway.py', 'mcp_gateway.log')):
                r = subprocess.run([sys.executable, os.path.join(here, script), '--once'], env=env,
                                   capture_output=True, text=True, timeout=60)
                self.assertNotEqual(r.returncode, 0, script)
                with open(os.path.join(data, 'logs', log), encoding='utf-8') as f:
                    last = json.loads(f.read().strip().splitlines()[-1].split(' ', 1)[1])
                self.assertFalse(last['ok'], script)
                self.assertIn('database not found', last['error'], script)
            self.assertFalse(os.path.exists(os.path.join(data, 'reeng.db')))


if __name__ == '__main__':
    unittest.main()
