"""Tests for schema v3, the digital twin, the context block, the duplex bridge and the HTTP/SSE/WS gateway."""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

_CORE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_INGEST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'ingest'))
for _p in (_CORE_DIR, _INGEST_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_fts as rfts
import reeng_ingest as ri
import reeng_query as rq
from semantic import digital_twin as twin
from semantic import l1_engine as l1
from semantic import l2_engine as l2
from semantic import l3_engine as l3
from semantic import schema as sem_schema
from semantic import semantic_db as sdb

from gateway import context_block as ctx_bus
from gateway import duplex_bridge as dpx
from gateway.realtime_api import ReEngRealtimeServer, _ws_accept_key, _ws_read_frame

BASE_UTC_MS = 1796601600_000  # 2026-12-07T00:00:00Z


class _StubLLM:
    model_tag = 'inkling-2-mini'
    backend_tag = 'llama.cpp-win-cuda'

    def extract_json(self, **kwargs):
        return {
            'data': {
                'title': '季度报价与引擎预算评审',
                'topics': ['报价单', '引擎预算'],
                'summary_bullets': [{'text': '确认周五前发送二档报价单给赵总', 'evidence_indices': [1]}],
                'participants': [
                    {'speaker_ref': 'spk:self', 'display_name': '我', 'role_hint': None, 'confidence_grade': 'high'}
                ],
                'decisions': [{
                    'statement': '报价单优先使用二档方案，预算控制在 50 万内', 'rationale': '成本稳定',
                    'decided_by': ['spk:self'], 'scope': '报价', 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'commitments': [{
                    'promisor': 'spk:self', 'promisee': 'spk:win:2', 'direction': 'i_owe',
                    'what': '周五前发出报价单', 'due_raw': '周五前', 'confidence_grade': 'high',
                    'evidence_indices': [1],
                }],
                'action_items': [{
                    'title': '整理报价单并复核参数', 'owner_ref': 'spk:self', 'owner_name': '我',
                    'due_raw': '周五前', 'priority_hint': 'high', 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'open_questions': [],
                'entities': [{
                    'kind': 'project', 'canonical_name': 'ReEngPhase3', 'surface_forms': ['ReEngPhase3'],
                    'suspected_asr_variants': [], 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
            },
            'usage': {'prompt_tokens': 90, 'completion_tokens': 70},
            'elapsed_ms': 95,
            'model_id': self.model_tag,
            'backend_tag': self.backend_tag,
        }


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# The gateway rejects requests without a token, also on 127.0.0.1
_TEST_TOKEN = 'phase3-test-token'
_DIRECT_OPENER.addheaders.append(('Authorization', f'Bearer {_TEST_TOKEN}'))


def _http_json(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    headers = {'Content-Type': 'application/json'} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _DIRECT_OPENER.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as err:
        with err:
            raw = err.read().decode('utf-8')
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, {'raw_error': raw}


def _ws_send_raw_frame(
    sock: socket.socket, payload: bytes, *, fin: bool = True, opcode: int = 0x1, masked: bool = True
) -> None:
    hdr = bytearray([(0x80 if fin else 0x00) | (opcode & 0x0F)])
    n = len(payload)
    mask_bit = 0x80 if masked else 0x00
    if n < 126:
        hdr.append(mask_bit | n)
    elif n < 65536:
        hdr.append(mask_bit | 126)
        hdr.extend(struct.pack('!H', n))
    else:
        hdr.append(mask_bit | 127)
        hdr.extend(struct.pack('!Q', n))
    if masked:
        mask = os.urandom(4)
        hdr.extend(mask)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    else:
        body = payload
    sock.sendall(bytes(hdr) + body)


def _ws_send_masked(sock: socket.socket, obj: dict) -> None:
    _ws_send_raw_frame(sock, json.dumps(obj, ensure_ascii=False).encode('utf-8'), fin=True, opcode=0x1, masked=True)


def _ws_connect(port: int) -> tuple[socket.socket, dict]:
    sock = socket.create_connection(('127.0.0.1', port), timeout=5)
    ws_key = base64.b64encode(os.urandom(16)).decode('ascii')
    hs = (
        f'GET /v1/ws HTTP/1.1\r\n'
        f'Host: 127.0.0.1:{port}\r\n'
        f'Authorization: Bearer {_TEST_TOKEN}\r\n'
        f'Upgrade: websocket\r\n'
        f'Connection: Upgrade\r\n'
        f'Sec-WebSocket-Key: {ws_key}\r\n'
        f'Sec-WebSocket-Version: 13\r\n\r\n'
    ).encode('ascii')
    sock.sendall(hs)
    raw_resp = bytearray()
    while not raw_resp.endswith(b'\r\n\r\n'):
        ch = sock.recv(1)
        if not ch:
            break
        raw_resp.extend(ch)
    frm = _ws_read_frame(sock)
    assert frm is not None
    return sock, json.loads(frm[3].decode('utf-8'))


class Phase3RealtimeTwinTests(unittest.TestCase):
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
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, lang, "
            "updated_at_ms) "
            "VALUES ('u1', 'desktop_win', 'win', 'b1', 'mic', ?, ?, 'exact', "
            "'周五前把二档报价单和引擎预算发给赵总', '周五前把二档报价单和引擎预算发给赵总', 'win:1', 'spk:self', "
            "0.92, 'zh', ?)",
            (BASE_UTC_MS + 100_000, BASE_UTC_MS + 106_000, BASE_UTC_MS + 106_000),
        )
        con.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, "
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, lang, "
            "updated_at_ms) "
            "VALUES ('u2', 'desktop_win', 'win', 'b1', 'sys', ?, ?, 'exact', '好的预算没问题', '好的预算没问题', "
            "'win:2', 'spk:win:2', 0.88, 'zh', ?)",
            (BASE_UTC_MS + 108_000, BASE_UTC_MS + 112_000, BASE_UTC_MS + 112_000),
        )
        con.execute(
            "INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, capture_kind, start_ms, "
            "end_ms, app_name, window_title, domain, category, text_source, text_raw, text_clean, redacted, meta_json, "
            "updated_at_ms) "
            "VALUES ('sp1', 'desktop_ui', 'win', 'b1', 'ui_event', ?, ?, 'chrome.exe', '引擎预算与报价单核对', "
            "'docs.local', 'browser', 'accessibility', '报价单二档方案预算核对', '报价单二档方案预算核对', 0, '{}', ?)",
            (BASE_UTC_MS + 100_000, BASE_UTC_MS + 120_000, BASE_UTC_MS + 120_000),
        )
        rfts.rebuild_fts(con)

        sdb.rename_speaker(con, 'spk:self', 'Alex', is_self=True)
        l1_res = l1.run_l1_window(
            {'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 86_400_000, 'target_date': '2026-12-07'},
            [dict(r) for r in con.execute('SELECT * FROM l0_utterances')],
            speaker_reg={
                'aliases': {'win:1': 'spk:self'}, 'directory': {'spk:self': {'display_name': 'Alex', 'is_self': True}},
            },
            now_ms=BASE_UTC_MS + 900_000,
        )
        sdb.persist_l1_window(con, l1_res)
        self.scene_id = l1_res['scenes'][0]['scene_id']
        bundle = sdb.load_scene_bundle(con, self.scene_id)
        ext = l2.extract_scene_l2(bundle, llm_client=_StubLLM(), now_ms=BASE_UTC_MS + 901_000)
        sdb.persist_l2_extraction(con, bundle, ext)
        l3.distill_l3_memory(con, since_days=30, scene_ids=[self.scene_id], now_ms=BASE_UTC_MS + 905_000)

        con.execute(
            "INSERT INTO vocab_candidates VALUES ('voc_p3', '报价单', 'term', 'bias_only', '', 'pending_review', 2, "
            "2, '[]', 2.5, ?, ?, 'local_only', ?)",
            (BASE_UTC_MS, BASE_UTC_MS, BASE_UTC_MS),
        )
        con.commit()
        con.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_schema_v3_persona_draft_and_fail_closed_tiers(self) -> None:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        ver = con.execute("SELECT value FROM settings WHERE key='semantic_schema_version'").fetchone()['value']
        self.assertGreaterEqual(int(ver), 3)
        self.assertTrue(rfts.has_table(con, 'twin_persona_profile'))
        self.assertTrue(rfts.has_table(con, 'twin_action_audit'))

        # Distill persona deterministically
        pers = twin.refresh_persona_profile(con)
        self.assertTrue(pers['exists'])
        self.assertEqual(pers['display_name'], 'Alex')
        self.assertGreaterEqual(pers['source_fact_count'], 1)
        self.assertGreaterEqual(len(pers['decision_prefs']), 1)
        # It is about the user: their own lines and facts, and what their scenes were about
        self.assertIn('avg_utterance_chars=18.0;', pers['speaking_style'])
        self.assertEqual([t['topic'] for t in pers['active_topics']], ['报价单', '引擎预算'])
        con.execute(
            "UPDATE memory_facts SET subject_ref = 'spk:win:2', meta_json = json_remove(meta_json, '$.decided_by')"
        )
        con.commit()
        self.assertEqual(twin.refresh_persona_profile(con)['decision_prefs'], [])

        # Fail-closed T3_EXTERNAL_EXEC: blocked at propose AND stays blocked on approve attempt
        t3 = twin.propose_action(
            con,
            tier=twin.T3_EXTERNAL_EXEC,
            action_type='send_dingtalk_message',
            payload={'recipient': 'partner', 'text': 'hello'},
            target_scope='external_chat',
        )
        self.assertFalse(t3['ok'])
        self.assertTrue(t3['blocked'])
        self.assertFalse(t3['executed'])
        self.assertEqual(t3['status'], 'blocked')

        t3_dec = twin.decide_action(con, t3['action_id'], decision='approve', reason='force_try')
        self.assertFalse(t3_dec['ok'])
        self.assertTrue(t3_dec['blocked'])
        self.assertFalse(t3_dec['executed'])
        self.assertEqual(t3_dec['status'], 'blocked')

        # Unknown T2 action_type also fails closed
        t2_bad = twin.propose_action(con, tier=twin.T2_LOCAL_MUTATE, action_type='rm_rf_root', payload={})
        self.assertFalse(t2_bad['ok'])
        self.assertTrue(t2_bad['blocked'])
        self.assertEqual(t2_bad['status'], 'blocked')

        # Whitelisted T2_LOCAL_MUTATE stays pending_approval until explicit approve
        t2_ok = twin.propose_action(
            con,
            tier=twin.T2_LOCAL_MUTATE,
            action_type='vocab_review',
            payload={'candidate_id_or_term': 'voc_p3', 'action': 'pin'},
        )
        self.assertEqual(t2_ok['status'], 'pending_approval')
        self.assertFalse(t2_ok['executed'])
        v_before = con.execute("SELECT status FROM vocab_candidates WHERE candidate_id='voc_p3'").fetchone()['status']
        self.assertEqual(v_before, 'pending_review')

        dec_res = twin.decide_action(con, t2_ok['action_id'], decision='approve', actor='test_user')
        self.assertTrue(dec_res['ok'])
        self.assertTrue(dec_res['executed'])
        self.assertEqual(dec_res['status'], 'executed')
        v_after = con.execute("SELECT status FROM vocab_candidates WHERE candidate_id='voc_p3'").fetchone()['status']
        self.assertEqual(v_after, 'pinned')

        # Re-approval fails closed (no double execution)
        dec_again = twin.decide_action(con, t2_ok['action_id'], decision='approve')
        self.assertFalse(dec_again['ok'])
        self.assertFalse(dec_again['executed'])

        # T1_DRAFT_LOCAL generates local grounded draft cleanly
        t1 = twin.propose_action(
            con,
            tier=twin.T1_DRAFT_LOCAL,
            action_type='draft_reply',
            payload={'prompt': '二档报价单方案进展'},
        )
        self.assertTrue(t1['ok'])
        self.assertEqual(t1['status'], 'executed')
        self.assertFalse(t1['result']['external_executed'])
        con.close()

        # Verify RO operations on ?mode=ro connection
        ro = rq.open_ro(self.db_path)
        try:
            snap = twin.build_three_layer_memory(ro, query='报价单')
            self.assertGreaterEqual(len(snap['episodic']), 1)
            self.assertGreaterEqual(len(snap['semantic']['facts']), 1)
            draft = twin.draft_reply_as_twin(ro, '报价单预算决定')
            self.assertEqual(draft['grounding_status'], 'grounded')
            self.assertGreaterEqual(len(draft['evidence_refs']), 1)
            conv_draft = twin.draft_reply_as_twin(ro, '请问报价单和预算决定进展')
            self.assertEqual(conv_draft['grounding_status'], 'grounded')
            self.assertGreaterEqual(len(conv_draft['evidence_refs']), 1)
            miss = twin.draft_reply_as_twin(ro, '不存在的火星计划xyz999')
            self.assertEqual(miss['grounding_status'], 'insufficient_evidence')
            self.assertEqual(len(miss['evidence_refs']), 0)
            audit = twin.query_action_audit(ro, limit=20)
            self.assertGreaterEqual(audit['count'], 4)
            # Zero T3 executions
            t3_exec_cnt = sum(
                1 for a in audit['actions'] if a['tier'] == twin.T3_EXTERNAL_EXEC and a['executed_at_ms'] is not None
            )
            self.assertEqual(t3_exec_cnt, 0)
        finally:
            ro.close()

    def test_context_block_bus_rrf_budget_and_latency(self) -> None:
        ro = rq.open_ro(self.db_path)
        try:
            res = ctx_bus.build_context_block(ro, query='报价单 预算', budget_tokens=320)
            self.assertTrue(res['ok'])
            self.assertLessEqual(res['used_tokens'], 320)
            self.assertLess(res['took_ms'], 250.0)
            # Verify all 4 FTS5 sources contributed hits
            self.assertGreaterEqual(res['rrf_sources']['memory_fact'], 1)
            self.assertGreaterEqual(res['rrf_sources']['l2_scene'], 1)
            self.assertGreaterEqual(res['rrf_sources']['l0_utterance'], 1)
            self.assertGreaterEqual(res['rrf_sources']['l0_screen'], 1)
            self.assertIn('[REENG CONTEXT BLOCK]', res['block_text'])

            # Empty query falls back cleanly to recent anchor mode
            anchor = ctx_bus.build_context_block(ro, query='', budget_tokens=200)
            self.assertTrue(anchor['ok'])
            self.assertLessEqual(anchor['used_tokens'], 200)
        finally:
            ro.close()

    def test_duplex_bridge_barge_in_and_gated_writeback(self) -> None:
        # RO engine blocks writeback
        eng_ro = dpx.DuplexCopilotEngine(self.db_path, allow_write=False)
        res_ro = eng_ro.handle_turn('报价单预算情况如何', writeback=True)
        self.assertTrue(res_ro['ok'])
        self.assertFalse(res_ro['interrupted'])
        self.assertEqual(res_ro['writeback']['status'], 'blocked_read_only')

        # Mid-stream barge-in completes in < 5ms and stops streaming
        sess = eng_ro.get_or_create_session('sess_barge')
        seen_chunks: list[dict] = []
        out_holder: dict = {}

        def _worker() -> None:
            out_holder['res'] = eng_ro.handle_turn(
                '二档报价单细节与预算',
                session_id='sess_barge',
                stream_chunk_chars=10,
                chunk_delay_ms=40.0,
                on_event=seen_chunks.append,
            )

        th = threading.Thread(target=_worker)
        th.start()
        time.sleep(0.03)
        b_ack = eng_ro.trigger_barge_in('sess_barge', reason='user_interrupted')
        th.join(timeout=2.0)
        self.assertTrue(b_ack['ok'])
        self.assertLess(b_ack['barge_in_ms'], 5.0)
        self.assertTrue(out_holder['res']['interrupted'])
        self.assertEqual(sess.snapshot()['barge_in_count'], 1)

        # RW engine writes back to l0_utterances + l0_utterances_fts cleanly
        eng_rw = dpx.DuplexCopilotEngine(self.db_path, allow_write=True)
        res_rw = eng_rw.handle_turn('新增一条双工实测记忆节点XY9', writeback=True)
        self.assertTrue(res_rw['writeback']['written'])

        ro = rq.open_ro(self.db_path)
        try:
            srch = rq.query_search(ro, '节点XY9', scope='audio', limit=10)
            self.assertEqual(srch['count'], 1)
        finally:
            ro.close()

        cfg_manifest = dpx.build_livekit_pipecat_config(port=9001, allow_writeback=False)
        self.assertEqual(cfg_manifest['schema_version'], 'reeng.duplex.v1')
        self.assertEqual(cfg_manifest['barge_in_protocol']['target_latency_ms'], 5.0)

    def test_realtime_server_http_sse_websocket_and_fail_closed(self) -> None:
        srv = ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, allow_write=True, auth_token=_TEST_TOKEN)
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            st, health = _http_json('GET', f'{base}/health')
            self.assertEqual(st, 200)
            self.assertTrue(health['ok'])

            st, cb = _http_json(
                'GET', f'{base}/v1/context-block?q=' + urllib.parse.quote('报价单') + '&budget_tokens=300'
            )
            self.assertEqual(st, 200)
            self.assertLessEqual(cb['used_tokens'], 300)
            self.assertLess(cb['took_ms'], 250.0)

            st, dr = _http_json('POST', f'{base}/v1/twin/draft', {'prompt': '二档报价单方案'})
            self.assertEqual(st, 200)
            self.assertFalse(dr['external_executed'])

            # T3_EXTERNAL_EXEC blocked with HTTP 403 over REST
            st, t3 = _http_json('POST', f'{base}/v1/twin/action', {
                'tier': 'T3_EXTERNAL_EXEC',
                'action_type': 'external_webhook',
                'payload': {'url': 'http://example.invalid'},
            })
            self.assertEqual(st, 403)
            self.assertTrue(t3['blocked'])
            self.assertFalse(t3['executed'])

            # T2_LOCAL_MUTATE pending -> decide approve over REST
            st, t2 = _http_json('POST', f'{base}/v1/twin/action', {
                'tier': 'T2_LOCAL_MUTATE',
                'action_type': 'vocab_review',
                'payload': {'candidate_id_or_term': 'voc_p3', 'action': 'approve'},
            })
            self.assertEqual(st, 200)
            self.assertEqual(t2['status'], 'pending_approval')

            st, dec = _http_json('POST', f'{base}/v1/twin/action/decide', {
                'action_id': t2['action_id'],
                'decision': 'approve',
            })
            self.assertEqual(st, 200)
            self.assertTrue(dec['executed'])

            # SSE once snapshot
            with _DIRECT_OPENER.open(f'{base}/v1/events?session_id=sse_1&once=1', timeout=5) as resp:
                sse_txt = resp.read().decode('utf-8')
            self.assertIn('event: session', sse_txt)

            # Real RFC 6455 WebSocket handshake + context + barge-in mid-turn
            sock = socket.create_connection(('127.0.0.1', port), timeout=5)
            try:
                ws_key = base64.b64encode(os.urandom(16)).decode('ascii')
                hs = (
                    f'GET /v1/ws HTTP/1.1\r\n'
                    f'Host: 127.0.0.1:{port}\r\n'
                    f'Authorization: Bearer {_TEST_TOKEN}\r\n'
                    f'Upgrade: websocket\r\n'
                    f'Connection: Upgrade\r\n'
                    f'Sec-WebSocket-Key: {ws_key}\r\n'
                    f'Sec-WebSocket-Version: 13\r\n\r\n'
                ).encode('ascii')
                sock.sendall(hs)
                raw_resp = bytearray()
                while not raw_resp.endswith(b'\r\n\r\n'):
                    ch = sock.recv(1)
                    if not ch:
                        break
                    raw_resp.extend(ch)
                head_txt = bytes(raw_resp).decode('ascii', errors='replace')
                self.assertIn('101 Switching Protocols', head_txt)
                self.assertIn(_ws_accept_key(ws_key), head_txt)

                # Receive initial ready frame
                _fin, op, _masked, data = _ws_read_frame(sock)
                self.assertEqual(op, 0x1)
                ready_msg = json.loads(data.decode('utf-8'))
                self.assertEqual(ready_msg['type'], 'ready')
                ws_sid = ready_msg['session_id']

                # Request context over WS
                _ws_send_masked(sock, {'type': 'context', 'query': '报价单', 'budget_tokens': 250})
                _fin, op, _masked, data = _ws_read_frame(sock)
                ctx_msg = json.loads(data.decode('utf-8'))
                self.assertEqual(ctx_msg['type'], 'context_block')
                self.assertLessEqual(ctx_msg['used_tokens'], 250)

                # Start slow turn and trigger WS barge-in
                _ws_send_masked(sock, {
                    'type': 'turn',
                    'session_id': ws_sid,
                    'text': '报价单预算详细进展',
                    'stream_chunk_chars': 10,
                    'chunk_delay_ms': 40,
                })
                time.sleep(0.03)
                _ws_send_masked(sock, {'type': 'barge_in', 'session_id': ws_sid, 'reason': 'ws_stop'})

                saw_barge_ack = False
                saw_interrupted_turn = False
                for _ in range(40):
                    frm = _ws_read_frame(sock)
                    if frm is None:
                        break
                    m = json.loads(frm[3].decode('utf-8'))
                    if m.get('type') == 'barge_in_ack':
                        self.assertLess(m['barge_in_ms'], 5.0)
                        saw_barge_ack = True
                    if m.get('type') == 'turn_result':
                        self.assertTrue(m['interrupted'])
                        saw_interrupted_turn = True
                        break
                self.assertTrue(saw_barge_ack)
                self.assertTrue(saw_interrupted_turn)
            finally:
                sock.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p1_1_t2_scene_override_governance_and_tombstone_blocked(self) -> None:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        scenarios = [
            (
                'scn_tomb', 'tombstoned',
                {
                    'local_private_lock': False,
                    'consent': {'notice_status': 'disclosed_verbal', 'capture_context': 'personal_local'},
                },
            ),
            (
                'scn_lock', 'sealed',
                {
                    'local_private_lock': True,
                    'consent': {'notice_status': 'disclosed_verbal', 'capture_context': 'personal_local'},
                },
            ),
            (
                'scn_decl', 'sealed',
                {
                    'local_private_lock': False,
                    'consent': {'notice_status': 'declined_must_purge', 'capture_context': 'personal_local'},
                },
            ),
            (
                'scn_reg', 'sealed',
                {
                    'local_private_lock': False,
                    'consent': {'notice_status': 'unknown', 'capture_context': 'regulated_restricted'},
                },
            ),
            (
                'scn_reg_top', 'sealed',
                {
                    'local_private_lock': False, 'capture_context': 'regulated_restricted',
                    'consent': {'notice_status': 'unknown'},
                },
            ),
        ]
        for sid, life, gov in scenarios:
            con.execute(
                'INSERT INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, lifecycle, tx_state, scene_type, '
                'scene_type_confidence, primary_device_id, tracks_json, sub_windows_json, governance_json, '
                'l1_cache_key, l1_content_hash, l1_rule_ver, updated_at_ms) '
                "VALUES (?, '2026-12-07', ?, ?, ?, 'complete', 'meeting', 0.9, 'win', '[]', '[]', ?, ?, ?, 'v1', ?)",
                (sid, BASE_UTC_MS, BASE_UTC_MS + 60_000, life, json.dumps(gov), f'ck_{sid}', f'ch_{sid}', BASE_UTC_MS),
            )
        con.commit()

        for sid, _, _ in scenarios:
            prop = twin.propose_action(
                con,
                tier=twin.T2_LOCAL_MUTATE,
                action_type='scene_override',
                payload={'op_type': 'override_type', 'target_scene_id': sid, 'payload': {'scene_type': 'solo_memo'}},
            )
            self.assertEqual(prop['status'], 'pending_approval')
            self.assertFalse(prop['executed'])

            dec = twin.decide_action(con, prop['action_id'], decision='approve', actor='tester')
            self.assertFalse(dec['ok'])
            self.assertTrue(dec['blocked'])
            self.assertFalse(dec['executed'])
            self.assertEqual(dec['status'], 'blocked')

            row_scn = con.execute('SELECT scene_type FROM l1_scenes WHERE scene_id=?', (sid,)).fetchone()
            self.assertEqual(row_scn['scene_type'], 'meeting')
            row_aud = con.execute(
                'SELECT status, executed_at_ms FROM twin_action_audit WHERE action_id=?', (prop['action_id'],)
            ).fetchone()
            self.assertEqual(row_aud['status'], 'blocked')
            self.assertIsNone(row_aud['executed_at_ms'])

        # Cannot disable local_private_lock or grant/weaken notice_status on normal scene
        for bad_gov_payload in (
            {'local_private_lock': False},
            {'local_private_lock': 'false'},
            {'notice_status': 'disclosed_system'},
            {'notice_status': 'unknown'},
        ):
            prop = twin.propose_action(
                con, tier=twin.T2_LOCAL_MUTATE, action_type='scene_override',
                payload={
                    'op_type': 'override_governance', 'target_scene_id': self.scene_id, 'payload': bad_gov_payload,
                },
            )
            dec = twin.decide_action(con, prop['action_id'], decision='approve')
            self.assertTrue(dec['blocked'])
            self.assertFalse(dec['executed'])
            self.assertEqual(dec['status'], 'blocked')

        # Tightening governance (local_private_lock=True) on mutable scene succeeds
        prop_ok = twin.propose_action(
            con, tier=twin.T2_LOCAL_MUTATE, action_type='scene_override',
            payload={
                'op_type': 'override_governance', 'target_scene_id': self.scene_id,
                'payload': {'local_private_lock': True},
            },
        )
        dec_ok = twin.decide_action(con, prop_ok['action_id'], decision='approve')
        self.assertTrue(dec_ok['ok'])
        self.assertTrue(dec_ok['executed'])
        con.close()

    def test_p1_2_ws_fragmented_frames_unmasked_and_invalid_utf8(self) -> None:
        srv = ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, allow_write=False, auth_token=_TEST_TOKEN)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            # 1. Unmasked client frame rejected with 1002
            s1, _ = _ws_connect(port)
            try:
                _ws_send_raw_frame(s1, b'{"type":"ping"}', fin=True, opcode=0x1, masked=False)
                frm = _ws_read_frame(s1)
                self.assertIsNotNone(frm)
                self.assertEqual(frm[1], 0x8)
                self.assertEqual(struct.unpack('!H', frm[3][:2])[0], 1002)
            finally:
                s1.close()

            # 2. Fragmented text frame with interleaved Ping -> Pong -> reassembled response
            s2, _ = _ws_connect(port)
            try:
                msg_bytes = json.dumps({'type': 'ping'}).encode('utf-8')
                _ws_send_raw_frame(s2, msg_bytes[:7], fin=False, opcode=0x1, masked=True)
                _ws_send_raw_frame(s2, b'hi', fin=True, opcode=0x9, masked=True)
                _ws_send_raw_frame(s2, msg_bytes[7:], fin=True, opcode=0x0, masked=True)
                f_pong = _ws_read_frame(s2)
                self.assertEqual(f_pong[1], 0xA)
                self.assertEqual(f_pong[3], b'hi')
                f_msg = _ws_read_frame(s2)
                self.assertEqual(f_msg[1], 0x1)
                self.assertEqual(json.loads(f_msg[3].decode('utf-8'))['type'], 'pong')
            finally:
                s2.close()

            # 3. Unexpected continuation frame -> 1002
            s3, _ = _ws_connect(port)
            try:
                _ws_send_raw_frame(s3, b'orphan', fin=True, opcode=0x0, masked=True)
                frm = _ws_read_frame(s3)
                self.assertEqual(frm[1], 0x8)
                self.assertEqual(struct.unpack('!H', frm[3][:2])[0], 1002)
            finally:
                s3.close()

            # 4. Non-continuation data frame mid-fragment -> 1002
            s4, _ = _ws_connect(port)
            try:
                _ws_send_raw_frame(s4, b'{"type":', fin=False, opcode=0x1, masked=True)
                _ws_send_raw_frame(s4, b'{"type":"ping"}', fin=True, opcode=0x1, masked=True)
                frm = _ws_read_frame(s4)
                self.assertEqual(frm[1], 0x8)
                self.assertEqual(struct.unpack('!H', frm[3][:2])[0], 1002)
            finally:
                s4.close()

            # 5. Invalid UTF-8 -> 1007
            s5, _ = _ws_connect(port)
            try:
                _ws_send_raw_frame(s5, b'\xff\xfe', fin=True, opcode=0x1, masked=True)
                frm = _ws_read_frame(s5)
                self.assertEqual(frm[1], 0x8)
                self.assertEqual(struct.unpack('!H', frm[3][:2])[0], 1007)
            finally:
                s5.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p1_3_duplex_handle_turn_finally_and_ws_broken_pipe(self) -> None:
        eng = dpx.DuplexCopilotEngine(self.db_path, allow_write=False)
        sess = eng.get_or_create_session('sess_err')

        def _boom(_ev: dict) -> None:
            raise RuntimeError('callback_boom')

        with self.assertRaises(RuntimeError):
            eng.handle_turn('报价单', session_id='sess_err', on_event=_boom)
        snap = sess.snapshot()
        self.assertNotEqual(snap['state'], 'speaking')
        self.assertIsNone(snap['active_turn_id'])

        with self.assertRaises(ValueError):
            eng.handle_turn('报价单', session_id='sess_err', budget_tokens='not_an_int')  # type: ignore[arg-type]
        self.assertNotEqual(sess.snapshot()['state'], 'speaking')

        # WS disconnect mid-turn should not leave session stuck or raise uncaught thread errors
        srv = ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, allow_write=False, auth_token=_TEST_TOKEN)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            sock, ready = _ws_connect(port)
            ws_sid = ready['session_id']
            _ws_send_masked(sock, {
                'type': 'turn',
                'session_id': ws_sid,
                'text': '报价单预算详细进展',
                'stream_chunk_chars': 16,
                'chunk_delay_ms': 10,
            })
            time.sleep(0.02)
            sock.close()
            ws_sess = srv.engine.get_or_create_session(ws_sid)
            for _ in range(40):
                if ws_sess.snapshot()['state'] != 'speaking':
                    break
                time.sleep(0.05)
            self.assertNotEqual(ws_sess.snapshot()['state'], 'speaking')
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p1_4_http_keepalive_desync_negative_cl_and_timeout(self) -> None:
        srv = ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, allow_write=False, auth_token=_TEST_TOKEN)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            head = f'POST /v1/turn HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {_TEST_TOKEN}\r\n'
            for req_bytes in (
                f'{head}Content-Length: -5\r\n\r\n'.encode('ascii'),
                f'{head}Content-Length: 3000000\r\n\r\nxxxx'.encode('ascii'),
                f'{head}Content-Length: 4\r\n\r\n{{bad'.encode('ascii'),
            ):
                with socket.create_connection(('127.0.0.1', port), timeout=5) as s:
                    s.sendall(req_bytes)
                    chunks = bytearray()
                    while True:
                        part = s.recv(4096)
                        if not part:
                            break
                        chunks.extend(part)
                    resp_txt = chunks.decode('utf-8', errors='replace')
                    self.assertIn('400 Bad Request', resp_txt)
                    self.assertIn('Connection: close', resp_txt)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p1_5_single_cjk_char_query_and_like_terms(self) -> None:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        sdb.rename_speaker(con, 'spk:win:2', '赵总')
        con.execute(
            "INSERT INTO memory_facts (fact_id, fact_key, fact_type, subject_ref, predicate, object_value, "
            "valid_from_ms, valid_to_ms, recorded_at_ms, status, confidence, privacy_scope, source_scene_id, "
            "source_item_id, evidence_json, meta_json, updated_at_ms) "
            "VALUES ('mf_zhang', 'fk_zhang', 'decision', 'spk:win:2', 'contact', '赵总确认二档报价单', ?, NULL, ?, "
            "'active', 0.9, 'personal_local', ?, 'i1', '[]', '{}', ?)",
            (BASE_UTC_MS, BASE_UTC_MS, self.scene_id, BASE_UTC_MS),
        )
        sem_schema.rebuild_facts_fts(con)
        con.commit()
        con.close()

        ro = rq.open_ro(self.db_path)
        try:
            snap = twin.build_three_layer_memory(ro, query='赵', strict_query=True)
            self.assertGreaterEqual(len(snap['episodic']), 1)
            self.assertGreaterEqual(len(snap['semantic']['facts']), 1)
            self.assertGreaterEqual(len(snap['semantic']['open_commitments']), 1)

            draft = twin.draft_reply_as_twin(ro, '赵')
            self.assertEqual(draft['grounding_status'], 'grounded')

            # Multi-term exact FTS + like_terms AND filtering
            snap_both = twin.build_three_layer_memory(ro, query='赵 报价单', strict_query=True)
            self.assertGreaterEqual(len(snap_both['semantic']['facts']), 1)
            self.assertTrue(any('赵' in f['object_value'] for f in snap_both['semantic']['facts']))

            # When single CJK term does not co-occur, exact stage with like_terms filters it out
            # (and fallback relaxed only fires if exact returns 0; check no fact falsely contains '猫')
            snap_miss_single = twin.build_three_layer_memory(ro, query='猫', strict_query=True)
            self.assertEqual(len(snap_miss_single['episodic']), 0)
            self.assertEqual(len(snap_miss_single['semantic']['facts']), 0)
        finally:
            ro.close()

    def test_the_deployed_layout_runs(self) -> None:
        """On WIN the ingest modules and the scheduled scripts lie in bin/, with the packages in folders beside them."""
        repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
        with tempfile.TemporaryDirectory() as td:
            bin_dir = os.path.join(td, 'bin')
            skip = shutil.ignore_patterns('test_*', '__pycache__')
            shutil.copytree(os.path.join(repo, 'core', 'ingest'), bin_dir, ignore=skip)
            for src in ('win_scheduler', 'cf_inbox'):
                shutil.copytree(os.path.join(repo, 'adapters', src), bin_dir, ignore=skip, dirs_exist_ok=True)
            for pkg in ('semantic', 'gateway', 'vault'):
                shutil.copytree(os.path.join(repo, 'core', pkg), os.path.join(bin_dir, pkg), ignore=skip)
            for pkg in ('edge_sensors', 'hyprland_sensor', 'scout_import'):
                shutil.copytree(
                    os.path.join(repo, 'adapters', pkg), os.path.join(bin_dir, 'adapters', pkg), ignore=skip
                )

            env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'} | {'REENG_DATA': self.tmp.name}
            scheduled = (
                'semantic_tick, inbox_pull, mcp_gateway, vault_backup, proactive_digest, proactive_meeting_watcher'
            )
            out = []
            for args in (
                ['reeng_ingest.py', 'context-block', '--q', '报价单', '--json'],
                [os.path.join('gateway', 'reeng_mcp.py'), '--help'],
                ['-c', f'import {scheduled}'],
            ):
                proc = subprocess.run(
                    [sys.executable, *args], cwd=bin_dir, env=env, capture_output=True, text=True, timeout=30
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                out.append(proc.stdout)
            self.assertTrue(json.loads(out[0])['ok'])

    def test_p2_1_lone_surrogate_queries(self) -> None:
        ro = rq.open_ro(self.db_path)
        try:
            snap = twin.build_three_layer_memory(ro, query='报价单\ud800')
            self.assertTrue(snap['ok'])
            snap_only = twin.build_three_layer_memory(ro, query='\ud800')
            self.assertTrue(snap_only['ok'])
            cb = ctx_bus.build_context_block(ro, query='报价单\udfff', budget_tokens=200)
            self.assertTrue(cb['ok'])
            dr = twin.draft_reply_as_twin(ro, '报价单\ud800')
            self.assertEqual(dr['grounding_status'], 'grounded')
            with self.assertRaises(ValueError):
                twin.draft_reply_as_twin(ro, '\ud800')
        finally:
            ro.close()

    def test_p2_2_budget_tokens_zero_and_small_budgets(self) -> None:
        ro = rq.open_ro(self.db_path)
        try:
            with self.assertRaises(ValueError):
                ctx_bus.build_context_block(ro, query='报价单', budget_tokens=0)
            with self.assertRaises(ValueError):
                twin.draft_reply_as_twin(ro, '报价单', budget_tokens=0)
            cb50 = ctx_bus.build_context_block(ro, query='报价单', budget_tokens=50)
            self.assertLessEqual(cb50['used_tokens'], 50)
            dr50 = twin.draft_reply_as_twin(ro, '报价单', budget_tokens=50)
            self.assertLessEqual(dr50['estimated_tokens'], 50)
        finally:
            ro.close()

        srv = ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, allow_write=False, auth_token=_TEST_TOKEN)
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            st, _ = _http_json('GET', f'{base}/v1/context-block?q=test&budget_tokens=0')
            self.assertEqual(st, 400)
            st2, _ = _http_json('POST', f'{base}/v1/twin/draft', {'prompt': '报价单', 'budget_tokens': 0})
            self.assertEqual(st2, 400)
            st3, _ = _http_json('POST', f'{base}/v1/turn', {'text': '报价单', 'budget_tokens': 0})
            self.assertEqual(st3, 400)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_p2_3_sse_max_events_zero_audit_clamp_async_wb_and_cli_ro_twin(self) -> None:
        srv = ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, allow_write=False, auth_token=_TEST_TOKEN)
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            t0 = time.monotonic()
            with _DIRECT_OPENER.open(f'{base}/v1/events?session_id=sse_zero&max_events=0', timeout=3) as resp:
                sse_txt = resp.read().decode('utf-8')
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertIn('event: session', sse_txt)

            st, aud = _http_json('GET', f'{base}/v1/twin/audit?limit=9999')
            self.assertEqual(st, 200)
            self.assertTrue(aud['ok'])
            st2, aud2 = _http_json('GET', f'{base}/v1/twin/audit?limit=0')
            self.assertEqual(st2, 200)
            self.assertTrue(aud2['ok'])
        finally:
            srv.shutdown()
            srv.server_close()

        eng_rw = dpx.DuplexCopilotEngine(self.db_path, allow_write=True)
        res_wb = eng_rw.handle_turn('异步写回测试节点P23', writeback=True, async_writeback=True)
        self.assertEqual(res_wb['writeback']['status'], 'queued_async')
        eng_rw.flush_writebacks()

        # CLI RO twin subcommands & non-dict propose payload validation
        ingest_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'ingest'))
        env = dict(os.environ)
        env['REENG_DATA'] = self.tmp.name
        for sub in ('persona', 'memory', 'draft', 'audit'):
            proc = subprocess.run(
                [sys.executable, os.path.join(ingest_dir, 'reeng_ingest.py'), 'twin', sub, '--q', '报价单'],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(json.loads(proc.stdout)['ok'])

        proc_bad = subprocess.run(
            [sys.executable, os.path.join(ingest_dir, 'reeng_ingest.py'), 'twin', 'propose', '--payload', '["bad"]'],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc_bad.returncode, 2)


if __name__ == '__main__':
    unittest.main()
