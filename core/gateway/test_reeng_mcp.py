"""test_reeng_mcp.py — JSON-RPC 2.0 MCP Server tests (stdio, cloud profile, and Streamable HTTP /mcp)."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

_CORE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_INGEST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'ingest'))
for _p in (_CORE_DIR, _INGEST_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_fts as rfts
import reeng_ingest as ri
from semantic import l1_engine as l1
from semantic import l2_engine as l2
from semantic import l3_engine as l3
from semantic import semantic_db as sdb

from gateway.realtime_api import ReEngRealtimeServer, load_auth_token, load_auth_tokens
from gateway.reeng_mcp import (
    _CLOUD_PERMITTED_WRITE_TOOLS,
    _CLOUD_READ_TOOL_NAMES,
    SERVER_INFO,
    ReEngMCPServer,
    _sanitize_cloud_value,
)

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_req(
    method: str,
    url: str,
    payload: object | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8') if payload is not None else None
    hdrs = dict(headers or {})
    if data is not None and 'Content-Type' not in hdrs:
        hdrs['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with _DIRECT_OPENER.open(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        with err:
            body = err.read()
            return err.code, {k.lower(): v for k, v in err.headers.items()}, body


def _raw_http(
    port: int,
    method: str,
    target: str,
    body: bytes = b'',
    headers: tuple[tuple[str, str], ...] = (),
    host: str = '127.0.0.1',
) -> tuple[int, list[str], bytes]:
    """One request over a bare socket, so repeated headers go out as written and response header lines come back
    exactly as the server wrote them (http.client would merge or reject them)."""
    lines = [f'{method} {target} HTTP/1.1', 'Host: x', f'Content-Length: {len(body)}', 'Connection: close']
    lines += [f'{k}: {v}' for k, v in headers]
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1') + body)
        out = b''
        while chunk := sock.recv(65536):
            out += chunk
    head, _, resp_body = out.partition(b'\r\n\r\n')
    head_lines = head.decode('latin-1').split('\r\n')
    return int(head_lines[0].split(' ')[1]), head_lines[1:], resp_body


BASE_UTC_MS = 1796601600_000  # 2026-12-07T00:00:00Z


class _StubLLM:
    model_tag = 'inkling-2-mini'
    backend_tag = 'llama.cpp-win-cuda'

    def extract_json(self, **kwargs):
        return {
            'data': {
                'title': '季度报价同步会',
                'topics': ['报价单', '交付'],
                'summary_bullets': [{'text': '敲定周五前发出报价单', 'evidence_indices': [1]}],
                'participants': [
                    {'speaker_ref': 'spk:self', 'display_name': '我', 'role_hint': None, 'confidence_grade': 'high'}
                ],
                'decisions': [{
                    'statement': '采用二档报价', 'rationale': None, 'decided_by': ['spk:self'], 'scope': '报价',
                    'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'commitments': [{
                    'promisor': 'spk:self', 'promisee': 'spk:win:2', 'direction': 'i_owe', 'what': '发报价单',
                    'due_raw': '周五前', 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'action_items': [{
                    'title': '发送报价单邮件', 'owner_ref': 'spk:self', 'owner_name': '我', 'due_raw': '周五前',
                    'priority_hint': 'high', 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'open_questions': [],
                'entities': [{
                    'kind': 'term', 'canonical_name': '报价单', 'surface_forms': ['报价单'],
                    'suspected_asr_variants': [], 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
            },
            'usage': {'prompt_tokens': 100, 'completion_tokens': 80},
            'elapsed_ms': 120,
            'model_id': self.model_tag,
            'backend_tag': self.backend_tag,
        }


class ReEngMCPTests(unittest.TestCase):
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
        # Work call utterances
        con.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, "
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, "
            "updated_at_ms) "
            "VALUES ('u1', 'desktop_win', 'win', 'b1', 'mic', ?, ?, 'exact', '周五前把报价单发给你', "
            "'周五前把报价单发给你', 'win:1', 'spk:self', 0.9, ?)",
            (BASE_UTC_MS + 100_000, BASE_UTC_MS + 105_000, BASE_UTC_MS + 105_000),
        )
        con.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, "
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, "
            "updated_at_ms) "
            "VALUES ('u2', 'desktop_win', 'win', 'b1', 'sys', ?, ?, 'exact', '好的收到谢谢', '好的收到谢谢', "
            "'win:2', 'spk:win:2', 0.85, ?)",
            (BASE_UTC_MS + 108_000, BASE_UTC_MS + 112_000, BASE_UTC_MS + 112_000),
        )
        con.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, "
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, "
            "updated_at_ms) "
            "VALUES ('u3', 'desktop_win', 'win', 'b1', 'mic', ?, ?, 'exact', '还有问题随时沟通', "
            "'还有问题随时沟通', 'win:1', 'spk:self', 0.9, ?)",
            (BASE_UTC_MS + 115_000, BASE_UTC_MS + 119_000, BASE_UTC_MS + 119_000),
        )
        # Screen span
        con.execute(
            "INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, capture_kind, start_ms, "
            "end_ms, app_name, window_title, domain, category, text_source, text_raw, text_clean, redacted, meta_json, "
            "updated_at_ms) "
            "VALUES ('sp_ui:1', 'desktop_ui', 'win', 'b1', 'ui_event', ?, ?, 'chrome.exe', '项目报价单核对', "
            "'docs.local', 'browser', 'accessibility', '报价单内容', '报价单内容', 0, '{}', ?)",
            (BASE_UTC_MS + 100_000, BASE_UTC_MS + 120_000, BASE_UTC_MS + 120_000),
        )
        rfts.rebuild_fts(con)

        # Build L1 + L2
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
        con.commit()
        con.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _call(self, srv: ReEngMCPServer, name: str, args: dict) -> dict:
        resp = srv.handle_message(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}}
        )
        self.assertIn('result', resp)
        self.assertFalse(resp['result']['isError'])
        return json.loads(resp['result']['content'][0]['text'])

    def test_mcp_readonly_tools_and_write_protection(self) -> None:
        ro = ReEngMCPServer(self.db_path, allow_write=False)

        init = ro.handle_message({'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {}})
        self.assertEqual(init['result']['serverInfo']['name'], 'reeng-mcp')
        self.assertIsNone(ro.handle_message({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
        self.assertEqual(ro.handle_message({'jsonrpc': '2.0', 'id': 2, 'method': 'ping'})['result'], {})

        tlist = ro.handle_message({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'})['result']['tools']
        names = {t['name'] for t in tlist}
        self.assertEqual(len(names), 25)
        self.assertIn('reeng_screen_ocr', names)
        self.assertIn('reeng_evidence_context', names)
        self.assertIn('reeng_speakers', names)
        self.assertIn('reeng_scene_speaker_samples', names)
        self.assertIn('reeng_proactive_feed', names)
        self.assertNotIn('reeng_apply_override', names)
        self.assertNotIn('reeng_twin_propose_action', names)
        self.assertNotIn('reeng_vault_export', names)
        self.assertIn('reeng_memory_facts', names)
        self.assertIn('reeng_pre_meeting_brief', names)
        self.assertIn('reeng_daily_report', names)
        self.assertIn('reeng_export_team_minutes', names)
        self.assertIn('reeng_speaker_claims', names)
        self.assertIn('reeng_context_block', names)
        self.assertIn('reeng_twin_persona', names)
        self.assertIn('reeng_twin_draft', names)
        self.assertIn('reeng_vault_verify', names)
        self.assertIn('reeng_recompute_plan', names)
        self.assertIn('reeng_recompute_runs', names)

        # Write tool rejected in RO mode
        err = ro.handle_message({
            'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
            'params': {'name': 'reeng_apply_override', 'arguments': {'op_type': 'review_l2_item', 'payload': {}}},
        })
        self.assertEqual(err['error']['code'], -32601)
        err2 = ro.handle_message({
            'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
            'params': {'name': 'reeng_review_vocab', 'arguments': {'candidate_id': 'v1', 'action': 'approve'}},
        })
        self.assertEqual(err2['error']['code'], -32601)
        err3 = ro.handle_message({
            'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call',
            'params': {
                'name': 'reeng_twin_propose_action',
                'arguments': {'tier': 'T2_LOCAL_MUTATE', 'action_type': 'vocab_review'},
            },
        })
        self.assertEqual(err3['error']['code'], -32601)

        # All 7 read tools succeed
        s_all = self._call(ro, 'reeng_search', {'query': '报价单', 'scope': 'all'})
        self.assertGreaterEqual(s_all['count'], 2)
        self.assertEqual(s_all['semantic_count'], 1)

        s_sem = self._call(ro, 'reeng_search', {'query': '报价单', 'scope': 'semantic'})
        self.assertEqual(s_sem['count'], 1)

        day_s = self._call(ro, 'reeng_day_scenes', {'date': '2026-12-07'})
        self.assertEqual(day_s['count'], 1)

        det = self._call(ro, 'reeng_scene_detail', {'scene_id': self.scene_id})
        self.assertEqual(det['l2']['title'], '季度报价同步会')

        rad = self._call(ro, 'reeng_commitments_radar', {'direction': 'i_owe'})
        self.assertEqual(rad['commitments_count'], 1)

        scr = self._call(ro, 'reeng_screen_summary', {'date': '2026-12-07'})
        self.assertEqual(scr['total_spans'], 1)

        tl = self._call(ro, 'reeng_timeline', {'from_iso': '2026-12-07T00:00:00Z', 'to_iso': '2026-12-07T23:59:59Z'})
        self.assertEqual(tl['counts']['total_utterances'], 3)

        st = self._call(ro, 'reeng_status', {})
        self.assertEqual(st['semantic']['scenes_total'], 1)

        # Phase 2 RO tools
        mf = self._call(ro, 'reeng_memory_facts', {'status': 'all'})
        self.assertTrue(mf['ok'])
        pmb = self._call(ro, 'reeng_pre_meeting_brief', {'project': '报价'})
        self.assertIn('会前 10 秒简报', pmb['markdown'])
        drep = self._call(ro, 'reeng_daily_report', {'mode': 'daily', 'date': '2026-12-07'})
        self.assertTrue(drep['ok'])
        morn = self._call(ro, 'reeng_daily_report', {'mode': 'morning', 'date': '2026-12-07'})
        self.assertTrue(morn['ok'])
        tmin = self._call(ro, 'reeng_export_team_minutes', {'date': '2026-12-07'})
        self.assertTrue(tmin['ok'])
        claims = self._call(ro, 'reeng_speaker_claims', {'status': 'pending'})
        self.assertEqual(claims['count'], 0)
        spks = self._call(ro, 'reeng_speakers', {})
        self.assertTrue(spks['ok'])
        self.assertTrue(any(s['speaker_ref'] == 'spk:win:2' for s in spks['speakers']))

        # Phase 3 RO tools
        cb = self._call(ro, 'reeng_context_block', {'query': '报价单', 'budget_tokens': 400})
        self.assertTrue(cb['ok'])
        self.assertLessEqual(cb['used_tokens'], 400)
        self.assertGreaterEqual(cb['items_count'], 1)
        pers = self._call(ro, 'reeng_twin_persona', {'query': '报价单'})
        self.assertTrue(pers['ok'])
        self.assertIn('semantic', pers['memory'])
        dr = self._call(ro, 'reeng_twin_draft', {'prompt': '总结报价单进展'})
        self.assertTrue(dr['ok'])
        self.assertFalse(dr['external_executed'])

        # Explicit budget_tokens=0 must fail validation rather than defaulting to 1200/900
        for tname, targs in (
            ('reeng_context_block', {'query': '报价单', 'budget_tokens': 0}),
            ('reeng_twin_draft', {'prompt': '总结报价单进展', 'budget_tokens': 0}),
        ):
            r_err = ro.handle_message(
                {'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call', 'params': {'name': tname, 'arguments': targs}}
            )
            self.assertTrue(r_err['result']['isError'])

    def test_mcp_write_mode_idempotent_mutations(self) -> None:
        rw = ReEngMCPServer(self.db_path, allow_write=True)
        tlist = rw.handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']
        self.assertEqual(len(tlist), 35)

        r1 = self._call(rw, 'reeng_apply_override', {
            'op_type': 'review_l2_item',
            'target_scene_id': self.scene_id,
            'override_id': 'ovr_fixed_1',
            'payload': {'item_id': 'cmt_01', 'review_state': 'confirmed', 'status': 'done'},
        })
        self.assertTrue(r1['inserted'])
        r2 = self._call(rw, 'reeng_apply_override', {
            'op_type': 'review_l2_item',
            'target_scene_id': self.scene_id,
            'override_id': 'ovr_fixed_1',
            'payload': {'item_id': 'cmt_01', 'review_state': 'confirmed', 'status': 'done'},
        })
        self.assertFalse(r2['inserted'])

        ren = self._call(rw, 'reeng_rename_speaker', {'speaker_ref': 'spk:win:2', 'display_name': '钱总'})
        self.assertEqual(ren['display_name'], '钱总')
        rad = self._call(rw, 'reeng_commitments_radar', {'status': 'all', 'person': '钱总'})
        self.assertEqual(rad['commitments_count'], 1)

        # Phase 2 RW tools: resolve speaker claim & review vocab
        c_rw = sqlite3.connect(self.db_path)
        c_rw.execute(
            "INSERT INTO speaker_claim_candidates VALUES ('spkc_t1', 'win:9', 'spk:win:9', '赵六', NULL, "
            "'meeting_title_1on1', 0.85, 1, '[]', 'pending', ?, ?)",
            (BASE_UTC_MS, BASE_UTC_MS),
        )
        c_rw.execute(
            "INSERT INTO vocab_candidates VALUES ('voc_t1', 'ReEngGraph', 'project', 'bias_only', '', "
            "'pending_review', 2, 2, '[]', 2.0, ?, ?, 'local_only', ?)",
            (BASE_UTC_MS, BASE_UTC_MS, BASE_UTC_MS),
        )
        c_rw.commit()
        c_rw.close()

        cl_res = self._call(rw, 'reeng_resolve_speaker_claim', {'candidate_id': 'spkc_t1', 'approve': True})
        self.assertEqual(cl_res['status'], 'approved')
        vr_res = self._call(rw, 'reeng_review_vocab', {'candidate_id': 'voc_t1', 'action': 'approve'})
        self.assertEqual(vr_res['status'], 'approved')

        # Phase 3 RW tools: fail-closed T3 blocked + T2 pending -> approve
        t3 = self._call(rw, 'reeng_twin_propose_action', {
            'tier': 'T3_EXTERNAL_EXEC',
            'action_type': 'send_email',
            'payload': {'to': 'ext@example.com'},
        })
        self.assertFalse(t3['ok'])
        self.assertTrue(t3['blocked'])
        self.assertFalse(t3['executed'])
        t3_dec = self._call(rw, 'reeng_twin_decide_action', {
            'action_id': t3['action_id'],
            'decision': 'approve',
        })
        self.assertTrue(t3_dec['blocked'])
        self.assertFalse(t3_dec['executed'])

        t2 = self._call(rw, 'reeng_twin_propose_action', {
            'tier': 'T2_LOCAL_MUTATE',
            'action_type': 'speaker_rename',
            'payload': {'speaker_ref': 'spk:win:2', 'display_name': '孙总'},
        })
        self.assertEqual(t2['status'], 'pending_approval')
        t2_ok = self._call(rw, 'reeng_twin_decide_action', {'action_id': t2['action_id'], 'decision': 'approve'})
        self.assertEqual(t2_ok['status'], 'executed')
        self.assertTrue(t2_ok['executed'])

    def _insert_locked_private_scene(self) -> str:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        locked_sid = 'scn_private_locked_1'
        gov = {
            'local_private_lock': True,
            'consent': {'notice_status': 'disclosed_verbal', 'capture_context': 'personal_local'},
        }
        con.execute(
            'INSERT INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, lifecycle, tx_state, scene_type, '
            'scene_type_confidence, primary_device_id, tracks_json, sub_windows_json, governance_json, l1_cache_key, '
            'l1_content_hash, l1_rule_ver, updated_at_ms) '
            "VALUES (?, '2026-12-07', ?, ?, 'sealed', 'complete', 'meeting', 0.9, 'win', '[]', '[]', ?, 'ck_priv', "
            "'ch_priv', 'v1', ?)",
            (locked_sid, BASE_UTC_MS + 500_000, BASE_UTC_MS + 560_000, json.dumps(gov), BASE_UTC_MS + 560_000),
        )
        priv_payload = {
            'title': '私密薪酬讨论会',
            'topics': ['薪酬机密'],
            'summary_bullets': [{
                'item_id': 'b_p1', 'text': '机密密钥 sk-1234567890abcdefghijklmnop 路径 D:\\secret\\plan.txt',
                'evidence_refs': [{'quote_exact': '绝密原话内容'}],
            }],
            'decisions': [
                {'item_id': 'd_p1', 'statement': '私密薪酬方案不公开', 'evidence_refs': [{'quote_exact': '绝密原话'}]}
            ],
            'commitments': [{
                'item_id': 'c_p1', 'promisor': 'spk:self', 'promisee': 'spk:win:2', 'direction': 'i_owe',
                'status': 'open', 'what': '发私密薪酬表', 'evidence_refs': [{'quote_exact': '绝密原话'}],
            }],
            'action_items': [{'item_id': 'a_p1', 'title': '整理私密薪酬表', 'status': 'open', 'evidence_refs': []}],
            'open_questions': [],
            'entities': [],
        }
        con.execute(
            'INSERT INTO l2_extractions (scene_id, l2_cache_key, extraction_mode, extraction_status, is_active, '
            'model_id, prompt_ver, policy_ver, payload_json, l3_exportable, generated_at_ms) '
            "VALUES (?, 'l2ck_priv', 'default', 'ok', 1, 'inkling-2-mini', 'v1', 'v1', ?, 0, ?)",
            (locked_sid, json.dumps(priv_payload, ensure_ascii=False), BASE_UTC_MS + 561_000),
        )
        # Inject an inline secret & local path into the normal scene's L2 summary bullet to verify cloud scrubbing
        row_norm = con.execute(
            'SELECT l2_cache_key, payload_json FROM l2_extractions WHERE scene_id=? AND is_active=1', (self.scene_id,)
        ).fetchone()
        norm_p = json.loads(row_norm['payload_json'])
        norm_p['summary_bullets'][0]['text'] += ' 参考 D:\\secret\\quote.xlsx token sk-1234567890abcdefghijklmnop'
        con.execute(
            'UPDATE l2_extractions SET payload_json=? WHERE scene_id=? AND l2_cache_key=?',
            (json.dumps(norm_p, ensure_ascii=False), self.scene_id, row_norm['l2_cache_key']),
        )
        l3.distill_l3_memory(con, since_days=30, scene_ids=[self.scene_id], now_ms=BASE_UTC_MS + 905_000)
        con.execute(
            "INSERT INTO memory_facts (fact_id, fact_key, fact_type, subject_ref, predicate, object_value, "
            "valid_from_ms, valid_to_ms, recorded_at_ms, status, confidence, privacy_scope, source_scene_id, "
            "source_item_id, evidence_json, meta_json, updated_at_ms) "
            "VALUES ('mf_priv', 'fk_priv', 'decision', 'spk:self', 'salary', '私密薪酬表不外传', ?, NULL, ?, "
            "'active', 0.9, 'personal_local', ?, 'd_p1', '[]', '{}', ?)",
            (BASE_UTC_MS + 560_000, BASE_UTC_MS + 561_000, locked_sid, BASE_UTC_MS + 561_000),
        )
        rfts.rebuild_fts(con)
        from semantic import schema as sem_schema
        sem_schema.rebuild_l2_fts(con)
        sem_schema.rebuild_facts_fts(con)
        con.commit()
        con.close()
        return locked_sid

    def test_cloud_answers_leave_out_what_every_row_repeats(self) -> None:
        cloud, local = ReEngMCPServer(self.db_path, profile='cloud'), ReEngMCPServer(self.db_path)

        def scene(srv: ReEngMCPServer) -> dict:
            return self._call(srv, 'reeng_day_scenes', {'date': '2026-12-07'})['scenes'][0]

        full, lean = scene(local), scene(cloud)
        left_out = {'lifecycle', 'tx_state', 'start_ms', 'end_ms', 'spans_midnight', 'scene_type_confidence'}
        self.assertLessEqual(left_out, set(full))
        self.assertFalse(left_out & set(lean))
        self.assertEqual((lean['title'], lean['start_iso']), (full['title'], full['start_iso']))

        # An unusual value says something, so it is shown
        con = sqlite3.connect(self.db_path)
        con.execute("UPDATE l1_scenes SET lifecycle = 'edited', has_user_commentary = 1")
        con.commit()
        con.close()
        lean = scene(cloud)
        self.assertEqual((lean['lifecycle'], lean['has_user_commentary']), ('edited', True))

        def ref(uid: str, scene_id: str) -> dict:
            return {'scene_id': scene_id, 'utterance_id': uid, 'quote_hash': 'h'}

        fact = {'fact_id': 'f1', 'fact_key': 'k', 'source_scene_id': 's1', 'confidence': 0.9}
        self.assertEqual(
            _sanitize_cloud_value({
                **fact, 'meta': {'confidence': 0.9, 'due_raw': '周五', 'scope': None},
                'evidence': [ref('u1', 's1'), ref('u2', 's2')],
            }),
            {
                'fact_id': 'f1', 'source_scene_id': 's1', 'confidence': 0.9, 'meta': {'due_raw': '周五'},
                'evidence': [{'utterance_id': 'u1'}, {'scene_id': 's2', 'utterance_id': 'u2'}],
            },
        )

    def test_cloud_profile_tool_allowlist_and_privacy_isolation(self) -> None:
        locked_sid = self._insert_locked_private_scene()

        with self.assertRaises(ValueError):
            ReEngMCPServer(self.db_path, profile='cloud', allow_write=True)

        cloud = ReEngMCPServer(self.db_path, profile='cloud')

        # Protocol version negotiation
        init_25 = cloud.handle_message(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}
        )
        self.assertEqual(init_25['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(init_25['result']['serverInfo']['profile'], 'cloud')
        init_24 = cloud.handle_message(
            {'jsonrpc': '2.0', 'id': 2, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}}
        )
        self.assertEqual(init_24['result']['protocolVersion'], '2024-11-05')

        # Only cloud-safe read tools exposed
        tlist = cloud.handle_message({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'})['result']['tools']
        names = {t['name'] for t in tlist}
        self.assertEqual(names, set(_CLOUD_READ_TOOL_NAMES))
        for forbidden in (
            'reeng_vault_verify', 'reeng_recompute_plan', 'reeng_timeline', 'reeng_screen_summary',
            'reeng_apply_override',
        ):
            err = cloud.handle_message(
                {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': forbidden, 'arguments': {}}}
            )
            self.assertEqual(err['error']['code'], -32601)

        # A locked scene appears in none of the tools that read scenes
        day_s = self._call(cloud, 'reeng_day_scenes', {'date': '2026-12-07'})
        self.assertEqual([s['scene_id'] for s in day_s['scenes']], [self.scene_id])

        det_locked = self._call(cloud, 'reeng_scene_detail', {'scene_id': locked_sid, 'include_utterances': True})
        self.assertFalse(det_locked['ok'])
        self.assertTrue(det_locked['blocked'])

        det_ok = self._call(cloud, 'reeng_scene_detail', {'scene_id': self.scene_id, 'include_utterances': True})
        self.assertTrue(det_ok['ok'])
        self.assertEqual(det_ok['utterances'], [])
        bullet_txt = det_ok['l2']['summary_bullets'][0]['text']
        self.assertNotIn('sk-1234567890abcdefghijklmnop', bullet_txt)
        self.assertNotIn('D:\\secret\\quote.xlsx', bullet_txt)
        refs = det_ok['l2']['summary_bullets'][0]['evidence_refs']
        self.assertEqual(refs, [
            {'utterance_id': 'u1', 'start_ms': BASE_UTC_MS + 100_000, 'speaker_ref': 'spk:self'},
        ])
        local = self._call(ReEngMCPServer(self.db_path), 'reeng_scene_detail', {'scene_id': self.scene_id})
        self.assertIn('quote_hash', local['l2']['summary_bullets'][0]['evidence_refs'][0])
        minutes = self._call(cloud, 'reeng_export_team_minutes', {'date': '2026-12-07'})
        self.assertEqual(set(minutes['minutes'][0]['summary_bullets'][0]['anchors'][0]), {'time_range', 'start_ms'})

        # Cloud search forces semantic scope and excludes locked scenes & L0 screen/audio
        srch_priv = self._call(cloud, 'reeng_search', {'query': '薪酬', 'scope': 'all'})
        self.assertEqual(srch_priv['count'], 0)
        srch_ok = self._call(cloud, 'reeng_search', {'query': '报价单', 'scope': 'all'})
        self.assertEqual(srch_ok['count'], 1)
        self.assertNotIn('semantic_items', srch_ok)
        self.assertEqual(
            (srch_ok['requested_scope'], srch_ok['effective_scope'], srch_ok['downgraded']), ('all', 'semantic', True)
        )
        self.assertIn('reeng_evidence_context', srch_ok['notice'])
        for srv, scope, key in ((cloud, 'semantic', 'count'), (ReEngMCPServer(self.db_path), 'all', 'semantic_count')):
            for day, hits in (('2026-12-07', 1), ('2026-12-08', 0)):
                found = self._call(
                    srv, 'reeng_search', {'query': '报价单', 'scope': scope, 'date_from': day, 'date_to': day}
                )
                self.assertEqual(found[key], hits, (scope, day))
        srch_sem = self._call(cloud, 'reeng_search', {'query': '报价单', 'scope': 'semantic'})
        self.assertEqual(
            (srch_sem['requested_scope'], srch_sem['effective_scope'], srch_sem['downgraded']),
            ('semantic', 'semantic', False),
        )
        self.assertNotIn('notice', srch_sem)

        # Commitments radar & memory facts exclude locked scene
        rad = self._call(cloud, 'reeng_commitments_radar', {'status': 'open'})
        self.assertTrue(all(c['scene_id'] != locked_sid for c in rad['commitments']))
        mf = self._call(cloud, 'reeng_memory_facts', {'status': 'all'})
        self.assertTrue(all(f['source_scene_id'] != locked_sid for f in mf['facts']))

        # Daily report omits screen apps and locked scene
        drep = self._call(cloud, 'reeng_daily_report', {'mode': 'daily', 'date': '2026-12-07'})
        self.assertEqual(drep['top_screen_apps'], [])
        self.assertNotIn('私密薪酬', drep['markdown'])

        # Context block omits L0 utterances/screen and locked scene
        cb = self._call(cloud, 'reeng_context_block', {'query': '报价单', 'budget_tokens': 400})
        self.assertTrue(cb['ok'])
        self.assertEqual(cb['rrf_sources']['l0_utterance'], 0)
        self.assertEqual(cb['rrf_sources']['l0_screen'], 0)
        self.assertNotIn('私密薪酬', cb['block_text'])

        # A draft from the cloud cites facts and scenes, never raw transcript lines (「收到」 is only in the transcript)
        self.assertEqual(self._call(cloud, 'reeng_twin_draft', {'prompt': '收到谢谢'})['evidence_refs'], [])
        local_draft = self._call(ReEngMCPServer(self.db_path), 'reeng_twin_draft', {'prompt': '收到谢谢'})
        self.assertIn('l0_utterance', [r['kind'] for r in local_draft['evidence_refs']])

        # reeng_scene_speaker_samples: blocks locked scenes, returns bounded sanitized snippets on normal scenes
        samp_locked = self._call(cloud, 'reeng_scene_speaker_samples', {'scene_id': locked_sid})
        self.assertFalse(samp_locked['ok'])
        self.assertTrue(samp_locked['blocked'])

        # Inject a complaint utterance and a secret utterance into normal scene to verify cloud filtering & scrubbing
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, "
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, "
            "updated_at_ms) "
            "VALUES ('u_comp', 'desktop_win', 'win', 'b1', 'sys', ?, ?, 'exact', '私下说这个流程真坑别往外传', "
            "'私下说这个流程真坑别往外传', 'win:2', 'spk:win:2', 0.9, ?)",
            (BASE_UTC_MS + 120_000, BASE_UTC_MS + 125_000, BASE_UTC_MS + 125_000),
        )
        con.execute(
            "INSERT INTO l1_scene_utterances (scene_id, utterance_id, local_idx, track_role, effective_speaker_ref, "
            "speaker_interpolated) "
            "VALUES (?, 'u_comp', 4, 'primary', 'spk:win:2', 0)",
            (self.scene_id,),
        )
        con.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, "
            "end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, "
            "updated_at_ms) "
            "VALUES ('u_sec', 'desktop_win', 'win', 'b1', 'sys', ?, ?, 'exact', "
            "'我负责KPI方案看 D:\\secret\\kpi.xlsx 密钥 sk-1234567890abcdefghijklmnop', '我负责KPI方案看 "
            "D:\\secret\\kpi.xlsx 密钥 sk-1234567890abcdefghijklmnop', 'win:2', 'spk:win:2', 0.9, ?)",
            (BASE_UTC_MS + 126_000, BASE_UTC_MS + 131_000, BASE_UTC_MS + 131_000),
        )
        con.execute(
            "INSERT INTO l1_scene_utterances (scene_id, utterance_id, local_idx, track_role, effective_speaker_ref, "
            "speaker_interpolated) "
            "VALUES (?, 'u_sec', 5, 'primary', 'spk:win:2', 0)",
            (self.scene_id,),
        )
        con.commit()
        con.close()

        samp_ok = self._call(
            cloud, 'reeng_scene_speaker_samples',
            {'scene_id': self.scene_id, 'samples_per_speaker': 99, 'only_unnamed': True},
        )
        self.assertTrue(samp_ok['ok'])
        self.assertEqual(samp_ok['samples_per_speaker'], 5)  # clamped in cloud mode
        self.assertEqual([s['speaker_ref'] for s in samp_ok['speakers']], ['spk:win:2'])
        all_txt = ' '.join(item['text'] for item in samp_ok['speakers'][0]['samples'])
        self.assertNotIn('真坑', all_txt)
        self.assertNotIn('sk-1234567890abcdefghijklmnop', all_txt)
        self.assertNotIn('D:\\secret\\kpi.xlsx', all_txt)
        self.assertIn('我负责KPI方案', all_txt)

    def test_streamable_http_mcp_auth_sessions_batch_sse_and_audit(self) -> None:
        self._insert_locked_private_scene()
        audit_path = os.path.join(self.tmp.name, 'logs', 'mcp_audit.jsonl')
        token = 'reeng_tok_test_987654'

        with self.assertRaises(ValueError):
            ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, mcp_profile='cloud', allow_write=True)

        srv = ReEngRealtimeServer(
            ('127.0.0.1', 0),
            db_path=self.db_path,
            auth_token=token,
            mcp_profile='cloud',
            mcp_only=True,
            audit_log_path=audit_path,
            rate_limit_rpm=30,
        )
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            # 1. Health is public and advertises cloud MCP gateway status
            st, _, raw = _http_req('GET', f'{base}/health')
            self.assertEqual(st, 200)
            health = json.loads(raw.decode('utf-8'))
            self.assertTrue(health['mcp_enabled'])
            self.assertEqual(health['mcp_profile'], 'cloud')
            self.assertTrue(health['mcp_only'])
            self.assertTrue(health['auth_required'])
            self.assertEqual(health['version'], SERVER_INFO['version'])

            # 2. mcp_only hides /v1/* routes
            st, _, _ = _http_req('GET', f'{base}/v1/context-block?q=test', headers={'Authorization': f'Bearer {token}'})
            self.assertEqual(st, 404)

            # 3. Missing or wrong token rejected with 401
            st, hdrs, _ = _http_req('POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
            self.assertEqual(st, 401)
            self.assertIn('bearer', hdrs.get('www-authenticate', '').lower())

            st, _, _ = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                headers={'Authorization': 'Bearer wrong'},
            )
            self.assertEqual(st, 401)

            # 4. CORS preflight
            st, hdrs, _ = _http_req('OPTIONS', f'{base}/mcp', headers={'Origin': 'https://grok.com'})
            self.assertEqual(st, 204)
            self.assertEqual(hdrs.get('access-control-allow-origin'), 'https://grok.com')

            # 5. GET /mcp returns 405 per Streamable HTTP spec
            auth_hdrs = {'Authorization': f'Bearer {token}'}
            st, hdrs, _ = _http_req('GET', f'{base}/mcp', headers=auth_hdrs)
            self.assertEqual(st, 405)
            self.assertIn('POST', hdrs.get('allow', ''))

            # 5b. Stateless-era `server/discover` probe (Amp sends it first) gets
            # 404 + -32601 so the client falls back to initialize; an unknown
            # *tool* stays a 200 JSON-RPC error.
            st, _, raw = _http_req('POST', f'{base}/mcp', {
                'jsonrpc': '2.0', 'id': 'discover-1', 'method': 'server/discover',
                'params': {'_meta': {'io.modelcontextprotocol/protocolVersion': '2026-07-28'}},
            }, headers=auth_hdrs)
            self.assertEqual(st, 404)
            disc = json.loads(raw.decode('utf-8'))
            self.assertEqual(disc['id'], 'discover-1')
            self.assertEqual(disc['error']['code'], -32601)
            st, _, raw = _http_req('POST', f'{base}/mcp', {
                'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                'params': {'name': 'reeng_no_such_tool', 'arguments': {}},
            }, headers=auth_hdrs)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw.decode('utf-8'))['error']['code'], -32601)

            # 6. Initialize creates session & negotiates protocol version
            st, hdrs, raw = _http_req('POST', f'{base}/mcp', {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'initialize',
                'params': {'protocolVersion': '2025-03-26'},
            }, headers=auth_hdrs)
            self.assertEqual(st, 200)
            sid = hdrs.get('mcp-session-id')
            self.assertTrue(sid)
            self.assertEqual(hdrs.get('mcp-protocol-version'), '2025-03-26')
            init_resp = json.loads(raw.decode('utf-8'))
            self.assertEqual(init_resp['result']['serverInfo']['name'], 'reeng-mcp')

            # 7. Notification returns 202 Accepted with empty body
            st, _, raw = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                headers={**auth_hdrs, 'Mcp-Session-Id': sid},
            )
            self.assertEqual(st, 202)
            self.assertEqual(raw, b'')

            # 8. X-API-Key header + tools/call works
            st, _, raw = _http_req(
                'POST', f'{base}/mcp',
                {
                    'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                    'params': {
                        'name': 'reeng_context_block',
                        'arguments': {'query': '绝密查询词XYZ报价单', 'budget_tokens': 300},
                    },
                },
                headers={'X-API-Key': token, 'Mcp-Session-Id': sid},
            )
            self.assertEqual(st, 200)
            call_resp = json.loads(raw.decode('utf-8'))
            cb_out = json.loads(call_resp['result']['content'][0]['text'])
            self.assertTrue(cb_out['ok'])
            self.assertEqual(cb_out['rrf_sources']['l0_utterance'], 0)

            # 9. Batch request returns JSON array
            st, _, raw = _http_req('POST', f'{base}/mcp', [
                {'jsonrpc': '2.0', 'id': 10, 'method': 'ping'},
                {'jsonrpc': '2.0', 'id': 11, 'method': 'tools/list'},
            ], headers=auth_hdrs)
            self.assertEqual(st, 200)
            batch = json.loads(raw.decode('utf-8'))
            self.assertEqual(len(batch), 2)
            self.assertEqual(len(batch[1]['result']['tools']), len(_CLOUD_READ_TOOL_NAMES))

            # 10. SSE-only Accept header returns text/event-stream frame
            st, hdrs, raw = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 12, 'method': 'ping'},
                headers={**auth_hdrs, 'Accept': 'text/event-stream'},
            )
            self.assertEqual(st, 200)
            self.assertIn('text/event-stream', hdrs.get('content-type', ''))
            self.assertIn(b'event: message', raw)

            # 11. DELETE /mcp terminates session and rejects reuse with 404
            st, _, _ = _http_req('DELETE', f'{base}/mcp', headers={**auth_hdrs, 'Mcp-Session-Id': sid})
            self.assertEqual(st, 204)
            st, _, _ = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 13, 'method': 'ping'},
                headers={**auth_hdrs, 'Mcp-Session-Id': sid},
            )
            self.assertEqual(st, 404)

            # 12. Audit log records metadata only (never query text)
            self.assertTrue(os.path.isfile(audit_path))
            with open(audit_path, encoding='utf-8') as fh:
                audit_text = fh.read()
            self.assertNotIn('绝密查询词XYZ', audit_text)
            self.assertNotIn(token, audit_text)
            entries = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
            tool_entries = [e for e in entries if e.get('tool') == 'reeng_context_block']
            self.assertEqual(len(tool_entries), 1)
            self.assertEqual(tool_entries[0]['arg_keys'], ['budget_tokens', 'query'])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_a_server_without_tokens_rejects_every_request(self) -> None:
        # Fail closed: the gateway used to let every request through when it had no token configured
        srv = ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, allow_write=True)
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            for method, path, payload in (
                ('GET', '/v1/vault/parity', None),
                ('POST', '/v1/sensors/spans', {'spans': []}),
                ('POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
            ):
                for headers in ({}, {'Authorization': 'Bearer '}, {'X-API-Key': ''}):
                    st, hdrs, _ = _http_req(method, base + path, payload, headers=headers)
                    self.assertEqual(st, 401, (path, headers))
                    self.assertEqual(hdrs.get('www-authenticate'), 'Bearer realm="reeng-mcp"', path)
            st, _, raw = _http_req('GET', f'{base}/health')
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(raw.decode('utf-8'))['ok'])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_transport_cli_refuses_to_run_without_a_token(self) -> None:
        # Run the script the way the docs do; 127.0.0.1 used to be served without a token
        script = os.path.join(_CORE_DIR, 'gateway', 'reeng_mcp.py')
        env = {k: v for k, v in os.environ.items() if k not in ('REENG_MCP_TOKEN', 'RECALL_MCP_TOKEN')}
        cmd = [sys.executable, script, '--db', self.db_path, '--transport', 'http', '--host', '127.0.0.1']

        res = subprocess.run([*cmd, '--port', '0'], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 2)
        self.assertIn('needs a Bearer token', res.stderr)
        self.assertIn('REENG_MCP_TOKEN=<token>', res.stderr)

        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        token = 'cli_test_tok_123'
        proc = subprocess.Popen(
            [*cmd, '--port', str(port)], env={**env, 'REENG_MCP_TOKEN': token},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    if _http_req('GET', f'{base}/health')[0] == 200:
                        break
                except OSError:
                    pass
                self.assertIsNone(proc.poll(), 'server exited before it was up')
                self.assertLess(time.monotonic(), deadline, 'server did not come up')
                time.sleep(0.1)
            list_tools = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
            for hdrs in ({}, {'Authorization': 'Bearer wrong'}, {'X-API-Key': 'wrong'}):
                with self.subTest(headers=hdrs):
                    self.assertEqual(_http_req('POST', f'{base}/mcp', list_tools, headers=hdrs)[0], 401)
            st, _, raw = _http_req('POST', f'{base}/mcp', list_tools, headers={'Authorization': f'Bearer {token}'})
            self.assertEqual(st, 200)
            names = {t['name'] for t in json.loads(raw.decode('utf-8'))['result']['tools']}
            self.assertIn('reeng_search', names)
        finally:
            proc.terminate()
            proc.wait(timeout=10)

    def test_streamable_http_rate_limit_and_token_file(self) -> None:
        tok_json = os.path.join(self.tmp.name, 'mcp_gateway.json')
        with open(tok_json, 'w', encoding='utf-8') as fh:
            json.dump({'mcp_token': 'json_secret_tok', 'mcp_tokens': {'amp': 'amp_secret_tok'}}, fh)
        self.assertEqual(load_auth_token(token_file=tok_json), 'json_secret_tok')
        self.assertEqual(load_auth_tokens(token_file=tok_json), {'default': 'json_secret_tok', 'amp': 'amp_secret_tok'})

        tok_txt = os.path.join(self.tmp.name, 'mcp_token.txt')
        with open(tok_txt, 'w', encoding='utf-8') as fh:
            fh.write('plain_secret_tok\n')
        self.assertEqual(load_auth_token(token_file=tok_txt), 'plain_secret_tok')

        srv = ReEngRealtimeServer(
            ('127.0.0.1', 0),
            db_path=self.db_path,
            auth_token='rl_tok',
            auth_tokens={'amp': 'amp_tok_2'},
            mcp_profile='cloud',
            mcp_only=True,
            rate_limit_rpm=2,
        )
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            st, _, _ = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 0, 'method': 'ping'},
                headers={'Authorization': 'Bearer rl_tok'},
            )
            self.assertEqual(st, 200)
            st, _, _ = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
                headers={'Authorization': 'Bearer amp_tok_2'},
            )
            self.assertEqual(st, 200)
            labels = [e.get('client_label') for e in srv.mcp_audit_events]
            self.assertEqual(labels, ['default', 'amp'])
            st, rhdrs, _ = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 99, 'method': 'ping'},
                headers={'Authorization': 'Bearer rl_tok'},
            )
            self.assertEqual(st, 429)
            self.assertTrue(int(rhdrs.get('retry-after', '0')) >= 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_oauth_shim_flow_for_claude_connector(self) -> None:
        srv = ReEngRealtimeServer(
            ('127.0.0.1', 0),
            db_path=self.db_path,
            auth_tokens={'client_a': 'client_a_secret_tok', 'amp': 'amp_tok'},
            mcp_profile='cloud',
            mcp_only=True,
            oauth_config={'label': 'client_a', 'public_base_url': 'https://gw.example.net'},
        )
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        cb = 'https://claude.ai/api/mcp/auth_callback'

        def raw(method: str, path: str, body: str | None = None) -> tuple[int, dict[str, str], bytes]:
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            hdrs = {'Content-Type': 'application/x-www-form-urlencoded'} if body is not None else {}
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            out = resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
            conn.close()
            return out

        try:
            # 401 advertises the protected-resource metadata
            st, hdrs, _ = _http_req('POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
            self.assertEqual(st, 401)
            self.assertIn(
                'resource_metadata="https://gw.example.net/.well-known/oauth-protected-resource"',
                hdrs['www-authenticate'],
            )
            st, _, body = _http_req('GET', f'{base}/.well-known/oauth-protected-resource')
            self.assertEqual(json.loads(body)['resource'], 'https://gw.example.net/mcp')
            st, _, body = _http_req('GET', f'{base}/.well-known/oauth-authorization-server')
            meta = json.loads(body)
            self.assertEqual(meta['token_endpoint'], 'https://gw.example.net/token')
            self.assertEqual(meta['code_challenge_methods_supported'], ['S256'])

            # DCR: only allowlisted redirect URIs
            st, _, _ = _http_req('POST', f'{base}/register', {'redirect_uris': ['https://evil.example/cb']})
            self.assertEqual(st, 400)
            st, _, body = _http_req('POST', f'{base}/register', {'redirect_uris': [cb], 'client_name': 'Claude'})
            self.assertEqual(st, 201)
            client_id = json.loads(body)['client_id']

            verifier = 'v' * 64
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
            params = {
                'client_id': client_id, 'redirect_uri': cb, 'response_type': 'code',
                'code_challenge': challenge, 'code_challenge_method': 'S256', 'state': 'st8',
            }
            st, _, page = raw('GET', '/authorize?' + urllib.parse.urlencode(params))
            self.assertEqual(st, 200)
            self.assertIn(b'passcode', page)
            evil = {**params, 'redirect_uri': 'https://evil.example/cb'}
            st, _, _ = raw('GET', '/authorize?' + urllib.parse.urlencode(evil))
            self.assertEqual(st, 400)

            # wrong passcode re-renders the form; amp's token must not approve either
            for bad in ('nope', 'amp_tok', '不对'):
                st, _, page = raw('POST', '/authorize', urllib.parse.urlencode({**params, 'passcode': bad}))
                self.assertEqual(st, 401)
                self.assertIn(b'wrong token', page)

            st, hdrs, _ = raw(
                'POST', '/authorize', urllib.parse.urlencode({**params, 'passcode': 'client_a_secret_tok'})
            )
            self.assertEqual(st, 302)
            loc = urllib.parse.urlparse(hdrs['location'])
            self.assertEqual(f'{loc.scheme}://{loc.netloc}{loc.path}', cb)
            q = urllib.parse.parse_qs(loc.query)
            self.assertEqual(q['state'], ['st8'])
            code = q['code'][0]

            tok_form = {'grant_type': 'authorization_code', 'client_id': client_id, 'redirect_uri': cb, 'code': code}
            st, _, _ = raw('POST', '/token', urllib.parse.urlencode({**tok_form, 'code_verifier': 'w' * 64}))
            self.assertEqual(st, 400)  # PKCE mismatch
            st, _, body = raw('POST', '/token', urllib.parse.urlencode({**tok_form, 'code_verifier': verifier}))
            self.assertEqual(st, 200)
            tokens = json.loads(body)
            self.assertEqual(tokens['token_type'], 'Bearer')
            st, _, _ = raw('POST', '/token', urllib.parse.urlencode({**tok_form, 'code_verifier': verifier}))
            self.assertEqual(st, 400)  # code is single-use

            # the access token works on /mcp and is attributed to the approver label
            st, _, body = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 2, 'method': 'ping'},
                headers={'Authorization': f'Bearer {tokens["access_token"]}'},
            )
            self.assertEqual(st, 200)
            self.assertEqual(srv.mcp_audit_events[-1].get('client_label'), 'client_a')
            # a refresh token is not an access token
            st, _, _ = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 3, 'method': 'ping'},
                headers={'Authorization': f'Bearer {tokens["refresh_token"]}'},
            )
            self.assertEqual(st, 401)

            rf = {'grant_type': 'refresh_token', 'client_id': client_id, 'refresh_token': tokens['refresh_token']}
            st, _, body = raw('POST', '/token', urllib.parse.urlencode(rf))
            self.assertEqual(st, 200)
            st, _, body = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 4, 'method': 'ping'},
                headers={'Authorization': f'Bearer {json.loads(body)["access_token"]}'},
            )
            self.assertEqual(st, 200)

            # a forged token (right shape, wrong key) is rejected; static bearer still works
            st, _, _ = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 5, 'method': 'ping'},
                headers={'Authorization': 'Bearer ' + tokens['access_token'][:-3] + 'AAA'},
            )
            self.assertEqual(st, 401)
            # so is one with characters no token has
            for method, bad in (('POST', 'jeton\xe9'), ('POST', '\xe9.\xe9'), ('DELETE', '\xe9.\xe9')):
                st, _, _ = _http_req(method, f'{base}/mcp', headers={'Authorization': f'Bearer {bad}'})
                self.assertEqual(st, 401)
            st, _, _ = _http_req(
                'POST', f'{base}/mcp', {'jsonrpc': '2.0', 'id': 6, 'method': 'ping'},
                headers={'Authorization': 'Bearer amp_tok'},
            )
            self.assertEqual(st, 200)
            # other paths stay hidden in mcp_only mode
            st, _, _ = _http_req('GET', f'{base}/v1/events')
            self.assertEqual(st, 404)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_oauth_disabled_by_default_and_label_validated(self) -> None:
        srv = ReEngRealtimeServer(
            ('127.0.0.1', 0), db_path=self.db_path, auth_token='t', mcp_profile='cloud', mcp_only=True,
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            st, hdrs, _ = _http_req('GET', f'http://127.0.0.1:{port}/.well-known/oauth-authorization-server')
            self.assertEqual(st, 404)
            st, hdrs, _ = _http_req(
                'POST', f'http://127.0.0.1:{port}/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
            )
            self.assertEqual(hdrs['www-authenticate'], 'Bearer realm="reeng-mcp"')
        finally:
            srv.shutdown()
            srv.server_close()
        with self.assertRaises(ValueError):
            ReEngRealtimeServer(
                ('127.0.0.1', 0), db_path=self.db_path, auth_tokens={'amp': 'x'},
                mcp_profile='cloud', oauth_config={'label': 'client_a'},
            )

    def _start_gateway(self, host: str = '127.0.0.1', **kw: object) -> tuple[ReEngRealtimeServer, int]:
        srv = ReEngRealtimeServer((host, 0), db_path=self.db_path, mcp_profile='cloud', mcp_only=True, **kw)
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, srv.server_address[1]

    def test_oauth_redirect_uri_with_control_characters_never_reaches_location(self) -> None:
        srv, port = self._start_gateway(
            auth_tokens={'client_a': 'client_a_secret_tok'}, oauth_config={'label': 'client_a'},
        )
        assert srv.oauth is not None
        pkce = {'response_type': 'code', 'code_challenge': 'c' * 43, 'code_challenge_method': 'S256', 'state': 's'}
        form = (('Content-Type', 'application/x-www-form-urlencoded'),)

        def injected(head: list[str]) -> bool:
            return (any(h.lower().startswith('set-cookie') for h in head)
                    or sum(h.lower().startswith('location:') for h in head) > 1
                    or any('\r' in h or '\n' in h for h in head))

        payloads = [f'https://claude.ai/cb{tail}' for tail in (
            '\r\nSet-Cookie: pwn=1', '\nSet-Cookie: pwn=1', '\rSet-Cookie: pwn=1',
            '\x00', '\t', ' ', '\x7f', '\u0085', '\u2028', 'é',
        )] + ['https://claude.ai\\@evil.example/cb']
        for p in payloads:
            with self.subTest(redirect_uri=p):
                srv._oauth_buckets.clear()  # keep the 20/min OAuth limit out of this test
                st, _, body = _raw_http(port, 'POST', '/register', json.dumps({'redirect_uris': [p]}).encode(),
                                        (('Content-Type', 'application/json'),))
                self.assertEqual(st, 400)
                self.assertEqual(json.loads(body)['error'], 'invalid_redirect_uri')
                # a client registered before the fix still holds the bad URI in its signed client_id
                legacy = {'client_id': srv.oauth._sign('client', {'ru': [p], 'name': 'legacy'}, 3600),
                          'redirect_uri': p, **pkce}
                st, _, _ = _raw_http(port, 'GET', '/authorize?' + urllib.parse.urlencode(legacy))
                self.assertEqual(st, 400)
                st, head, _ = _raw_http(port, 'POST', '/authorize', urllib.parse.urlencode(
                    {**legacy, 'passcode': 'client_a_secret_tok'}).encode(), form)
                self.assertEqual(st, 400)
                self.assertFalse(any(h.lower().startswith('location') for h in head), head)
                self.assertFalse(injected(head), head)

        for cb, state, sep in (
            ('https://claude.ai/api/mcp/auth_callback', 'st8', '?'),
            ('https://claude.ai/cb?x=1', 'st8', '&'),
            ('https://claude.ai/api/mcp/auth_callback', 'a\r\nSet-Cookie: x', '?'),
        ):
            with self.subTest(control=cb, state=state):
                srv._oauth_buckets.clear()
                st, _, body = _raw_http(port, 'POST', '/register', json.dumps({'redirect_uris': [cb]}).encode(),
                                        (('Content-Type', 'application/json'),))
                self.assertEqual(st, 201)
                params = {'client_id': json.loads(body)['client_id'], 'redirect_uri': cb, **pkce, 'state': state}
                st, head, _ = _raw_http(port, 'POST', '/authorize', urllib.parse.urlencode(
                    {**params, 'passcode': 'client_a_secret_tok'}).encode(), form)
                self.assertEqual(st, 302)
                self.assertFalse(injected(head), head)
                locs = [h.split(':', 1)[1].strip() for h in head if h.lower().startswith('location:')]
                self.assertEqual(len(locs), 1)
                self.assertTrue(locs[0].startswith(cb + sep + 'code='), locs[0])
                self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(locs[0]).query)['state'], [state])

    def test_oauth_redirect_uri_matches_prefixes_on_host_and_path_boundaries(self) -> None:
        srv, port = self._start_gateway(
            auth_tokens={'client_a': 'client_a_secret_tok'},
            oauth_config={'label': 'client_a', 'redirect_prefixes': [
                'https://claude.ai/', 'https://claude.com/', 'https://app.example.com', 'https://app.example.com/api',
            ]},
        )
        assert srv.oauth is not None
        for uri in ('https://claude.ai/api/mcp/auth_callback', 'https://CLAUDE.ai/cb', 'https://claude.com/x',
                    'https://app.example.com/cb', 'https://app.example.com:443/cb', 'https://app.example.com/api/cb'):
            self.assertTrue(srv.oauth._redirect_ok(uri), uri)
        for uri in ('http://claude.ai/cb', 'https://claude.ai.evil.example/cb', 'https://app.example.com.evil.example/cb',
                    'https://claude.ai@evil.example/cb', 'https://app.example.com:8443/cb', 'https://claude.ai/cb#x',
                    'https://claude.ai/cb#', 'https://claude.ai/../x', 'https://claude.ai/a/%2E%2e/x', '/cb',
                    'https://:443/cb', 'https:///cb', 'javascript:alert(1)'):
            self.assertFalse(srv.oauth._redirect_ok(uri), uri)
        for bad in ([123], [None]):
            st, _, body = _raw_http(port, 'POST', '/register', json.dumps({'redirect_uris': bad}).encode(),
                                    (('Content-Type', 'application/json'),))
            self.assertEqual((st, json.loads(body)['error']), (400, 'invalid_redirect_uri'))
        st, _, _ = _raw_http(port, 'POST', '/register', json.dumps(
            {'redirect_uris': ['https://app.example.com.evil.example/cb']}).encode(),
            (('Content-Type', 'application/json'),))
        self.assertEqual(st, 400)

        api_only, _ = self._start_gateway(
            auth_tokens={'client_a': 't'}, oauth_config={'label': 'client_a', 'redirect_prefixes': ['https://claude.ai/api/']},
        )
        assert api_only.oauth is not None
        self.assertTrue(api_only.oauth._redirect_ok('https://claude.ai/api/cb'))
        self.assertFalse(api_only.oauth._redirect_ok('https://claude.ai/apix/cb'))
        defaults, _ = self._start_gateway(
            auth_tokens={'client_a': 't'}, oauth_config={'label': 'client_a', 'redirect_prefixes': []},
        )
        assert defaults.oauth is not None
        self.assertEqual(defaults.oauth.redirect_prefixes, ('https://claude.ai/', 'https://claude.com/'))
        for prefixes in (['http://claude.ai/'], ['claude.ai'], ['https://claude.ai/?a=1'], ['https://claude.ai/a\r\nb']):
            with self.subTest(prefixes=prefixes), self.assertRaises(ValueError):
                ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, auth_tokens={'client_a': 't'},
                                    oauth_config={'label': 'client_a', 'redirect_prefixes': prefixes})

    def test_client_ip_ignores_proxy_headers_by_default(self) -> None:
        srv, port = self._start_gateway(
            auth_tokens={'client_a': 'client_a_secret_tok'}, oauth_config={'label': 'client_a'}, rate_limit_rpm=5,
        )

        def spoof(i: int) -> tuple[tuple[str, str], ...]:
            return (('CF-Connecting-IP', f'198.51.100.{i % 256}'), ('X-Forwarded-For', f'203.0.113.{i % 256}'),
                    ('Content-Type', 'application/x-www-form-urlencoded'))

        results = [_raw_http(port, 'POST', '/token', b'grant_type=x', spoof(i)) for i in range(25)]
        self.assertEqual([r[0] for r in results], [401] * 20 + [429] * 5)
        retry = [h for h in results[20][1] if h.lower().startswith('retry-after:')]
        self.assertGreaterEqual(int(retry[0].split(':')[1]), 1)
        more = {_raw_http(port, 'POST', '/token', b'grant_type=x', spoof(i))[0] for i in range(25, 325)}
        self.assertEqual(more, {429})
        self.assertEqual(list(srv._oauth_buckets), ['127.0.0.1'])

        codes = []
        for i in range(6):
            st, _, body = _raw_http(
                port, 'POST', '/mcp', json.dumps({'jsonrpc': '2.0', 'id': i, 'method': 'ping'}).encode(),
                (('Authorization', 'Bearer client_a_secret_tok'), ('Content-Type', 'application/json'),
                 ('Accept', 'application/json, text/event-stream')) + spoof(i)[:2],
            )
            codes.append(st)
        self.assertEqual(codes, [200] * 5 + [429])
        self.assertEqual(json.loads(body)['error'], 'rate_limit_exceeded')
        self.assertEqual(list(srv._rate_buckets), ['127.0.0.1'])
        self.assertEqual({e['client_ip'] for e in srv.mcp_audit_events}, {'127.0.0.1'})

    def test_trusted_proxy_header_cf_connecting_ip(self) -> None:
        for bad in ('x-forwarded-for', 'true', True, 1, None):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, auth_token='t',
                                    trusted_proxy_header=bad)  # type: ignore[arg-type]
        srv, port = self._start_gateway(
            auth_tokens={'client_a': 'client_a_secret_tok'}, oauth_config={'label': 'client_a'},
            trusted_proxy_header=' CF-Connecting-IP ',
        )
        self.assertEqual(srv.trusted_proxy_header, 'cf-connecting-ip')

        def token(*hdrs: tuple[str, str]) -> int:
            return _raw_http(port, 'POST', '/token', b'grant_type=x',
                             (('Content-Type', 'application/x-www-form-urlencoded'),) + hdrs)[0]

        self.assertEqual([token(('CF-Connecting-IP', '198.51.100.7')) for _ in range(21)], [401] * 20 + [429])
        self.assertEqual(token(('CF-Connecting-IP', '198.51.100.8')), 401)
        # X-Forwarded-For plays no part in this mode
        self.assertEqual({token(('CF-Connecting-IP', '198.51.100.7'), ('X-Forwarded-For', f'203.0.113.{i}'))
                          for i in range(3)}, {429})
        before = set(srv._oauth_buckets)
        for value in ('not-an-ip', '198.51.100.9, 198.51.100.10', '999.1.1.1', ''):
            token(('CF-Connecting-IP', value))
        token()
        self.assertEqual(set(srv._oauth_buckets) - before, {'127.0.0.1'})
        self.assertEqual(len(srv._oauth_buckets['127.0.0.1']), 5)
        token(('CF-Connecting-IP', '2001:DB8::1'))
        token(('CF-Connecting-IP', '2001:db8:0::1'))
        self.assertEqual(len(srv._oauth_buckets['2001:db8::1']), 2)

        # a peer that is not loopback is not a local proxy, so its headers are not trusted
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(('192.0.2.1', 9))
                lan_ip = probe.getsockname()[0]
        except OSError:
            lan_ip = ''
        if not lan_ip or lan_ip.startswith('127.'):
            self.skipTest('no non-loopback IPv4 address on this machine')
        wide, wide_port = self._start_gateway(
            host='0.0.0.0', auth_token='wide_tok', trusted_proxy_header='cf-connecting-ip',
        )
        st, _, _ = _raw_http(
            wide_port, 'POST', '/mcp', json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}).encode(),
            (('Authorization', 'Bearer wide_tok'), ('Content-Type', 'application/json'),
             ('CF-Connecting-IP', '198.51.100.11')), host=lan_ip,
        )
        self.assertEqual(st, 200)
        self.assertEqual([e['client_ip'] for e in wide.mcp_audit_events], [lan_ip])

    def test_trusted_proxy_header_x_forwarded_for_rightmost(self) -> None:
        srv, port = self._start_gateway(
            auth_tokens={'client_a': 'client_a_secret_tok'}, oauth_config={'label': 'client_a'},
            trusted_proxy_header='x-forwarded-for-rightmost',
        )

        def token(*hdrs: tuple[str, str]) -> int:
            return _raw_http(port, 'POST', '/token', b'grant_type=x',
                             (('Content-Type', 'application/x-www-form-urlencoded'),) + hdrs)[0]

        codes = [token(('X-Forwarded-For', f'6.6.6.{i}, 198.51.100.20')) for i in range(21)]
        self.assertEqual(codes, [401] * 20 + [429])
        self.assertEqual(list(srv._oauth_buckets), ['198.51.100.20'])
        token(('X-Forwarded-For', '192.0.2.1'), ('X-Forwarded-For', '198.51.100.21'))
        self.assertIn('198.51.100.21', srv._oauth_buckets)
        self.assertNotIn('192.0.2.1', srv._oauth_buckets)
        token(('CF-Connecting-IP', '198.51.100.22'))
        token(('X-Forwarded-For', '198.51.100.23,'))
        self.assertEqual(set(srv._oauth_buckets), {'198.51.100.20', '198.51.100.21', '127.0.0.1'})
        self.assertEqual(len(srv._oauth_buckets['127.0.0.1']), 2)

    def test_cloudflared_template_forwards_oauth_paths_only(self) -> None:
        tpl = os.path.join(os.path.dirname(__file__), '..', '..', 'config', 'cloudflared-mcp.example.yml')
        with open(tpl, encoding='utf-8') as fh:
            paths = [ln.split('path:', 1)[1].strip() for ln in fh if ln.strip().startswith('path:')]
        self.assertEqual(len(paths), 1)
        rule = re.compile(paths[0])
        for p in ('/mcp', '/mcp/', '/health', '/health/', '/register', '/authorize', '/token',
                  '/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/',
                  '/.well-known/oauth-protected-resource/mcp', '/.well-known/oauth-authorization-server'):
            self.assertTrue(rule.fullmatch(p), p)
        for p in ('/', '/v1/events', '/v1/realtime', '/mcpx', '/mcp/x', '/registerx', '/x/register', '/tokens',
                  '/.well-known/oauth-protected-resource/other', '/.well-known/openid-configuration',
                  '/.well-knownXoauth-authorization-server', '/MCP', '/register%0A', '/register\n'):
            self.assertFalse(rule.fullmatch(p), p)
        # every path the template forwards reaches a handler when OAuth is on, and stays 404 when it is off
        _, on_port = self._start_gateway(auth_tokens={'client_a': 't'}, oauth_config={'label': 'client_a'})
        _, off_port = self._start_gateway(auth_token='t')
        for method, p in (('GET', '/.well-known/oauth-protected-resource'),
                          ('GET', '/.well-known/oauth-protected-resource/mcp'),
                          ('GET', '/.well-known/oauth-authorization-server'), ('GET', '/authorize'),
                          ('POST', '/register'), ('POST', '/token')):
            self.assertNotEqual(_raw_http(on_port, method, p)[0], 404, p)
            self.assertEqual(_raw_http(off_port, method, p)[0], 404, p)

    def test_cloud_speaker_write_guardrails_and_audit(self) -> None:
        locked_sid = self._insert_locked_private_scene()
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO speaker_claim_candidates VALUES ('spkc_self', 'win:1', 'spk:win:1', '我', 'spk:self', "
            "'self_bootstrap', 0.95, 2, '[]', 'pending', ?, ?)",
            (BASE_UTC_MS, BASE_UTC_MS),
        )
        ev_mixed = json.dumps(
            [
                {'scene_id': locked_sid, 'quote_exact': '绝密原话', 'note': 'locked'},
                {'scene_id': self.scene_id, 'quote_exact': '普通原话', 'note': 'ok'},
                {
                    'kind': 'win_voice_similarity', 'score': 0.7,
                    'examples': [{'utterance_id': 'sp:1', 'text': '锁定场景里的原话'}],
                },
            ],
            ensure_ascii=False,
        )
        con.execute(
            "INSERT INTO speaker_claim_candidates VALUES ('spkc_ok', 'win:2', 'spk:win:2', '周总', NULL, "
            "'meeting_title_1on1', 0.88, 2, ?, 'pending', ?, ?)",
            (ev_mixed, BASE_UTC_MS, BASE_UTC_MS),
        )
        con.execute(
            "INSERT INTO speaker_claim_candidates VALUES ('spkc_rej', 'win:3', 'spk:win:3', '误判人', NULL, "
            "'self_intro_utterance', 0.62, 1, '[]', 'pending', ?, ?)",
            (BASE_UTC_MS, BASE_UTC_MS),
        )
        con.execute(
            "INSERT INTO speaker_claim_candidates VALUES ('spkc_done', 'win:4', 'spk:win:4', '已处理', NULL, "
            "'im_chat_cooccur', 0.70, 1, '[]', 'approved', ?, ?)",
            (BASE_UTC_MS, BASE_UTC_MS),
        )
        con.commit()
        con.close()

        # Disallowed write tool fails closed at init
        with self.assertRaises(ValueError):
            ReEngMCPServer(self.db_path, profile='cloud', cloud_write_tools={'reeng_vault_export'})

        cw = ReEngMCPServer(self.db_path, profile='cloud', cloud_write_tools=_CLOUD_PERMITTED_WRITE_TOOLS)
        names = cw.active_tool_names()
        self.assertEqual(names, _CLOUD_READ_TOOL_NAMES | _CLOUD_PERMITTED_WRITE_TOOLS)
        self.assertNotIn('reeng_apply_override', names)
        self.assertNotIn('reeng_vault_export', names)

        # reeng_speakers and reeng_speaker_claims: no spk:self, no raw_speaker_key, no evidence from locked scenes
        spks = self._call(cw, 'reeng_speakers', {'only_unnamed': True})
        self.assertTrue(any(s['speaker_ref'] == 'spk:win:2' for s in spks['speakers']))

        claims = self._call(cw, 'reeng_speaker_claims', {'status': 'pending'})
        c_ids = {c['candidate_id'] for c in claims['candidates']}
        self.assertNotIn('spkc_self', c_ids)
        self.assertIn('spkc_ok', c_ids)
        ok_cand = next(c for c in claims['candidates'] if c['candidate_id'] == 'spkc_ok')
        self.assertNotIn('raw_speaker_key', ok_cand)
        self.assertEqual(len(ok_cand['evidence']), 2)
        self.assertEqual(ok_cand['evidence'][0]['scene_id'], self.scene_id)
        self.assertNotIn('quote_exact', ok_cand['evidence'][0])
        self.assertEqual(ok_cand['evidence'][1]['kind'], 'win_voice_similarity')
        self.assertNotIn('examples', ok_cand['evidence'][1])  # raw L0 quotes never reach cloud
        self.assertNotIn('锁定场景里的原话', json.dumps(claims, ensure_ascii=False))

        # Guardrails on reeng_rename_speaker
        for bad_args in (
            {'speaker_ref': 'spk:self', 'display_name': '黑客'},
            {'speaker_ref': 'spk:win:2', 'display_name': '赵总', 'is_self': True},
            {'speaker_ref': 'spk:win:2', 'display_name': '赵总', 'bind_raw_keys': ['win:99']},
            {'speaker_ref': 'spk:win:99999', 'display_name': '不存在'},
            {'speaker_ref': 'spk:win:2', 'display_name': 'bad\nname'},
            {'speaker_ref': 'spk:win:2', 'display_name': 'sk-1234567890abcdefghijklmnop'},
            {'speaker_ref': 'spk:win:2', 'display_name': 'D:\\secret\\a.txt'},
        ):
            r = cw.handle_message({
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'reeng_rename_speaker', 'arguments': bad_args},
            })
            self.assertTrue(r['result']['isError'], msg=f'expected error for {bad_args}')

        # Valid rename + re-rename with before_name & audit trail
        r1 = self._call(cw, 'reeng_rename_speaker', {'speaker_ref': 'spk:win:2', 'display_name': '赵总'})
        self.assertEqual(r1['display_name'], '赵总')
        self.assertIsNone(r1['before_name'])
        self.assertTrue(r1['audit_action_id'].startswith('tact_'))

        r2 = self._call(cw, 'reeng_rename_speaker', {'speaker_ref': 'spk:win:2', 'display_name': '赵总监'})
        self.assertEqual(r2['display_name'], '赵总监')
        self.assertEqual(r2['before_name'], '赵总')

        # Guardrails on reeng_resolve_speaker_claim
        for bad_claim_args in (
            {'candidate_id': 'spkc_self', 'approve': True},
            {'candidate_id': 'spkc_ok', 'approve': True, 'target_speaker_ref': 'spk:self'},
            {'candidate_id': 'spkc_done', 'approve': True},
        ):
            r = cw.handle_message({
                'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': 'reeng_resolve_speaker_claim', 'arguments': bad_claim_args},
            })
            self.assertTrue(r['result']['isError'], msg=f'expected error for {bad_claim_args}')

        # Valid approve & reject
        ap_res = self._call(cw, 'reeng_resolve_speaker_claim', {'candidate_id': 'spkc_ok', 'approve': True})
        self.assertEqual(ap_res['status'], 'approved')
        self.assertNotIn('raw_speaker_key', ap_res)
        self.assertTrue(ap_res['audit_action_id'].startswith('tact_'))

        r = cw.handle_message({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {
            'name': 'reeng_resolve_speaker_claim', 'arguments': {'candidate_id': 'spkc_rej', 'approve': 'no'}}})
        self.assertIn('approve must be true or false', r['result']['content'][0]['text'])
        # Some clients send booleans as text: 'false' is a rejection, not an approval
        rej_res = self._call(cw, 'reeng_resolve_speaker_claim', {'candidate_id': 'spkc_rej', 'approve': 'false'})
        self.assertEqual(rej_res['status'], 'rejected')
        self.assertTrue(rej_res['audit_action_id'].startswith('tact_'))

        # Verify all 4 cloud mutations recorded in twin_action_audit
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT action_type, requested_by, status FROM twin_action_audit WHERE requested_by = 'cloud_mcp'"
        ).fetchall()
        con.close()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r['status'] == 'executed' for r in rows))

    def test_streamable_http_cloud_write_rate_limit(self) -> None:
        srv = ReEngRealtimeServer(
            ('127.0.0.1', 0),
            db_path=self.db_path,
            auth_token='w_tok',
            mcp_profile='cloud',
            mcp_only=True,
            mcp_cloud_write_tools=_CLOUD_PERMITTED_WRITE_TOOLS,
            rate_limit_rpm=30,
            write_rate_limit_rpm=2,
        )
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            st, _, raw = _http_req('GET', f'{base}/health')
            self.assertEqual(st, 200)
            health = json.loads(raw.decode('utf-8'))
            self.assertEqual(
                health['cloud_write_tools'],
                ['reeng_propose_speaker_claim', 'reeng_rename_speaker', 'reeng_resolve_speaker_claim'],
            )

            hdrs = {'Authorization': 'Bearer w_tok'}
            for i, dname in enumerate(('路人丙', '路人丁')):
                st, _, _ = _http_req(
                    'POST', f'{base}/mcp',
                    {
                        'jsonrpc': '2.0', 'id': i, 'method': 'tools/call',
                        'params': {
                            'name': 'reeng_rename_speaker',
                            'arguments': {'speaker_ref': 'spk:win:2', 'display_name': dname},
                        },
                    },
                    headers=hdrs,
                )
                self.assertEqual(st, 200)

            # 3rd write hits dedicated write rate limit (429)
            st, rhdrs, raw = _http_req(
                'POST', f'{base}/mcp',
                {
                    'jsonrpc': '2.0', 'id': 99, 'method': 'tools/call',
                    'params': {
                        'name': 'reeng_rename_speaker',
                        'arguments': {'speaker_ref': 'spk:win:2', 'display_name': '张三'},
                    },
                },
                headers=hdrs,
            )
            self.assertEqual(st, 429)
            self.assertEqual(json.loads(raw.decode('utf-8'))['error'], 'write_rate_limit_exceeded')
            self.assertTrue(int(rhdrs.get('retry-after', '0')) >= 1)

            # Read tools still succeed despite write bucket exhaustion
            st, _, _ = _http_req('POST', f'{base}/mcp', {
                'jsonrpc': '2.0', 'id': 100, 'method': 'tools/call',
                'params': {'name': 'reeng_speakers', 'arguments': {}},
            }, headers=hdrs)
            self.assertEqual(st, 200)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cloud_screen_ocr_and_screen_search(self) -> None:
        locked_sid = self._insert_locked_private_scene()
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        # Two consecutive duplicate DingTalk frames (demoing reference case 1) + one distinct case 2 with secret/path
        con.execute(
            "INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, capture_kind, start_ms, "
            "end_ms, app_name, window_title, domain, category, text_source, text_raw, text_clean, redacted, meta_json, "
            "updated_at_ms) "
            "VALUES ('sp_dt:1', 'desktop_frames', 'win', 'b1', 'frame', ?, ?, 'DingTalk.exe', "
            "'杨过共享屏幕 - 案例A', NULL, 'comm', 'rapidocr', '参考案例A 首页排版与交互', '参考案例A "
            "首页排版与交互', 0, '{}', ?)",
            (BASE_UTC_MS + 200_000, BASE_UTC_MS + 210_000, BASE_UTC_MS + 210_000),
        )
        con.execute(
            "INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, capture_kind, start_ms, "
            "end_ms, app_name, window_title, domain, category, text_source, text_raw, text_clean, redacted, meta_json, "
            "updated_at_ms) "
            "VALUES ('sp_dt:2', 'desktop_frames', 'win', 'b1', 'frame', ?, ?, 'DingTalk.exe', "
            "'杨过共享屏幕 - 案例A', NULL, 'comm', 'rapidocr', '参考案例A 首页排版与交互', '参考案例A "
            "首页排版与交互', 0, '{}', ?)",
            (BASE_UTC_MS + 210_000, BASE_UTC_MS + 225_000, BASE_UTC_MS + 225_000),
        )
        con.execute(
            "INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, capture_kind, start_ms, "
            "end_ms, app_name, window_title, domain, category, text_source, text_raw, text_clean, redacted, meta_json, "
            "updated_at_ms) "
            "VALUES ('sp_dt:3', 'desktop_frames', 'win', 'b1', 'frame', ?, ?, 'DingTalk.exe', "
            "'杨过共享屏幕 - 案例B', NULL, 'comm', 'rapidocr', ?, ?, 0, '{}', ?)",
            (
                BASE_UTC_MS + 230_000,
                BASE_UTC_MS + 240_000,
                '参考案例B 详情页 密钥 sk-1234567890abcdefghijklmnop 路径 D:\\secret\\case_b.png ' + ('细节' * 200),
                '参考案例B 详情页 密钥 sk-1234567890abcdefghijklmnop 路径 D:\\secret\\case_b.png ' + ('细节' * 200),
                BASE_UTC_MS + 240_000,
            ),
        )
        # Redacted span must never be returned
        con.execute(
            "INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, capture_kind, start_ms, "
            "end_ms, app_name, window_title, domain, category, text_source, text_raw, text_clean, redacted, meta_json, "
            "updated_at_ms) "
            "VALUES ('sp_dt:redacted', 'desktop_frames', 'win', 'b1', 'frame', ?, ?, 'DingTalk.exe', "
            "'[redacted_auth]', NULL, 'comm', 'rapidocr', '隐藏密码内容', '隐藏密码内容', 1, '{}', ?)",
            (BASE_UTC_MS + 245_000, BASE_UTC_MS + 250_000, BASE_UTC_MS + 250_000),
        )
        # Span overlapping locked_sid [BASE_UTC_MS + 500_000, BASE_UTC_MS + 560_000] must be excluded in cloud
        con.execute(
            "INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, capture_kind, start_ms, "
            "end_ms, app_name, window_title, domain, category, text_source, text_raw, text_clean, redacted, meta_json, "
            "updated_at_ms) "
            "VALUES ('sp_dt:locked_overlap', 'desktop_frames', 'win', 'b1', 'frame', ?, ?, 'DingTalk.exe', "
            "'私密薪酬表', NULL, 'comm', 'rapidocr', '私密薪酬演示案例', '私密薪酬演示案例', 0, '{}', ?)",
            (BASE_UTC_MS + 510_000, BASE_UTC_MS + 520_000, BASE_UTC_MS + 520_000),
        )
        # Re-segmentation replaced both: the first one's time is ordinary again, a locked one stays hidden
        for sid, gov, start_ms, end_ms in (
            ('scn_replaced', {}, BASE_UTC_MS + 195_000, BASE_UTC_MS + 245_000),
            (locked_sid, {'local_private_lock': True}, BASE_UTC_MS + 500_000, BASE_UTC_MS + 560_000),
        ):
            con.execute(
                'INSERT OR REPLACE INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, lifecycle, tx_state, '
                'scene_type, scene_type_confidence, primary_device_id, tracks_json, sub_windows_json, governance_json, '
                "l1_cache_key, l1_content_hash, l1_rule_ver, updated_at_ms) "
                "VALUES (?, '2026-12-07', ?, ?, 'tombstoned', "
                "'complete', 'meeting', 0.9, 'win', '[]', '[]', ?, 'k', 'h', 'v1', ?)",
                (sid, start_ms, end_ms, json.dumps(gov), end_ms),
            )
        rfts.rebuild_fts(con)
        con.commit()
        con.close()

        cloud = ReEngMCPServer(self.db_path, profile='cloud')

        # 1) Browse DingTalk OCR by date with consecutive deduplication, secret scrubbing, and locked-window exclusion
        ocr_res = self._call(cloud, 'reeng_screen_ocr', {
            'date': '2026-12-07',
            'app_name': 'dingtalk',
            'capture_kind': 'frame',
            'max_chars': 150,
            'limit': 10,
        })
        self.assertTrue(ocr_res['ok'])
        self.assertEqual(ocr_res['count'], 2)
        self.assertFalse(ocr_res['has_more'])
        # First item merged sp_dt:1 + sp_dt:2
        self.assertEqual(ocr_res['items'][0]['span_id'], 'sp_dt:1')
        self.assertEqual(ocr_res['items'][0]['merged_spans'], 2)
        self.assertEqual(ocr_res['items'][0]['end_iso'], '2026-12-07T08:03:45.000+08:00')
        # Second item scrubbed & truncated
        item2 = ocr_res['items'][1]
        self.assertEqual(item2['span_id'], 'sp_dt:3')
        self.assertTrue(item2.get('text_truncated'))
        self.assertNotIn('sk-1234567890abcdefghijklmnop', item2['text'])
        self.assertNotIn('D:\\secret\\case_b.png', item2['text'])
        self.assertIn('参考案例B', item2['text'])
        # Redacted & locked-scene-overlapping spans excluded
        returned_ids = {it['span_id'] for it in ocr_res['items']}
        self.assertNotIn('sp_dt:redacted', returned_ids)
        self.assertNotIn('sp_dt:locked_overlap', returned_ids)

        # 2) dedupe=False + limit=1 reports has_more=True
        ocr_nodup = self._call(cloud, 'reeng_screen_ocr', {
            'date': '2026-12-07',
            'app_name': 'DingTalk',
            'dedupe': False,
            'limit': 1,
        })
        self.assertEqual(ocr_nodup['count'], 1)
        self.assertTrue(ocr_nodup['has_more'])

        # 3) Browse by normal scene_id vs blocked scene_id
        ocr_scene = self._call(cloud, 'reeng_screen_ocr', {'scene_id': self.scene_id})
        self.assertTrue(ocr_scene['ok'])
        self.assertEqual(ocr_scene['scene_id'], self.scene_id)
        self.assertEqual([it['span_id'] for it in ocr_scene['items']], ['sp_ui:1'])

        ocr_locked = self._call(cloud, 'reeng_screen_ocr', {'scene_id': locked_sid})
        self.assertFalse(ocr_locked['ok'])
        self.assertTrue(ocr_locked['blocked'])

        # 4) Cloud enforces time window requirement & <= 24h cap
        err_missing = cloud.handle_message({
            'jsonrpc': '2.0', 'id': 11, 'method': 'tools/call',
            'params': {'name': 'reeng_screen_ocr', 'arguments': {'app_name': 'DingTalk'}},
        })
        self.assertTrue(err_missing['result']['isError'])

        err_wide = cloud.handle_message({
            'jsonrpc': '2.0', 'id': 12, 'method': 'tools/call',
            'params': {
                'name': 'reeng_screen_ocr',
                'arguments': {'from_iso': '2026-12-06T00:00:00', 'to_iso': '2026-12-08T00:00:00'},
            },
        })
        self.assertTrue(err_wide['result']['isError'])

        # 5) A cloud search with scope='screen' is scrubbed and skips locked scenes; scope='audio' stays semantic
        scr_hit = self._call(cloud, 'reeng_search', {'query': '参考案例B', 'scope': 'screen', 'app_name': 'DingTalk'})
        self.assertEqual(scr_hit['scope'], 'screen')
        self.assertEqual(scr_hit['count'], 1)
        self.assertEqual(scr_hit['items'][0]['span_id'], 'sp_dt:3')
        self.assertNotIn('sk-1234567890abcdefghijklmnop', scr_hit['items'][0]['text'])
        self.assertNotIn('D:\\secret\\case_b.png', scr_hit['items'][0]['text'])

        scr_locked = self._call(cloud, 'reeng_search', {'query': '私密薪酬演示案例', 'scope': 'screen'})
        self.assertEqual(scr_locked['scope'], 'screen')
        self.assertEqual(scr_locked['count'], 0)

        aud_forced = self._call(cloud, 'reeng_search', {'query': '好的收到谢谢', 'scope': 'audio'})
        self.assertEqual(aud_forced['scope'], 'semantic')
        self.assertEqual(aud_forced['count'], 0)
        self.assertEqual(
            (aud_forced['requested_scope'], aud_forced['effective_scope'], aud_forced['downgraded']),
            ('audio', 'semantic', True),
        )
        self.assertEqual(
            (scr_hit['requested_scope'], scr_hit['effective_scope'], scr_hit['downgraded']), ('screen', 'screen', False)
        )

    def _add_scene_utterances(self, utts: list[tuple[str, int, int, str]]) -> None:
        """Append (utterance_id, start_offset_ms, end_offset_ms, text) to the setUp scene as spk:win:2."""
        con = sqlite3.connect(self.db_path)
        idx = con.execute(
            'SELECT MAX(local_idx) + 1 FROM l1_scene_utterances WHERE scene_id = ?', (self.scene_id,)
        ).fetchone()[0]
        for uid, s_off, e_off, txt in utts:
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, "
                "start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, "
                "speaker_confidence, updated_at_ms) "
                "VALUES (?, 'desktop_win', 'win', 'b1', 'sys', ?, ?, 'exact', ?, ?, 'win:2', 'spk:win:2', 0.9, ?)",
                (uid, BASE_UTC_MS + s_off, BASE_UTC_MS + e_off, txt, txt, BASE_UTC_MS + e_off),
            )
            con.execute(
                "INSERT INTO l1_scene_utterances (scene_id, utterance_id, local_idx, track_role, "
                "effective_speaker_ref, speaker_interpolated) "
                "VALUES (?, ?, ?, 'primary', 'spk:win:2', 0)",
                (self.scene_id, uid, idx),
            )
            idx += 1
        con.commit()
        con.close()

    def test_cloud_evidence_context_window_privacy_and_hard_cut(self) -> None:
        locked_sid = self._insert_locked_private_scene()  # also distills the setUp scene into memory_facts
        # setUp scene: u1 100-105s (decision evidence), u2 108-112s, u3 115-119s
        self._add_scene_utterances([
            ('u_cut', 119_000, 121_000, '我考核的维度依然是'),  # starts 0 ms after u3 ends
            ('u_cmp', 125_000, 128_000, '私下说这个流程真坑别往外传'),
            ('u_path', 130_000, 133_000, '方案放在 D:\\secret\\kpi.xlsx 里'),
            ('u_near', 150_000, 152_000, '五十秒后的补充说明'),
            ('u_far', 200_000, 203_000, '一百秒后的无关闲聊'),
        ])
        con = sqlite3.connect(self.db_path)
        fid = con.execute(
            "SELECT fact_id FROM memory_facts WHERE source_scene_id = ? AND fact_type = 'decision'", (self.scene_id,),
        ).fetchone()[0]
        con.close()
        cloud = ReEngMCPServer(self.db_path, profile='cloud')

        by_fact = self._call(cloud, 'reeng_evidence_context', {'fact_id': fid, 'window_seconds': 999})
        self.assertTrue(by_fact['ok'])
        self.assertEqual(by_fact['window_ms'], 60_000)
        self.assertEqual(by_fact['fact']['object_value'], '采用二档报价')
        self.assertEqual(by_fact['fact']['review_state'], 'unreviewed')
        self.assertEqual(by_fact['anchor_utterance_ids'], ['u1'])
        utts = {u['utterance_id']: u for u in by_fact['utterances']}
        # ±60s around u1 (ends at 105s) reaches u_near (150s) but not u_far (200s)
        self.assertEqual(list(utts), ['u1', 'u2', 'u3', 'u_cut', 'u_cmp', 'u_path', 'u_near'])
        self.assertTrue(utts['u1']['is_anchor'])
        self.assertFalse(utts['u2']['is_anchor'])
        self.assertEqual(utts['u1']['text'], '周五前把报价单发给你')
        self.assertEqual(utts['u_cut']['gap_ms_from_prev'], 0)
        self.assertIsNone(utts['u_cmp']['text'])
        self.assertEqual(utts['u_cmp']['redacted'], 'personal_complaint')
        self.assertNotIn('D:\\secret\\kpi.xlsx', utts['u_path']['text'])
        self.assertIn('方案放在', utts['u_path']['text'])

        # (scene_id, utterance_id) anchor; window clamps up to 30s, which stops before u_near
        by_utt = self._call(
            cloud, 'reeng_evidence_context', {'scene_id': self.scene_id, 'utterance_id': 'u1', 'window_seconds': 5}
        )
        self.assertEqual(by_utt['window_ms'], 30_000)
        self.assertEqual(
            [u['utterance_id'] for u in by_utt['utterances']], ['u1', 'u2', 'u3', 'u_cut', 'u_cmp', 'u_path']
        )

        # Locked scenes are refused by fact and by scene, without any transcript
        for args in ({'fact_id': 'mf_priv'}, {'scene_id': locked_sid, 'utterance_id': 'u1'}):
            blocked = self._call(cloud, 'reeng_evidence_context', args)
            self.assertFalse(blocked['ok'])
            self.assertTrue(blocked['blocked'])
            self.assertNotIn('utterances', blocked)

        # An utterance also linked to a locked scene stays private; gaps still refer to the scene order
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO l1_scene_utterances (scene_id, utterance_id, local_idx, track_role, effective_speaker_ref, "
            "speaker_interpolated) "
            "VALUES (?, 'u3', 0, 'primary', 'spk:self', 0)",
            (locked_sid,),
        )
        con.commit()
        con.close()
        shared = self._call(cloud, 'reeng_evidence_context', {'fact_id': fid, 'window_seconds': 60})
        shared_ids = [u['utterance_id'] for u in shared['utterances']]
        self.assertNotIn('u3', shared_ids)
        self.assertEqual(shared['utterances'][shared_ids.index('u_cut')]['gap_ms_from_prev'], 0)

        # Local profile allows wider windows and keeps complaint text
        local = ReEngMCPServer(self.db_path)
        wide = self._call(local, 'reeng_evidence_context', {'fact_id': fid, 'window_seconds': 120})
        wide_utts = {u['utterance_id']: u for u in wide['utterances']}
        self.assertIn('u_far', wide_utts)
        self.assertEqual(wide_utts['u_cmp']['text'], '私下说这个流程真坑别往外传')

        bad = cloud.handle_message({
            'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
            'params': {'name': 'reeng_evidence_context', 'arguments': {'scene_id': self.scene_id}},
        })
        self.assertTrue(bad['result']['isError'])

    def test_cloud_evidence_context_byte_cap_drops_farthest_first(self) -> None:
        filler = '项目进度讨论' * 50  # 300 chars, ~900 bytes per utterance
        self._add_scene_utterances(
            [(f'f{k:02d}', 119_000 + k * 1000, 119_800 + k * 1000, filler) for k in range(1, 41)]
        )
        cloud = ReEngMCPServer(self.db_path, profile='cloud')
        resp = cloud.handle_message({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {
                'name': 'reeng_evidence_context',
                'arguments': {'scene_id': self.scene_id, 'utterance_id': 'u3', 'window_seconds': 60},
            },
        })
        text = resp['result']['content'][0]['text']
        self.assertLessEqual(len(text.encode('utf-8')), 24_576)
        res = json.loads(text)
        self.assertTrue(res['truncated'])
        self.assertNotIn('pagination', res)
        ids = [u['utterance_id'] for u in res['utterances']]
        self.assertIn('u3', ids)
        self.assertEqual(len(ids) + res['dropped_utterances'], 43)  # u1, u2, u3 and 40 fillers fall in the window
        kept_fillers = sorted(int(i[1:]) for i in ids if i.startswith('f'))
        self.assertGreater(len(kept_fillers), 0)
        self.assertEqual(kept_fillers, list(range(1, len(kept_fillers) + 1)))  # nearest fillers survive

    def test_cloud_oversized_results_paginate_with_full_metadata(self) -> None:
        con = sqlite3.connect(self.db_path)
        for i in range(60):
            con.execute(
                "INSERT INTO memory_facts (fact_id, fact_key, fact_type, subject_ref, predicate, object_value, "
                "valid_from_ms, recorded_at_ms, status, confidence, source_scene_id, source_item_id, meta_json, "
                "updated_at_ms) "
                "VALUES (?, ?, 'decision', 'spk:self', 'decided:报价', ?, ?, ?, 'active', 0.9, ?, ?, '{}', ?)",
                (
                    f'fct_page_{i:02d}', f'fk_{i}', f'第{i}条长决策' + '细节' * 60, BASE_UTC_MS + i * 1000, BASE_UTC_MS,
                    self.scene_id, f'dec_{i}', BASE_UTC_MS,
                ),
            )
        con.commit()
        con.close()

        full = self._call(
            ReEngMCPServer(self.db_path, profile='cloud', max_result_bytes=10_000_000), 'reeng_memory_facts',
            {'limit': 50},
        )
        self.assertEqual(full['count'], 50)
        paged = ReEngMCPServer(self.db_path, profile='cloud', max_result_bytes=4096)
        schema = next(t for t in paged.active_tools() if t['name'] == 'reeng_memory_facts')['inputSchema']
        self.assertIn('result_page', schema['properties'])

        facts: list[dict] = []
        page, total_pages = 1, None
        while page is not None:
            resp = paged.handle_message({
                'jsonrpc': '2.0', 'id': page, 'method': 'tools/call',
                'params': {'name': 'reeng_memory_facts', 'arguments': {'limit': 50, 'result_page': page}},
            })
            text = resp['result']['content'][0]['text']
            self.assertLessEqual(len(text.encode('utf-8')), 4096)
            res = json.loads(text)
            # Scalar metadata survives on every page
            self.assertEqual((res['ok'], res['count'], res['status']), (True, 50, 'active'))
            pag = res['pagination']
            total_pages = total_pages or pag['total_pages']
            self.assertEqual(pag['total_pages'], total_pages)
            part = next(p for p in pag['parts'] if p['path'] == 'facts')
            self.assertEqual((part['total'], part['offset'], part['count']), (50, len(facts), len(res['facts'])))
            facts.extend(res['facts'])
            page = pag['next_page']
        self.assertGreater(total_pages, 1)
        self.assertEqual(facts, full['facts'])

        beyond = self._call(paged, 'reeng_memory_facts', {'limit': 50, 'result_page': total_pages + 1})
        self.assertEqual(beyond['error'], 'result_page_out_of_range')

    def test_cloud_memory_facts_and_context_block_expose_trust(self) -> None:
        con = sqlite3.connect(self.db_path)
        rows = [
            # Oldest, reviewed; longer text so FTS alone would rank it below the short unverified fact
            (
                'fct_rev', '报价策略按季度复核并同步给财务部门和全体销售团队', 10_000, 0.9,
                {'display_tier': 'auto', 'review_state': 'confirmed', 'confidence': 0.9},
            ),
            ('fct_legacy', '报价策略口径待定', 20_000, 0.68, {}),
            (
                'fct_unv', '报价策略按8天的表', 30_000, 0.68,
                {'display_tier': 'confirm', 'review_state': 'unreviewed', 'confidence': 0.68},
            ),
        ]
        for fid, obj, off, conf, meta in rows:
            con.execute(
                "INSERT INTO memory_facts (fact_id, fact_key, fact_type, subject_ref, predicate, object_value, "
                "valid_from_ms, recorded_at_ms, status, confidence, source_scene_id, source_item_id, meta_json, "
                "updated_at_ms) "
                "VALUES (?, ?, 'decision', 'spk:self', 'decided:报价', ?, ?, ?, 'active', ?, ?, ?, ?, ?)",
                (
                    fid, f'fk_{fid}', obj, BASE_UTC_MS + off, BASE_UTC_MS, conf, self.scene_id, fid, json.dumps(meta),
                    BASE_UTC_MS,
                ),
            )
        from semantic import schema as sem_schema
        sem_schema.rebuild_facts_fts(con)
        con.commit()
        con.close()
        cloud = ReEngMCPServer(self.db_path, profile='cloud')

        mf = self._call(cloud, 'reeng_memory_facts', {'query': '报价策略'})
        by_id = {f['fact_id']: f for f in mf['facts']}
        self.assertEqual(
            {k: by_id['fct_unv'].get(k) for k in ('display_tier', 'review_state', 'trust', 'trust_inferred')},
            {'display_tier': 'confirm', 'review_state': 'unreviewed', 'trust': 'unverified', 'trust_inferred': None},
        )
        self.assertEqual(by_id['fct_rev']['trust'], 'reviewed')
        self.assertFalse({'fact_key', 'valid_from_ms', *by_id['fct_rev']['meta']} & set(by_id['fct_rev']))
        # Legacy rows without recorded fields get a tier inferred from confidence and no review state
        self.assertEqual(
            {k: by_id['fct_legacy'][k] for k in ('display_tier', 'review_state', 'trust', 'trust_inferred')},
            {'display_tier': 'confirm', 'review_state': None, 'trust': 'unverified', 'trust_inferred': True},
        )
        # Newest-first order would put fct_unv first; trusted facts lead instead
        self.assertEqual([f['fact_id'] for f in mf['facts']], ['fct_rev', 'fct_unv', 'fct_legacy'])

        cb = self._call(cloud, 'reeng_context_block', {'query': '报价策略', 'budget_tokens': 1200})
        self.assertIn(
            '[decision|unverified|confirm/unreviewed|0.68] 我 decided:报价: 报价策略按8天的表', cb['block_text']
        )
        self.assertIn('[decision|reviewed|auto/confirmed|0.90]', cb['block_text'])
        self.assertIn('[decision|unverified|confirm/unknown|0.68]', cb['block_text'])
        order = [it['id'] for it in cb['items'] if it['source'] == 'memory_fact']
        self.assertLess(order.index('fct_rev'), order.index('fct_unv'))
        unv_item = next(it for it in cb['items'] if it['id'] == 'fct_unv')
        self.assertEqual(
            (unv_item['trust'], unv_item['display_tier'], unv_item['review_state']),
            ('unverified', 'confirm', 'unreviewed'),
        )

    def _seed_people(self) -> None:
        from semantic import people_sync as ps
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        spans = (('竹影（贾宝玉） 报价机密XYZ-7781', 0), ('竹影（贾宝玉）', 20),
                 ('夜莺（张无忌）', 0), ('夜莺（张无忌）', 30), ('竹影（贾宝玉）', 180))
        # a privacy-locked scene around the 180-minute sighting: the cloud must not learn of it
        gov = {'local_private_lock': True}
        con.execute(
            'INSERT INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, lifecycle, tx_state, scene_type, '
            'scene_type_confidence, primary_device_id, tracks_json, sub_windows_json, governance_json, l1_cache_key, '
            "l1_content_hash, l1_rule_ver, updated_at_ms) VALUES ('scn_people_locked', '2026-12-07', ?, ?, 'sealed', "
            "'complete', 'meeting', 0.9, 'win', '[]', '[]', ?, 'k', 'h', 'v1', ?)",
            (BASE_UTC_MS + 179 * 60_000, BASE_UTC_MS + 181 * 60_000, json.dumps(gov), BASE_UTC_MS),
        )
        for i, (text, minute) in enumerate(spans):
            at = BASE_UTC_MS + minute * 60_000
            con.execute(
                'INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, capture_kind, start_ms, end_ms, '
                'app_name, window_title, category, text_raw, text_clean, updated_at_ms) '
                "VALUES (?, 'desktop_win', 'win', 'frame', ?, ?, 'DingTalk.exe', '钉钉', 'work', ?, ?, ?)",
                (f'scr:p{i}', at, at + 1000, text, text, at),
            )
        con.execute('INSERT INTO speaker_registry VALUES (?, ?, ?, 0, ?, ?)',
                    ('spk:mobile:iphone:7', '贾宝玉', 'claimed', 'confirmed', BASE_UTC_MS))
        lines = (('uc1', 'spk:wincl:31', '我负责这个项目的交付安排'), ('uc2', 'spk:wincl:31', '这周都在跟客户对接方案'),
                 ('um1', 'spk:mobile:iphone:7', '好的我看一下'))
        for i, (uid, ref, text) in enumerate(lines):
            at = BASE_UTC_MS + 130_000 + i * 5000
            con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, start_ms, end_ms, '
                "ts_precision, text_raw, text_clean, speaker_ref, updated_at_ms) "
                "VALUES (?, 'desktop_win', 'win', 'mic', ?, ?, 'exact', ?, ?, ?, ?)",
                (uid, at, at + 3000, text, text, ref, at),
            )
            con.execute('INSERT INTO l1_scene_utterances VALUES (?, ?, ?, ?, ?, 0)',
                        (self.scene_id, 100 + i, uid, 'primary', ref))
        con.commit()
        ps.sync_people(con)
        ps.set_override(con, 'link', '贾宝玉', 'spk:mobile:iphone:7')
        ps.set_override(con, 'link', '张无忌', 'spk:self')
        veto = {'kind': 'score', 'verdict': 'veto', 'total': -3.0, 'items': [], 'presence': {
            'tier': 'speaking_elsewhere', 'scenes': 1, 'scenes_with_evidence': 1, 'vetoes': [
                {'scene_id': self.scene_id, 'date': '2026-12-07', 'tier': 'speaking_elsewhere', 'points': -3.0,
                 'detail': 'same time in scn_people_locked'}]}}
        for cid, raw, name, ref, ev in (('spkc_selfx', 'wincl:40', '张无忌', 'spk:self', []),
                                        ('spkc_veto', 'wincl:41', '贾宝玉', 'spk:mobile:iphone:7', [veto])):
            con.execute('INSERT INTO speaker_claim_candidates VALUES (?, ?, ?, ?, ?, ?, 0.7, 1, ?, ?, ?, ?)',
                        (cid, raw, f'spk:{raw}', name, ref, 'multi_signal', json.dumps(ev), 'pending',
                         BASE_UTC_MS, BASE_UTC_MS))
        con.commit()
        con.close()

    def _err(self, srv: ReEngMCPServer, name: str, args: dict) -> str:
        r = srv.handle_message({'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
                                'params': {'name': name, 'arguments': args}})
        self.assertTrue(r['result']['isError'], msg=f'expected an error for {name} {args}')
        return r['result']['content'][0]['text']

    def test_cloud_people_tools_and_proposals(self) -> None:
        self._seed_people()
        cw = ReEngMCPServer(self.db_path, profile='cloud', cloud_write_tools=_CLOUD_PERMITTED_WRITE_TOOLS)
        ro = ReEngMCPServer(self.db_path, profile='cloud')
        self.assertTrue({'reeng_person_lookup', 'reeng_speaker_context'} <= ro.active_tool_names())
        self.assertNotIn('reeng_propose_speaker_claim', ro.active_tool_names())
        self.assertIn('reeng_propose_speaker_claim', cw.active_tool_names())

        # lookup by nickname: identity fields and counts, never the screen text around the name
        lk = self._call(ro, 'reeng_person_lookup', {'name': '竹影', 'recent_days': 3650})
        self.assertEqual(len(lk['matches']), 1)
        m = lk['matches'][0]
        self.assertEqual((m['real_name'], m['matched_by']), ('贾宝玉', 'nickname'))
        self.assertEqual(m['voices'][0]['speaker_ref'], 'spk:mobile:iphone:7')
        self.assertEqual(sum(m['recent']['sightings_by_day'].values()), 2)
        self.assertEqual(m['sightings_total'], 2)  # the sighting inside the locked scene is not counted
        self.assertNotIn('XYZ-7781', json.dumps(lk, ensure_ascii=False))
        self.assertNotIn('scn_people_locked', json.dumps(lk, ensure_ascii=False))
        self.assertEqual([c['candidate_id'] for c in m['claims']], ['spkc_veto'])
        self.assertEqual(m['claims'][0]['score']['presence']['vetoes'][0]['tier'], 'speaking_elsewhere')
        claims_out = json.dumps(self._call(ro, 'reeng_speaker_claims', {}), ensure_ascii=False)
        self.assertNotIn('scn_people_locked', claims_out)
        self.assertNotIn('scn_people_locked', json.dumps(
            self._call(ro, 'reeng_speaker_context', {'speaker_ref': 'spk:wincl:41'}), ensure_ascii=False))
        self.assertEqual(self._call(ro, 'reeng_person_lookup', {'name': '路人甲'})['matches'], [])
        me = self._call(ro, 'reeng_person_lookup', {'name': '张无忌'})['matches'][0]
        self.assertEqual((me['is_self'], me['claims']), (True, []))  # claims about the user stay local
        local = ReEngMCPServer(self.db_path)
        self.assertEqual([c['candidate_id'] for c in self._call(local, 'reeng_person_lookup', {'name': '张无忌'})
                          ['matches'][0]['claims']], ['spkc_selfx'])

        # speaker context: bounded samples, and "could this be 贾宝玉?" scored from presence without writing
        sc = self._call(ro, 'reeng_speaker_context', {'speaker_ref': 'spk:wincl:31', 'names': ['竹影'], 'samples': 99})
        self.assertEqual(sc['utterances'], 2)
        self.assertTrue(1 <= len(sc['samples']) <= 8)
        hyp = sc['hypotheses'][0]
        self.assertEqual((hyp['real_name'], hyp['presence']['tier']), ('贾宝玉', 'voice_in_scene'))
        self.assertEqual(sc['claims'], [])

        # proposal guardrails
        good = {'speaker_ref': 'spk:wincl:31', 'name': '竹影', 'reason': '同场会议里被叫竹影并回应了交付安排'}
        for bad, why in (
            ({**good, 'speaker_ref': 'spk:win:2'}, 'screen-source'),
            ({**good, 'speaker_ref': 'spk:self'}, 'CAM++'),
            ({**good, 'speaker_ref': 'spk:wincl:999'}, 'not found'),
            ({**good, 'name': '张无忌'}, 'spk:self'),
            ({**good, 'name': '路人甲'}, 'not a known person'),
            ({**good, 'reason': '是他'}, 'reason'),
            ({**good, 'scene_ids': ['scene_nope']}, 'scene not found'),
        ):
            self.assertIn(why, self._err(cw, 'reeng_propose_speaker_claim', bad))

        p1 = self._call(cw, 'reeng_propose_speaker_claim', {**good, 'scene_ids': [self.scene_id]})
        self.assertTrue(p1['created'])
        self.assertEqual((p1['suggested_name'], p1['suggested_ref'], p1['status']),
                         ('贾宝玉', 'spk:mobile:iphone:7', 'pending'))
        self.assertEqual(p1['score']['presence']['tier'], 'voice_in_scene')
        p2 = self._call(cw, 'reeng_propose_speaker_claim', {**good, 'reason': '声音和手机上的贾宝玉很像，语速一致'})
        self.assertEqual((p2['created'], p2['candidate_id']), (False, p1['candidate_id']))
        sc2 = self._call(ro, 'reeng_speaker_context', {'speaker_ref': 'spk:wincl:31'})
        self.assertEqual(len(sc2['claims'][0]['proposals']), 2)

        # once the user rejects it, it is not proposed again
        self._call(cw, 'reeng_resolve_speaker_claim', {'candidate_id': p1['candidate_id'], 'approve': False})
        self.assertIn('rejected', self._err(cw, 'reeng_propose_speaker_claim', good))

        con = sqlite3.connect(self.db_path)
        rows = con.execute("SELECT action_type, requested_by FROM twin_action_audit "
                           "WHERE action_type = 'speaker_claim_propose'").fetchall()
        con.close()
        self.assertEqual(rows, [('speaker_claim_propose', 'cloud_mcp')] * 2)


class StdioCloudWriteFlagTests(unittest.TestCase):
    """stdio serves no cloud writes, so asking for them there must fail loudly instead of being ignored."""

    def test_stdio_refuses_the_cloud_speaker_write_flag(self) -> None:
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'reeng_mcp.py')
        rpc = '\n'.join(json.dumps(m) for m in (
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        )) + '\n'
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, 'reeng.db')
            sqlite3.connect(db).close()

            def run(*flags: str) -> subprocess.CompletedProcess:
                return subprocess.run([sys.executable, script, '--db', db, '--profile', 'cloud', *flags], input=rpc,
                                      capture_output=True, text=True, encoding='utf-8', timeout=60)

            refused = run('--allow-cloud-speaker-write')
            self.assertEqual(refused.returncode, 2)
            self.assertIn('--allow-cloud-speaker-write works only with --transport http', refused.stderr)
            self.assertEqual(refused.stdout, '')

            plain = run()
            self.assertEqual(plain.returncode, 0, plain.stderr)
            [listed] = [m for m in map(json.loads, plain.stdout.splitlines()) if m.get('id') == 2]
            names = {t['name'] for t in listed['result']['tools']}
            self.assertEqual(names & _CLOUD_PERMITTED_WRITE_TOOLS, set())
            self.assertEqual(names, set(_CLOUD_READ_TOOL_NAMES))


if __name__ == '__main__':
    unittest.main()
