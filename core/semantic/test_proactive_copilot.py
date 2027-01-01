"""Tests for the proactive copilot: meeting detection, cooldown, digests, webhooks and the MCP/HTTP feed."""
from __future__ import annotations

import ast
import http.server
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.request
import xml.etree.ElementTree as ET
from unittest import mock

_CORE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_INGEST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'ingest'))
for _p in (_CORE_DIR, _INGEST_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_fts as rfts
import reeng_ingest as ri
from gateway.realtime_api import ReEngRealtimeServer
from gateway.reeng_mcp import ReEngMCPServer

from semantic import l1_engine as l1
from semantic import l2_engine as l2
from semantic import l3_engine as l3
from semantic import proactive_copilot as pro
from semantic import semantic_db as sdb
from semantic import semantic_vec as svec

BASE_UTC_MS = 1796601600_000  # 2026-12-07T00:00:00Z
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _StubLLM:
    model_tag = 'inkling-2-mini'
    backend_tag = 'stub'

    def extract_json(self, **kwargs):
        _ = kwargs
        return {
            'data': {
                'title': '季度报价同步会',
                'topics': ['报价单', '交付'],
                'summary_bullets': [{'text': '敲定周五前给赵总发出二档报价单', 'evidence_indices': [1]}],
                'participants': [
                    {'speaker_ref': 'spk:self', 'display_name': '我', 'role_hint': None, 'confidence_grade': 'high'}
                ],
                'decisions': [{
                    'statement': '采用二档报价方案', 'rationale': None, 'decided_by': ['spk:self'], 'scope': '报价',
                    'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'commitments': [{
                    'promisor': 'spk:self', 'promisee': 'spk:win:2', 'direction': 'i_owe', 'what': '周五前发报价单',
                    'due_raw': '周五前', 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'action_items': [{
                    'title': '发送报价单邮件', 'owner_ref': 'spk:self', 'owner_name': '我', 'due_raw': '周五前',
                    'priority_hint': 'high', 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'open_questions': [],
                'entities': [],
            },
            'usage': {'prompt_tokens': 50, 'completion_tokens': 40},
            'elapsed_ms': 20,
            'model_id': self.model_tag,
            'backend_tag': self.backend_tag,
        }


class _SynonymEmbedder:
    model_id = 'stub-pro-v1'
    dim = 4

    def _enc(self, text: str) -> list[float]:
        t = str(text or '')
        v = [0.05, 0.05, 0.05, 0.05]
        if any(k in t for k in ('报价', '定价', '费用')):
            v[0] += 1.0
        if any(k in t for k in ('火星', '太空')):
            v[3] += 1.0
        return v

    def embed_documents(self, texts: list[str], *, batch_size: int = 32) -> list[list[float]]:
        _ = batch_size
        return [self._enc(t) for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return self._enc(query)


class ProactiveCopilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'reeng.db')
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        ri.ensure_schema(con)
        con.execute("INSERT OR IGNORE INTO devices VALUES ('win', 'WIN', 'desktop', ?)", (BASE_UTC_MS,))
        con.execute("INSERT OR IGNORE INTO settings VALUES ('reference_clock', 'utc')")
        con.execute(
            "INSERT INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, status) "
            "VALUES ('b1', 'desktop_win', 'win', ?, 'ready')",
            (BASE_UTC_MS,),
        )
        con.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, "
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, "
            "updated_at_ms) "
            "VALUES ('u1', 'desktop_win', 'win', 'b1', 'mic', ?, ?, 'exact', '周五前把二档报价单发给赵总', "
            "'周五前把二档报价单发给赵总', 'win:1', 'spk:self', 0.9, ?)",
            (BASE_UTC_MS + 100_000, BASE_UTC_MS + 105_000, BASE_UTC_MS + 105_000),
        )
        con.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, "
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, "
            "updated_at_ms) "
            "VALUES ('u2', 'desktop_win', 'win', 'b1', 'sys', ?, ?, 'exact', '好的收到', '好的收到', 'win:2', "
            "'spk:win:2', 0.85, ?)",
            (BASE_UTC_MS + 108_000, BASE_UTC_MS + 112_000, BASE_UTC_MS + 112_000),
        )
        rfts.rebuild_fts(con)
        sdb.rename_speaker(con, 'spk:win:2', '赵总')

        l1_res = l1.run_l1_window(
            {'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 86_400_000, 'target_date': '2026-12-07'},
            [dict(r) for r in con.execute('SELECT * FROM l0_utterances')],
            speaker_reg={
                'aliases': {'win:1': 'spk:self'}, 'directory': {'spk:self': {'display_name': '我', 'is_self': True}},
            },
            now_ms=BASE_UTC_MS + 900_000,
        )
        sdb.persist_l1_window(con, l1_res)
        self.scene_id = l1_res['scenes'][0]['scene_id']
        bundle = sdb.load_scene_bundle(con, self.scene_id)
        ext = l2.extract_scene_l2(bundle, llm_client=_StubLLM(), now_ms=BASE_UTC_MS + 901_000)
        sdb.persist_l2_extraction(con, bundle, ext)
        l3.distill_l3_memory(con, since_days=30, scene_ids=[self.scene_id], now_ms=BASE_UTC_MS + 905_000)
        svec.sync_embeddings(con, _SynonymEmbedder(), entity_types=('memory_fact', 'l2_scene'))
        con.commit()
        con.close()

    def tearDown(self) -> None:
        svec.clear_vec_cache()
        self.tmp.cleanup()

    def test_detect_meeting_context_rules(self) -> None:
        c1 = pro.detect_meeting_context('DingTalk.exe', '与赵总的语音通话', known_people=['赵总'])
        self.assertTrue(c1['is_meeting'])
        self.assertEqual(c1['person'], '赵总')

        c2 = pro.detect_meeting_context('wemeetapp.exe', '季度报价评审 - 腾讯会议')
        self.assertTrue(c2['is_meeting'])
        self.assertIn('季度报价评审', c2['project'])

        c3 = pro.detect_meeting_context('chrome.exe', 'Google Meet - 报价同步')
        self.assertTrue(c3['is_meeting'])

        # Regular IM chat, idle, and auth/password windows must NOT trigger
        self.assertFalse(pro.detect_meeting_context('Weixin.exe', '赵总')['is_meeting'])
        self.assertFalse(pro.detect_meeting_context('DingTalk.exe', '钉钉')['is_meeting'])
        self.assertFalse(pro.detect_meeting_context('chrome.exe', '1Password 登录 - 腾讯会议')['is_meeting'])
        self.assertFalse(pro.detect_meeting_context('notepad.exe', '腾讯会议记录.txt')['is_meeting'])

    def _con(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        self.addCleanup(con.close)
        return con

    def test_a_card_that_reached_nobody_is_sent_by_the_next_run(self) -> None:
        con = self._con()
        outcome = {'ok': False}
        with mock.patch.object(pro, '_send_webhook', side_effect=lambda *_a: dict(outcome)) as send:
            def run(**kw) -> tuple[bool, str]:
                res = pro.run_morning_radar(
                    con, date='2026-12-07', now_ms=BASE_UTC_MS,
                    channels_cfg={'win_toast': False, 'webhooks': [{'url': 'http://127.0.0.1:1'}]}, **kw,
                )
                return res['triggered'], res['dispatch']['status']

            self.assertEqual(run(dry_run=True), (True, 'created'))
            send.assert_not_called()
            self.assertEqual(run(), (True, 'failed'))
            outcome['ok'] = True
            self.assertEqual(run(), (True, 'delivered'))
            self.assertEqual(run(), (False, 'delivered'))
            self.assertEqual(send.call_count, 2)
        self.assertEqual(con.execute('SELECT COUNT(*) FROM proactive_dispatches').fetchone()[0], 1)

    def test_a_late_evening_report_is_about_the_day_that_ended(self) -> None:
        con = self._con()
        day = 86_400_000
        half_past_six = BASE_UTC_MS + int(10.5 * 3_600_000)  # 18:30 in Beijing, the display time zone
        for now, reported in (
            (half_past_six, '2026-12-07'),
            (half_past_six + 6 * 3_600_000, '2026-12-07'),  # 00:30, the machine was asleep at 18:30
            (half_past_six + 13 * 3_600_000, '2026-12-07'),  # 07:30, which is 18:30 in New York
            (half_past_six + day, '2026-12-08'),
        ):
            res = pro.run_evening_report(con, channels_cfg={'win_toast': False}, now_ms=now, cfg={})
            self.assertEqual(res['dispatch']['target_label'], reported)
            self.assertEqual(res['triggered'], now in (half_past_six, half_past_six + day))
            if reported == '2026-12-07':
                self.assertIn('工作场景 1 场', res['dispatch']['summary_text'])

    def test_morning_evening_idempotency_and_pre_meeting_cooldown_webhook_feed(self) -> None:
        received: list[dict] = []

        class _HookHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                n = int(self.headers.get('Content-Length') or '0')
                body = json.loads(self.rfile.read(n).decode('utf-8'))
                received.append(body)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

        hook_srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _HookHandler)
        hook_port = hook_srv.server_address[1]
        hook_th = threading.Thread(target=hook_srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        hook_th.start()
        channels = {
            'win_toast': False,
            'linux_notify': False,
            'webhooks': [
                {'name': 'test_hook', 'type': 'generic', 'enabled': True, 'url': f'http://127.0.0.1:{hook_port}/hook'},
            ],
        }
        try:
            con = sqlite3.connect(self.db_path)
            con.row_factory = sqlite3.Row
            # 1. Morning radar idempotency
            m1 = pro.run_morning_radar(con, date='2026-12-07', channels_cfg=channels, now_ms=BASE_UTC_MS + 1000)
            self.assertTrue(m1['triggered'])
            self.assertEqual(m1['dispatch']['status'], 'delivered')
            m2 = pro.run_morning_radar(con, date='2026-12-07', channels_cfg=channels, now_ms=BASE_UTC_MS + 2000)
            self.assertFalse(m2['triggered'])
            self.assertEqual(m2['reason'], 'already_dispatched')

            # 2. Evening report idempotency
            e1 = pro.run_evening_report(con, date='2026-12-07', channels_cfg=channels, now_ms=BASE_UTC_MS + 3000)
            self.assertTrue(e1['triggered'])
            e2 = pro.run_evening_report(con, date='2026-12-07', channels_cfg=channels, now_ms=BASE_UTC_MS + 4000)
            self.assertFalse(e2['triggered'])

            # 3. Pre-meeting brief with synonym topic (hits via vector search!) + cooldown
            t_meet = BASE_UTC_MS + 1_000_000
            p1 = pro.trigger_pre_meeting_brief(
                con,
                app_name='wemeetapp.exe',
                window_title='定价费用沟通 - 腾讯会议',
                cooldown_min=45,
                channels_cfg=channels,
                embedder=_SynonymEmbedder(),
                now_ms=t_meet,
            )
            self.assertTrue(p1['triggered'])
            self.assertIn('语义关联历史记忆', p1['dispatch']['markdown'])

            # Within 45-min cooldown -> suppressed
            p2 = pro.trigger_pre_meeting_brief(
                con,
                app_name='wemeetapp.exe',
                window_title='定价费用沟通 - 腾讯会议',
                cooldown_min=45,
                channels_cfg=channels,
                embedder=_SynonymEmbedder(),
                now_ms=t_meet + 10 * 60_000,
            )
            self.assertFalse(p2['triggered'])
            self.assertEqual(p2['reason'], 'cooldown_active')

            # Unrelated topic with zero memory -> suppressed (no empty spam)
            p_empty = pro.trigger_pre_meeting_brief(
                con,
                app_name='wemeetapp.exe',
                window_title='火星旅游计划 - 腾讯会议',
                cooldown_min=45,
                channels_cfg=channels,
                embedder=_SynonymEmbedder(),
                now_ms=t_meet + 20 * 60_000,
            )
            self.assertFalse(p_empty['triggered'])
            self.assertEqual(p_empty['reason'], 'no_relevant_memory')
            con.close()

            self.assertEqual(len(received), 3)
            self.assertEqual(
                {r['trigger_kind'] for r in received}, {'morning_radar', 'evening_report', 'pre_meeting_brief'}
            )

            # 4. Verify read-only MCP tool `reeng_proactive_feed` in cloud profile
            cloud = ReEngMCPServer(self.db_path, profile='cloud')
            resp = cloud.handle_message({
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'reeng_proactive_feed', 'arguments': {'limit': 10}},
            })
            feed = json.loads(resp['result']['content'][0]['text'])
            self.assertTrue(feed['ok'])
            self.assertEqual(feed['count'], 3)

            # The user locks the scene the cards quote: the cloud no longer gets the cards made before that
            con = sqlite3.connect(self.db_path)
            con.row_factory = sqlite3.Row
            con.execute('UPDATE proactive_dispatches SET created_at_ms = ?', (BASE_UTC_MS + 1_000_000,))
            con.commit()
            sdb.apply_user_override(
                con, op_type='override_governance', target_scene_id=self.scene_id, payload={'local_private_lock': True},
            )
            con.close()
            resp = cloud.handle_message(
                {
                    'jsonrpc': '2.0',
                    'id': 2,
                    'method': 'tools/call',
                    'params': {'name': 'reeng_proactive_feed', 'arguments': {'limit': 10}},
                }
            )
            self.assertEqual(json.loads(resp['result']['content'][0]['text'])['items'], [])

            # 5. Verify HTTP GET /v1/proactive/feed
            rt = ReEngRealtimeServer(
                ('127.0.0.1', 0), db_path=self.db_path, allow_write=False, auth_token='copilot-test-token'
            )
            rt_port = rt.server_address[1]
            rt_th = threading.Thread(target=rt.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
            rt_th.start()
            try:
                feed_req = urllib.request.Request(
                    f'http://127.0.0.1:{rt_port}/v1/proactive/feed?trigger_kind=pre_meeting_brief',
                    headers={'Authorization': 'Bearer copilot-test-token'},
                )
                with _DIRECT_OPENER.open(feed_req, timeout=5) as r:
                    hfeed = json.loads(r.read().decode('utf-8'))
                self.assertEqual(hfeed['count'], 1)
                self.assertEqual(hfeed['items'][0]['trigger_kind'], 'pre_meeting_brief')
            finally:
                rt.shutdown()
                rt.server_close()
        finally:
            hook_srv.shutdown()
            hook_srv.server_close()


# (payload, expected <text> in the title, expected <text> in the body). Each payload goes into the title and the
# body in turn; quotes, $(...), backticks, &, ; and line breaks all mean something to PowerShell.
_TOAST_PAYLOADS = [
    ("John's standup",) * 3,
    ("Meet'; Start-Process calc; '",) * 3,
    ('Say "hi" \'\' """',) * 3,
    ('$(Start-Process calc)',) * 3,
    ('@(calc) $env:USERNAME ${env:PATH} $null',) * 3,
    ("a`'b `$(calc) `n` `0",) * 3,
    ('x & calc.exe; y | calc && z',) * 3,
    ('line1\nStart-Process calc\r\nline3', 'line1\nStart-Process calc\nline3', 'line1\nStart-Process calc\nline3'),
    ('</text></binding></visual></toast><toast>',) * 3,
    (']]><![CDATA[x]]> &amp; &lt;b&gt;',) * 3,
    ('a\x00b\x1bc\x0bd\ufffe', 'abcd', 'abcd'),
    ('Meet\u2019; Start-Process calc; \u2018',) * 3,
    ("'" * 500, "'" * 80, "'" * 240),
    ('周会 – 产品评审 😀',) * 3,
]
_TOAST_ARGV = ['powershell', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command']


class WinToastTests(unittest.TestCase):
    def _send(self, title: str, body: str, *, platform: str = 'win32', rc: int = 0) -> tuple[dict, mock.Mock]:
        run = mock.Mock(return_value=subprocess.CompletedProcess([], rc, stdout='', stderr='boom' if rc else ''))
        with (
            mock.patch.object(pro, 'sys', types.SimpleNamespace(platform=platform)),
            mock.patch.object(pro.subprocess, 'run', run),
        ):
            return pro._send_win_toast(title, body), run

    def test_toast_text_reaches_the_script_only_as_xml_data(self) -> None:
        neutral = 'Standup in 5 minutes'
        for payload, want_title, want_body in _TOAST_PAYLOADS:
            for slot, title, body, want in (
                ('title', payload, neutral, [want_title, neutral]),
                ('body', neutral, payload, [neutral, want_body]),
            ):
                with self.subTest(payload=payload[:40], slot=slot):
                    res, run = self._send(title, body)
                    self.assertEqual(res, {'ok': True})
                    run.assert_called_once()
                    argv = run.call_args.args[0]
                    self.assertEqual(argv, [*_TOAST_ARGV, pro._WIN_TOAST_PS])
                    self.assertIs(argv[-1], pro._WIN_TOAST_PS)
                    joined, fixed = ' '.join(argv), ' '.join([*_TOAST_ARGV, pro._WIN_TOAST_PS])
                    for i in range(len(payload) - 2):
                        frag = payload[i:i + 3]
                        if frag not in fixed:  # short fragments like 'Pro' also occur in '-NoProfile'
                            self.assertNotIn(frag, joined)
                    env = run.call_args.kwargs['env']
                    xml = env['REENG_TOAST_XML']
                    self.assertEqual({k: v for k, v in env.items() if k != 'REENG_TOAST_XML'}, dict(os.environ))
                    self.assertNotIn("'", xml)
                    self.assertEqual(xml.count('"'), 2)
                    self.assertIn('template="ToastGeneric"', xml)
                    self.assertEqual([t.text or '' for t in ET.fromstring(xml).iter('text')], want)

    def test_toast_script_is_a_constant_that_no_text_is_formatted_into(self) -> None:
        with open(pro.__file__, encoding='utf-8') as f:
            tree = ast.parse(f.read())
        assigns = [
            n for n in tree.body
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == '_WIN_TOAST_PS' for t in n.targets)
        ]
        self.assertEqual(len(assigns), 1)
        self.assertIsInstance(assigns[0].value, ast.Constant)
        self.assertIsInstance(assigns[0].value.value, str)
        self.assertIn('$env:REENG_TOAST_XML', pro._WIN_TOAST_PS)

        funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        for name in ('_send_win_toast', '_win_toast_xml'):
            for node in ast.walk(funcs[name]):
                self.assertFalse(isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod), name)
                self.assertFalse(
                    isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'format',
                    name,
                )
        for node in ast.walk(funcs['_win_toast_xml']):  # its only f-string puts XML tags around the text
            if isinstance(node, ast.JoinedStr):
                for part in node.values:
                    if isinstance(part, ast.Constant):
                        self.assertRegex(part.value, r'^(</?[a-z]+( template="ToastGeneric")?>)*$')
        runs = [
            n for n in ast.walk(funcs['_send_win_toast'])
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == 'run'
        ]
        self.assertEqual(len(runs), 1)
        argv = runs[0].args[0]
        self.assertIsInstance(argv, ast.List)
        self.assertTrue(all(isinstance(e, ast.Constant) for e in argv.elts[:-1]))
        self.assertIsInstance(argv.elts[-1], ast.Name)
        self.assertEqual(argv.elts[-1].id, '_WIN_TOAST_PS')
        self.assertFalse(any(isinstance(n, (ast.JoinedStr, ast.BinOp)) for n in ast.walk(argv)))

    def test_toast_reports_failures_and_skips_off_windows(self) -> None:
        res, run = self._send('t', 'b', rc=1)
        self.assertEqual(res, {'ok': False, 'error': 'boom'})
        res, run = self._send('t', 'b', platform='linux')
        self.assertEqual(res, {'ok': False, 'skipped': 'not_win32'})
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
