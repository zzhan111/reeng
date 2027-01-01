"""memo_push.py hands Slack-named files to a remote shell: nothing from the file name may reach it unquoted, and the
browser download has to use the CDP port that was configured."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ['REENG_SLACK_CONFIG'] = os.path.join(tempfile.gettempdir(), 'no-such-slack-fallback.json')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import memo_push as mp

SAFE_TAIL = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./:-')


def _push(name: str) -> tuple[list[str], str]:
    """Run push() with scp and ssh faked; return the scp destinations and the remote ingest command."""
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        out = 'RESULT {"media_id": "m1"}\n' if argv[0] == 'ssh' else ''
        return SimpleNamespace(returncode=0, stdout=out, stderr='')

    with tempfile.NamedTemporaryFile(suffix='.bin') as f, \
         mock.patch.multiple(mp, WIN='win', ROOT='D:/reeng-data', INBOX='D:/reeng-data/inbox',
                             PY='python', INGEST='D:/reeng-data/bin/reeng_ingest.py'), \
         mock.patch.object(mp.subprocess, 'run', side_effect=run), \
         mock.patch('builtins.print'):
        mp.push(SimpleNamespace(bin=f.name, file_id='F0ABC', ts='1767225600.0', created=None, title='', name=name,
                                hint='', delete_bin=False))
    scp = [c[-1] for c in calls if c[0] == 'scp']
    [ssh] = [c[-1] for c in calls if c[0] == 'ssh']
    return scp, ssh


class MemoPushTests(unittest.TestCase):
    def test_audio_extensions_are_kept(self) -> None:
        for ext in ('m4a', 'mp3', 'wav', 'aac', 'caf', 'mp4', 'amr'):
            with self.subTest(ext=ext):
                scp, ssh = _push(f'memo.{ext.upper()}')
                remote = f'D:/reeng-data/inbox/slack_F0ABC.{ext}'
                self.assertEqual(scp, [f'win:{remote}', f'win:{remote}.json'])
                self.assertEqual(ssh, f'python D:/reeng-data/bin/reeng_ingest.py file {remote}')

    def test_a_hostile_extension_never_reaches_the_remote_shell(self) -> None:
        for name in ('a.m4a;touch x', 'a.m4a $(id)', 'a.m4a`id`', 'a.m4a b', 'a.abcdefghijk', 'noext', ''):
            with self.subTest(name=name):
                scp, ssh = _push(name)
                self.assertEqual(scp[0], 'win:D:/reeng-data/inbox/slack_F0ABC.m4a')
                tail = ssh.split(' file ', 1)[1]
                self.assertEqual(set(tail) - SAFE_TAIL, set(), tail)

    def test_the_browser_download_uses_the_configured_cdp_port(self) -> None:
        for cdp, port in (('http://127.0.0.1:19999/json/version', '19999'),
                          ('http://127.0.0.1:19825/json/version', '19825'),
                          ('http://127.0.0.1/json/version', '19825')):
            with self.subTest(cdp=cdp):
                seen = []

                def run(argv, seen=seen, **kw):
                    seen.append(kw.get('env', os.environ).get('CDP_PORT'))
                    return SimpleNamespace(returncode=0, stdout='DOWNLOADED /tmp/x.m4a 1\n', stderr='')

                with tempfile.TemporaryDirectory() as out, \
                     mock.patch.multiple(mp, CDP=cdp, TEAM='T0'), \
                     mock.patch('urllib.request.urlopen'), \
                     mock.patch.object(mp.subprocess, 'run', side_effect=run), \
                     mock.patch.object(mp.tempfile, 'mkdtemp', return_value=out), \
                     mock.patch('builtins.print'):
                    mp.fetch(SimpleNamespace(file_id='F0ABC', name='memo.m4a'))
                self.assertEqual(seen, [port])


if __name__ == '__main__':
    unittest.main()
