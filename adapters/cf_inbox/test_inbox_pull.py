"""One round of the inbox puller, without an inbox, a screen recorder or models."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import inbox_pull as pull

ri = pull.ri
ssrc = ri.ssrc


class _Recorder(ssrc.ScreenSource):
    """A screen source whose transcript stream is down and whose screen stream works."""
    name = 'recorder'

    def sync(self, con):
        return {'transcripts': {'ok': False, 'error': 'recorder down'},
                'screen': {'ok': True, 'frames': {'inserted': 2}}}


class InboxRoundTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for obj, name, value in (
            (ri, 'ROOT', tmp.name),
            (ri, 'DB_PATH', os.path.join(tmp.name, 'reeng.db')),
            (ri, 'CONFIG_PATH', os.path.join(tmp.name, 'config.json')),
            (ri, 'LOG_PATH', os.path.join(tmp.name, 'logs', 'ingest.log')),
            (pull, 'CFG_PATH', os.path.join(tmp.name, 'inbox.json')),
            (pull, 'LOCK_PATH', os.path.join(tmp.name, 'inbox_pull.lock')),
        ):
            patch = mock.patch.object(obj, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def _round(self, source):
        prev = ssrc.use(source)
        self.addCleanup(ssrc.use, prev)
        with open(pull.CFG_PATH, 'w', encoding='utf-8') as f:
            f.write('{"url": ')  # cut off while it was edited
        out = io.StringIO()
        with (
            mock.patch.object(ri.rdi, 'diarize_source_utterances', return_value={'assigned': 3}) as diarize,
            mock.patch.object(ri.rocr, 'enrich_screen_spans', return_value={}) as ocr,
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(pull.main(), 1)
        return out.getvalue(), diarize, ocr

    def test_a_failing_step_stops_no_other_and_is_logged(self) -> None:
        out, diarize, ocr = self._round(_Recorder())
        for step in (diarize, ocr):
            step.assert_called_once()
        for line in ('round failed: ', 'recorder transcripts skipped: recorder down', 'assigned 3', 'frames +2'):
            self.assertIn(line, out)

    def test_without_a_screen_source_only_the_inbox_and_ocr_run(self) -> None:
        out, diarize, ocr = self._round(ssrc.ScreenSource())
        diarize.assert_not_called()
        ocr.assert_called_once()
        self.assertNotIn('source-sync', out)

if __name__ == '__main__':
    unittest.main()
