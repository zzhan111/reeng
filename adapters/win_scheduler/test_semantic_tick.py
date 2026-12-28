"""The scheduled tick end to end on a small database, without an LLM."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import semantic_tick as tick
from semantic import l3_engine as l3
from semantic import schema as sem_schema
from semantic import semantic_db as sdb

ri = tick.ri
DAY_MS = 86_400_000


class SemanticTickTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        for obj, name, value in (
            (ri, 'ROOT', self.root),
            (ri, 'DB_PATH', os.path.join(self.root, 'reeng.db')),
            (ri, 'CONFIG_PATH', os.path.join(self.root, 'config.json')),
            (ri, 'LOG_PATH', os.path.join(self.root, 'logs', 'ingest.log')),
            (tick, 'LOCK_PATH', os.path.join(self.root, 'semantic_worker.lock')),
            (tick, 'LOG_PATH', os.path.join(self.root, 'logs', 'semantic_tick.log')),
        ):
            patch = mock.patch.object(obj, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        pending = os.path.join(self.root, 'rec', 'pending')
        os.makedirs(pending)
        prev = ri.ssrc.use(ri.ssrc.ScreenSource(audio_dir=os.path.join(self.root, 'rec'), pending_dir=pending))
        self.addCleanup(ri.ssrc.use, prev)
        self.con = ri.db()
        self.addCleanup(self.con.close)
        sem_schema.ensure_semantic_schema(self.con)

    def _scene(self, sid: str, days_ago: int, decision: str) -> None:
        start = int(time.time() * 1000) - days_ago * DAY_MS
        self.con.execute(
            'INSERT INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, lifecycle, tx_state, scene_type, '
            'scene_type_confidence, primary_device_id, tracks_json, sub_windows_json, governance_json, l1_cache_key, '
            "l1_content_hash, l1_rule_ver, updated_at_ms) "
            "VALUES (?, '2026-01-01', ?, ?, 'sealed', 'complete', 'meeting', "
            "0.9, 'win', '[]', '[]', '{}', 'k', 'h', 'v', ?)",
            (sid, start, start + 60_000, start),
        )
        self._extract(sid, decision)

    def _extract(self, sid: str, decision: str) -> None:
        payload = {'title': '会', 'decisions': [{'item_id': 'dec_01', 'statement': decision, 'confidence': 0.9}]}
        self.con.execute("DELETE FROM l2_extractions WHERE scene_id = ?", (sid,))
        self.con.execute(
            'INSERT INTO l2_extractions (scene_id, l2_cache_key, extraction_mode, extraction_status, is_active, '
            'model_id, '
            "prompt_ver, policy_ver, payload_json, l3_exportable, generated_at_ms) "
            "VALUES (?, 'ck', 'default', 'ok', 1, "
            "'m', 'v1', 'v1', ?, 0, ?)",
            (sid, json.dumps(payload, ensure_ascii=False), int(time.time() * 1000)),
        )
        self.con.commit()

    def _facts(self) -> set[str]:
        return {r[0] for r in self.con.execute("SELECT object_value FROM memory_facts WHERE status = 'active'")}

    def test_a_manual_run_does_not_share_the_queue_with_a_tick(self) -> None:
        def semantic_run() -> dict:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(ri.main(['reeng_ingest.py', 'semantic-run', '--no-llm']), 0)
            return json.loads(out.getvalue().splitlines()[-1])  # the log line comes first

        with tick.sem_worker._take_worker_lock(tick.LOCK_PATH):
            self.assertIn('already running', semantic_run()['skipped'])
        self.assertIn('worker', semantic_run())  # the lock is free again

    def test_a_renewed_extraction_always_reaches_l3(self) -> None:
        self._scene('scn_week', 12, '采用二档报价方案')
        self._scene('scn_old', 45, '仓库搬到天津')
        l3.distill_l3_memory(self.con, since_days=90)
        self.assertEqual(self._facts(), {'采用二档报价方案', '仓库搬到天津'})
        for sid, text in (('scn_week', '质检改由吴工负责'), ('scn_old', '年会不再举办')):
            self._extract(sid, text)
            sdb.enqueue_job(self.con, job_type='l3_distill', target_key=sid)
        self.con.commit()

        # The LLM used up the budget: no job runs in this tick
        res = tick.run_tick(max_jobs=0, max_fast_jobs=0, allow_llm=False)
        self.assertTrue(res['ok'], res)
        self.assertEqual(self._facts(), {'质检改由吴工负责', '仓库搬到天津'})
        # and the next one still runs them
        self.assertTrue(tick.run_tick(allow_llm=False)['ok'])
        self.assertEqual(self._facts(), {'质检改由吴工负责', '年会不再举办'})
        self.assertEqual(
            {r[0] for r in self.con.execute("SELECT status FROM job_queue WHERE job_type = 'l3_distill'")}, {'done'}
        )


if __name__ == '__main__':
    unittest.main()
