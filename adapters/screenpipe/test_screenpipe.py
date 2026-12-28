"""Screenpipe adapter: transcript and screen sync, live lines in queries, snapshots, WIN diarization.

The fake Screenpipe here is a function answering /raw_sql (and /search) queries over a few rows.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, '..', '..', 'core', 'ingest'), os.path.join(_HERE, '..', '..', 'core'),
           os.path.join(_HERE, '..')):
    if os.path.abspath(_p) not in sys.path:
        sys.path.insert(0, os.path.abspath(_p))

import reeng_diarize as rdi
import reeng_fts as rfts
import reeng_ingest as ri
import reeng_ocr as rocr
import reeng_query as rq
import reeng_screen as rss
import screen_source as ssrc

from screenpipe import client as spc
from screenpipe import screen_sync as scs
from screenpipe import snapshots
from screenpipe import source as sp_source
from screenpipe import transcript_sync as sps

SP_CFG = {'screen_source': 'screenpipe'}   # Screenpipe's WIN defaults; no config.json is read


def use_fake(test: unittest.TestCase, raw_sql_fn) -> None:
    """Make a Screenpipe source answering /raw_sql with raw_sql_fn the active screen source for this test."""
    prev = ssrc.use(sp_source.ScreenpipeSource(SP_CFG, raw_sql_fn=raw_sql_fn))
    test.addCleanup(ssrc.use, prev)


class ScreenSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        prev = ssrc.use(sp_source.ScreenpipeSource(SP_CFG))
        self.addCleanup(ssrc.use, prev)
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_p0_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.cfg_path = os.path.join(self.tmpdir, 'config.json')
        with open(self.cfg_path, 'w', encoding='utf-8') as f:
            json.dump({'reference_clock': 'utc', 'display_utc_offset_min': 480, 'display_tz_label': '北京时间'}, f)
        self._patches = [
            mock.patch.object(ri, 'ROOT', self.tmpdir),
            mock.patch.object(ri, 'DB_PATH', self.db_path),
            mock.patch.object(ri, 'CONFIG_PATH', self.cfg_path),
            mock.patch.object(ri, 'MEDIA_DIR', os.path.join(self.tmpdir, 'media')),
            mock.patch.object(ri, 'INBOX_DIR', os.path.join(self.tmpdir, 'inbox')),
            mock.patch.object(ri, 'LOG_PATH', os.path.join(self.tmpdir, 'logs', 'ingest.log')),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_legacy_db_upgrade_tx_safety_and_fts_consistency(self) -> None:
        # Build a pre-FTS DB containing an existing utterance row before schema upgrade
        con0 = sqlite3.connect(self.db_path)
        con0.executescript(ri.SCHEMA)
        con0.execute(
            "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, "
            "start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms) "
            "VALUES ('utt_old_1', 'cf_inbox', 'iphone', NULL, 'mic', 1796600001000, 1796600004000, 'exact', "
            "'老的报价单内容 payment café', '老的报价单内容 payment café', '{}', 1796600004000)"
        )
        con0.commit()
        con0.close()

        # Opening via ri.db() upgrades schema & backfills historical FTS atomically
        con = ri.db()
        try:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM l0_utterances_fts').fetchone()[0], 1)

            # Old row must remain searchable even after inserting a newer row
            sps.sync(con, raw_sql_fn=lambda q: [
                {'id': 1, 'cid': 1, 'ts': '2026-12-07T10:00:20Z', 's': 0.0, 'e': 3.0,
                 'inp': True, 'spk': 1, 'tx': '新语音测试', 'fp': 'mic.mp4'}
            ] if 't.id > 0' in q else (
                [{'id': 1, 'cid': 1, 'ts': '2026-12-07T10:00:20Z', 's': 0.0, 'e': 3.0,
                  'inp': True, 'spk': 1, 'tx': '新语音测试', 'fp': 'mic.mp4'}]
                if 't.id <= 0' in q else [{'h': '2026-12-07T10:00:00Z'}]
            ))
            old_hit = rq.query_search(con, '报价单', scope='audio')
            self.assertEqual(old_hit['count'], 1)
            self.assertEqual(old_hit['items'][0]['utterance_id'], 'utt_old_1')

            # Prefix ASCII ("pay" -> "payment") & diacritic folding ("cafe" -> "café") & unindexed fallback ("한글")
            self.assertEqual(rq.query_search(con, 'pay', scope='audio')['count'], 1)
            self.assertEqual(rq.query_search(con, 'cafe', scope='audio')['count'], 1)

            # sp_sync update + delete (with Screenpipe horizon present) keep FTS in sync
            sps.sync(con, full=True, raw_sql_fn=lambda q: [
                {'id': 1, 'cid': 1, 'ts': '2026-12-07T10:00:20Z', 's': 0.0, 'e': 3.0,
                 'inp': True, 'spk': 1, 'tx': '改写后的纪要', 'fp': 'mic.mp4'}
            ] if 't.id > 0' in q else (
                [{'id': 1, 'cid': 1, 'ts': '2026-12-07T10:00:20Z', 's': 0.0, 'e': 3.0,
                  'inp': True, 'spk': 1, 'tx': '改写后的纪要', 'fp': 'mic.mp4'}]
                if 't.id <= 0' in q else [{'h': '2026-12-07T10:00:00Z'}]
            ))
            self.assertEqual(rq.query_search(con, '新语音', scope='audio')['count'], 0)
            self.assertEqual(rq.query_search(con, '纪要', scope='audio')['count'], 1)

            sps.sync(con, full=True, raw_sql_fn=lambda q: [{'h': '2026-12-06T00:00:00Z'}] if 'MIN(' in q else [])
            self.assertEqual(rq.query_search(con, '纪要', scope='audio')['count'], 0)

            # purge_batch removes FTS rows cleanly
            con.execute(
                "INSERT INTO ingest_batches VALUES ('bat_p', 'cf_inbox', 'iphone', 1, 1, 2, 0, 'ingesting', '{}', "
                "'cf:p', NULL)"
            )
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, "
                "start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms) "
                "VALUES ('utt_p1', 'cf_inbox', 'iphone', 'bat_p', 'mic', 1, 2, 'exact', '临时内容', '临时内容', '{}', "
                "1)"
            )
            rfts.upsert_utterance_fts(con, 'utt_p1', '临时内容')
            con.commit()
            ri.purge_batch(con, 'bat_p', 'med_none', 'test err', rollback=False)
            self.assertEqual(rq.query_search(con, '临时内容', scope='audio')['count'], 0)

            # rebuild_fts must NOT commit an open caller transaction
            con.execute('BEGIN IMMEDIATE')
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, "
                "start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms) "
                "VALUES ('utt_tx_test', 'cf_inbox', 'iphone', NULL, 'mic', 1, 2, 'exact', '未提交测试', '未提交测试', "
                "'{}', 1)"
            )
            rfts.rebuild_fts(con)
            self.assertTrue(con.in_transaction)
            con.rollback()
            self.assertEqual(rq.query_search(con, '未提交测试', scope='audio')['count'], 0)
        finally:
            con.close()

    def test_screen_sync_settle_pagination_coalesce_full_and_cli(self) -> None:
        con = ri.db()
        try:
            con.execute(
                "INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method) "
                "VALUES ('win', 1796600000000, 20000, 50, 'sntp:test')"
            )
            con.commit()
            sps.sync(con, raw_sql_fn=lambda q: [
                {'id': 1, 'cid': 1, 'ts': '2026-12-07T10:00:20Z', 's': 0.0, 'e': 3.0,
                 'inp': True, 'spk': 2, 'tx': '我下午发报价单到邮箱', 'fp': 'mic.mp4'},
            ] if 't.id > 0' in q else [])

            now_test_ms = rq.parse_iso_ms('2026-12-07T10:10:00Z')
            frames_meta = [
                # Frames 1 & 2: identical except taskbar clock 10:00 -> 10:01 -> must coalesce!
                {
                    'id': 1, 'timestamp': '2026-12-07T10:00:20Z', 'app_name': 'WindowsTerminal.exe',
                    'window_name': 'PowerShell', 'browser_url': None, 'focused': 1, 'capture_trigger': 'idle',
                    'text_source': 'hybrid', 'device_name': 'DISPLAY1', 'payload_full_text_length': 10,
                    'payload_accessibility_length': 10,
                },
                {
                    'id': 2, 'timestamp': '2026-12-07T10:01:20Z', 'app_name': 'WindowsTerminal.exe',
                    'window_name': 'PowerShell', 'browser_url': None, 'focused': 1, 'capture_trigger': 'idle',
                    'text_source': 'hybrid', 'device_name': 'DISPLAY1', 'payload_full_text_length': 10,
                    'payload_accessibility_length': 10,
                },
                # Frame 3: different monitor -> must NOT coalesce with frame 2
                {
                    'id': 3, 'timestamp': '2026-12-07T10:01:40Z', 'app_name': 'chrome.exe', 'window_name': '海鸥调研',
                    'browser_url': 'https://camera.example.com/spec?a=1', 'focused': 1,
                    'capture_trigger': 'window_focus', 'text_source': 'accessibility', 'device_name': 'DISPLAY2',
                    'payload_full_text_length': 30, 'payload_accessibility_length': 30,
                },
                # Frame 4: unredacted right now, later becomes redacted via --full test
                {
                    'id': 4, 'timestamp': '2026-12-07T10:02:00Z', 'app_name': '1Password.exe',
                    'window_name': '1Password Vault', 'browser_url': None, 'focused': 1,
                    'capture_trigger': 'window_focus', 'text_source': 'ocr', 'device_name': 'DISPLAY1',
                    'payload_full_text_length': 20, 'payload_accessibility_length': 0,
                },
                # Frame 5: settled, payload_full_text_length>0, OCR missing on first call!
                {
                    'id': 5, 'timestamp': '2026-12-07T10:03:00Z', 'app_name': 'chrome.exe',
                    'window_name': '等待OCR窗口', 'browser_url': 'https://example.org', 'focused': 1,
                    'capture_trigger': 'idle', 'text_source': 'ocr', 'device_name': 'DISPLAY1',
                    'payload_full_text_length': 25, 'payload_accessibility_length': 0,
                },
                # Frame 6: inside settle_sec=120 window (10:09:30 when now=10:10:00)
                {
                    'id': 6, 'timestamp': '2026-12-07T10:09:30Z', 'app_name': 'chrome.exe', 'window_name': '未稳定窗口',
                    'browser_url': 'https://example.org', 'focused': 1, 'capture_trigger': 'idle', 'text_source': 'ocr',
                    'device_name': 'DISPLAY1', 'payload_full_text_length': 25, 'payload_accessibility_length': 0,
                },
            ]
            search_items = [
                {'type': 'OCR', 'content': {'frame_id': 1, 'text': '终 端 命 令 行 10:00'}},
                {'type': 'OCR', 'content': {'frame_id': 2, 'text': '终 端 命 令 行 10:01'}},
                {'type': 'OCR', 'content': {'frame_id': 3, 'text': '相机项目调研报告及报价单确认'}},
                {'type': 'OCR', 'content': {'frame_id': 4, 'text': '密码 secret_xyz'}},
            ]
            ui_rows = [
                {'id': 10, 'timestamp': '2026-12-07T10:05:20Z', 'event_type': 'app_switch',
                 'app_name': 'DingTalk.exe', 'window_title': '钉钉', 'browser_url': 'https://a.example.com/1',
                 'text_content': '张三', 'element_role': 'ListItem', 'element_name': '报价群'},
                {'id': 11, 'timestamp': '2026-12-07T10:06:20Z', 'event_type': 'window_focus',
                 'app_name': 'DingTalk.exe', 'window_title': '钉钉', 'browser_url': 'https://b.example.com/2',
                 'text_content': '赵六', 'element_role': 'ListItem', 'element_name': '发送样板'},
            ]

            def fake_sql(q):
                lim = int(q.split('LIMIT ')[1].split()[0]) if 'LIMIT ' in q else 1000
                if 'FROM frames' in q:
                    m_id = int(q.split('id > ')[1].split()[0])
                    return [r for r in frames_meta if r['id'] > m_id][:lim]
                if 'FROM _bulk_logical_ui_events' in q:
                    m_id = int(q.split('id > ')[1].split()[0])
                    return [r for r in ui_rows if r['id'] > m_id][:lim]
                return []

            # Simulate server returning small page size=2 even when client asked limit=100
            def fake_http_small_pages(path):
                off = int(path.split('offset=')[1].split('&')[0])
                return {
                    'data': search_items[off : off + 2],
                    'pagination': {'limit': 2, 'offset': off, 'total': len(search_items)},
                }

            res = scs.sync(con, raw_sql_fn=fake_sql, http_get_fn=fake_http_small_pages, now_ms=now_test_ms)
            self.assertTrue(res['ok'])
            # Frames 1 and 2 become one span, 3 one, 4 (redacted) one; 5 holds the watermark, so 6 waits
            self.assertEqual(res['frames']['inserted'], 3)
            self.assertEqual(res['frames']['max_id'], 4)
            self.assertEqual(res['frames']['missing_text'], 1)
            self.assertEqual(res['frames']['deferred_unsettled'], 1)
            self.assertTrue(res['frames']['has_more'])
            # UI events 10 & 11 have different domains (a.example.com vs b.example.com), so they stay 2 spans
            self.assertEqual(res['ui_events']['inserted'], 2)

            # Frame 5 OCR arrives and frame 6 settles on later run -> watermark catches up to 6
            search_items.extend([
                {'type': 'OCR', 'content': {'frame_id': 5, 'text': '延迟到达的OCR正文'}},
                {'type': 'OCR', 'content': {'frame_id': 6, 'text': '后来稳定的正文'}},
            ])
            res2 = scs.sync(
                con, raw_sql_fn=fake_sql, http_get_fn=fake_http_small_pages,
                include_ui=False, now_ms=now_test_ms + 300_000,
            )
            self.assertEqual(res2['frames']['max_id'], 6)
            self.assertEqual(rq.query_search(con, '延迟到达', scope='screen')['count'], 1)

            # Test frame cross-round tail coalescing on DISPLAY1
            frames_meta.append({
                'id': 7, 'timestamp': '2026-12-07T10:10:10Z', 'app_name': 'chrome.exe', 'window_name': '未稳定窗口',
                'browser_url': 'https://example.org', 'focused': 1, 'capture_trigger': 'idle', 'text_source': 'ocr',
                'device_name': 'DISPLAY1', 'payload_full_text_length': 25, 'payload_accessibility_length': 0,
            })
            search_items.append({'type': 'OCR', 'content': {'frame_id': 7, 'text': '后来稳定的正文'}})
            res3 = scs.sync(
                con, raw_sql_fn=fake_sql, http_get_fn=fake_http_small_pages,
                include_ui=False, now_ms=now_test_ms + 600_000,
            )
            self.assertEqual(res3['frames']['inserted'], 0)
            self.assertEqual(res3['frames']['coalesced_existing'], 1)

            # Test --full retention horizon protection (pruned frames 1..2 survive --full!) & stale span removal
            con.execute(
                "INSERT INTO l0_screen_spans VALUES ('sp_frame:999', 'screenpipe_frames', 'win', NULL, 'frame', "
                "1, 2, 'chrome.exe', 'stale', NULL, 'browser', 'ocr', 'stalebody', 'stalebody', 0, "
                "'{\"first_id\":999,\"last_id\":999}', 1)"
            )
            con.commit()
            pruned_frames = [r for r in frames_meta if r['id'] >= 3]
            def fake_sql_pruned(q):
                lim = int(q.split('LIMIT ')[1].split()[0]) if 'LIMIT ' in q else 1000
                if 'FROM frames' in q:
                    m_id = int(q.split('id > ')[1].split()[0])
                    return [r for r in pruned_frames if r['id'] > m_id][:lim]
                return fake_sql(q)

            res_full = scs.sync(
                con, raw_sql_fn=fake_sql_pruned, http_get_fn=fake_http_small_pages,
                full=True, now_ms=now_test_ms + 600_000,
            )
            self.assertTrue(res_full['ok'])
            self.assertTrue(res_full['ui_events']['ok'])
            # Pruned frame span sp_frame:1 must survive --full; obsolete sp_frame:999 (>= min_id=3) must be deleted
            self.assertIsNotNone(con.execute("SELECT 1 FROM l0_screen_spans WHERE span_id='sp_frame:1'").fetchone())
            self.assertIsNone(con.execute("SELECT 1 FROM l0_screen_spans WHERE span_id='sp_frame:999'").fetchone())
            # Stale unreferenced orphan spfb_/spub_ ingest_batches cleaned up
            orphan_cnt = con.execute(
                "SELECT COUNT(*) FROM ingest_batches WHERE source_adapter IN ('screenpipe_frames', 'screenpipe_ui') "
                "AND batch_id NOT IN (SELECT DISTINCT ingest_batch_id FROM l0_screen_spans "
                "WHERE ingest_batch_id IS NOT NULL)"
            ).fetchone()[0]
            self.assertEqual(orphan_cnt, 0)

            # Test --full with empty /search snapshot backfill (P2-R3-1 Scenario A)
            def empty_ocr_http(_path: str) -> dict:
                return {'data': [], 'pagination': {'total': 0}}

            res_full_empty = scs.sync(
                con, raw_sql_fn=fake_sql_pruned, http_get_fn=empty_ocr_http,
                full=True, include_ui=False, now_ms=now_test_ms + 3_600_000,
            )
            self.assertTrue(res_full_empty['ok'])
            row3 = con.execute("SELECT text_clean FROM l0_screen_spans WHERE span_id='sp_frame:3'").fetchone()
            self.assertIsNotNone(row3)
            self.assertIn('报价单确认', row3['text_clean'])

            # With --full, the span of frames 1..4 survives although Screenpipe has pruned frames 1 and 2
            con.execute(
                "UPDATE l0_screen_spans SET start_ms=10, end_ms=20, app_name='chrome.exe', window_title='跨界历史', "
                "domain=NULL, category='browser', text_raw='跨界独有内容', text_clean='跨界独有内容', redacted=0, "
                "meta_json='{\"first_id\":1,\"last_id\":4,\"device_name\":\"DISPLAY1\"}', updated_at_ms=20 "
                "WHERE span_id='sp_frame:1'"
            )
            rfts.upsert_screen_fts(con, 'sp_frame:1', 'chrome.exe', '跨界历史', None, '跨界独有内容')
            con.commit()
            scs.sync(
                con, raw_sql_fn=fake_sql_pruned, http_get_fn=fake_http_small_pages,
                full=True, include_ui=False, now_ms=now_test_ms + 3_600_000,
            )
            self.assertIsNotNone(con.execute("SELECT 1 FROM l0_screen_spans WHERE span_id='sp_frame:1'").fetchone())

            # Test local-only screen-reredact catches legacy leaked secret/domain without needing Screenpipe
            con.execute(
                "INSERT INTO l0_screen_spans VALUES ('sp_ui:777', 'screenpipe_ui', 'win', NULL, 'ui_event', "
                "50, 51, 'chrome.exe', 'Google Password Manager', NULL, 'browser', 'ui_event', "
                "'old_pw_text', 'old_pw_text', 0, '{\"first_id\":777,\"last_id\":777}', 50)"
            )
            rfts.upsert_screen_fts(con, 'sp_ui:777', 'chrome.exe', 'Google Password Manager', None, 'old_pw_text')
            con.commit()
            rr_res = rss.reredact_screen_spans(con)
            self.assertGreaterEqual(rr_res['newly_redacted'], 1)
            self.assertEqual(rq.query_search(con, 'old_pw_text', scope='screen')['count'], 0)

            # Test bounded max_frames chunk budget returns has_more=True then False
            res_cap = scs.sync(
                con, raw_sql_fn=fake_sql, http_get_fn=fake_http_small_pages,
                full=True, include_ui=False, max_frames=3, now_ms=now_test_ms + 600_000,
            )
            self.assertEqual(res_cap['frames']['fetched'], 3)
            self.assertTrue(res_cap['frames']['has_more'])
            res_tail = scs.sync(
                con, raw_sql_fn=fake_sql, http_get_fn=fake_http_small_pages,
                include_ui=False, max_frames=10, now_ms=now_test_ms + 600_000,
            )
            self.assertFalse(res_tail['frames']['has_more'])
            self.assertEqual(res_tail['frames']['max_id'], 7)

            # Test stream error isolation in sync() when new frame triggers /search failure
            frames_meta.append({
                'id': 8, 'timestamp': '2026-12-07T10:12:00Z', 'app_name': 'chrome.exe', 'window_name': '新页',
                'browser_url': 'https://example.org', 'focused': 1, 'capture_trigger': 'idle', 'text_source': 'ocr',
                'device_name': 'DISPLAY1', 'payload_full_text_length': 10, 'payload_accessibility_length': 0,
            })
            ui_rows.append({
                'id': 12, 'timestamp': '2026-12-07T10:15:00Z', 'event_type': 'app_switch',
                'app_name': 'Alma.exe', 'window_title': 'Alma - 独立报错验证', 'browser_url': None,
                'text_content': '独立验证', 'element_role': 'Text', 'element_name': '',
            })
            res_err = scs.sync(
                con,
                raw_sql_fn=fake_sql,
                http_get_fn=lambda _p: (_ for _ in ()).throw(RuntimeError('search down')),
                now_ms=now_test_ms + 900_000,
            )
            self.assertFalse(res_err['ok'])
            self.assertFalse(res_err['frames']['ok'])
            self.assertTrue(res_err['ui_events']['ok'])
            self.assertEqual(res_err['ui_events']['inserted'], 1)

            # Search checks
            self.assertEqual(rq.query_search(con, 'secret_xyz', scope='screen')['count'], 0)
            self.assertEqual(rq.query_search(con, '终端', scope='screen')['count'], 1)
            all_hit = rq.query_search(con, '报价单', scope='all')
            self.assertEqual(all_hit['audio_count'], 1)
            self.assertEqual(all_hit['screen_count'], 1)
            self.assertEqual(all_hit['count'], 2)
            # --only-estimated must exclude screen items
            self.assertEqual(rq.query_search(con, '报价单', scope='all', only_estimated=True)['screen_count'], 0)
            # 1-char CJK
            self.assertEqual(rq.query_search(con, '鸥', scope='screen')['count'], 1)

            # Fullwidth LIKE fallback check (when query includes unindexed symbol alongside fullwidth ASCII)
            con.execute(
                "INSERT INTO l0_screen_spans VALUES ('sp_ui:888', 'screenpipe_ui', 'win', NULL, 'ui_event', "
                "60, 61, 'WindowsTerminal.exe', 'WiFi设置 × 测试', NULL, 'terminal', 'ui_event', 'wifi config ×', "
                "'wifi config ×', 0, '{}', 60)"
            )
            con.commit()
            self.assertEqual(rq.query_search(con, 'ｗｉｆｉ ×', scope='screen')['count'], 1)

            # Verify FTS5 rowid matches source rowid and integrity-check passes on both FTS tables
            mismatched_utt = con.execute(
                'SELECT COUNT(*) FROM l0_utterances_fts f JOIN l0_utterances u ON u.utterance_id = f.utterance_id '
                'WHERE f.rowid != u.rowid'
            ).fetchone()[0]
            self.assertEqual(mismatched_utt, 0)
            indexed = {r[0] for r in con.execute('SELECT rowid FROM l0_screen_fts')}
            visible = {r[0] for r in con.execute('SELECT rowid FROM l0_screen_spans WHERE redacted = 0')}
            self.assertTrue(indexed)
            self.assertLessEqual(indexed, visible)
            con.execute("INSERT INTO l0_utterances_fts(l0_utterances_fts) VALUES('integrity-check')")
            con.execute("INSERT INTO l0_screen_fts(l0_screen_fts) VALUES('integrity-check')")

            summary = rq.query_screen_summary(con, '2026-12-07', tz_mode='utc')
            self.assertIn('tz_offset_min', summary)
            self.assertGreaterEqual(summary['redacted_spans'], 1)
            # Calling scs.sync() directly on an empty pre-FTS connection must succeed cleanly (no dangling tx)
            empty_path = os.path.join(self.tmpdir, 'empty_pre_fts.db')
            con_empty = sqlite3.connect(empty_path)
            con_empty.row_factory = sqlite3.Row
            con_empty.executescript(ri.SCHEMA)
            con_empty.commit()
            empty_res = scs.sync(
                con_empty,
                raw_sql_fn=lambda _q: [],
                http_get_fn=lambda _p: {'data': []},
            )
            self.assertTrue(empty_res['ok'])
            self.assertFalse(con_empty.in_transaction)
            con_empty.close()
        finally:
            con.close()

        # Verify interleaved multi-monitor frames coalesce per monitor (DISPLAY1 + DISPLAY2 + DISPLAY1)
        mm_groups = scs._coalesce_frame_rows(
            [
                {'id': 1, 'timestamp': '2026-12-07T10:00:00Z', 'app_name': 'chrome.exe', 'window_name': 'Doc',
                 'browser_url': 'https://example.com', 'device_name': 'DISPLAY1'},
                {'id': 2, 'timestamp': '2026-12-07T10:00:10Z', 'app_name': 'Code.exe', 'window_name': 'main.py',
                 'browser_url': None, 'device_name': 'DISPLAY2'},
                {'id': 3, 'timestamp': '2026-12-07T10:00:20Z', 'app_name': 'chrome.exe', 'window_name': 'Doc',
                 'browser_url': 'https://example.com', 'device_name': 'DISPLAY1'},
            ],
            {
                1: {'text': 'hello screen 10:00'},
                2: {'text': 'def foo(): pass'},
                3: {'text': 'hello screen 10:01'},
            },
            [],
        )
        self.assertEqual(len(mm_groups), 2)
        self.assertEqual(mm_groups[0]['device_name'], 'DISPLAY1')
        self.assertEqual(mm_groups[0]['frame_count'], 2)

        # Verify P2-N3: coalescing similar long screens appends new lines, and OTP/number diffs stay distinct
        vocab = [
            '郑十说：上午已完成需求文档评审并同步设计稿给研发组同学查收。',
            '李娜反馈：客户端离线缓存模块通过集成测试，延迟稳定在十毫秒以内。',
            '陈敏补充：数据库索引迁移脚本已上传到内网仓库，下午统一灰度发布。',
            '赵磊通知：本周迭代看板增加了性能压测指标与回滚预案检查清单项。',
            '孙婷确认：客户体验官团队预约周四上午开展新版本全流程桌面走查活动。',
            '周杰汇报：语音降噪模型在嘈杂会议室样本上的词错误率下降了四个百分点。',
            '吴刚提醒：安全审计要求所有本地日志脱敏后方可进入全文检索统计索引。',
            '郑洁分享：移动端与桌面端时钟对齐误差控制在三十毫秒左右，表现非常稳定。',
            '钱伟记录：硬件采购审批单已经流转到财务负责人处，预计明早完成打款流程。',
            '冯雪说明：界面高对比度主题适配工作全部收尾，设计验收意见已闭环归档。',
        ]
        base_lines = '\n'.join(f'{ln}（编号{i}）' for i, ln in enumerate(vocab * 2, 1))
        extra_line = '明天下午三点和客户开会确认合同金额'
        chat_groups = scs._coalesce_frame_rows(
            [
                {'id': 10, 'timestamp': '2026-12-07T10:00:00Z', 'app_name': 'Weixin.exe', 'window_name': '微信',
                 'browser_url': None, 'device_name': 'DISPLAY1'},
                {'id': 11, 'timestamp': '2026-12-07T10:00:10Z', 'app_name': 'Weixin.exe', 'window_name': '微信',
                 'browser_url': None, 'device_name': 'DISPLAY1'},
            ],
            {10: {'text': base_lines}, 11: {'text': base_lines + '\n' + extra_line}},
            [],
        )
        self.assertEqual(len(chat_groups), 1)
        self.assertIn(extra_line, chat_groups[0]['text_clean'])

        otp_groups = scs._coalesce_frame_rows(
            [
                {'id': 20, 'timestamp': '2026-12-07T10:00:00Z', 'app_name': 'chrome.exe', 'window_name': 'Portal',
                 'browser_url': 'https://example.org', 'device_name': 'DISPLAY1'},
                {'id': 21, 'timestamp': '2026-12-07T10:00:10Z', 'app_name': 'chrome.exe', 'window_name': 'Portal',
                 'browser_url': 'https://example.org', 'device_name': 'DISPLAY1'},
            ],
            {20: {'text': '金额 100'}, 21: {'text': '金额 98000'}},
            [],
        )
        self.assertEqual(len(otp_groups), 2)

        # Verify P2-R3-2: rolling over into a fresh span once duration > 15min or text > FRAME_COALESCE_TEXT_LIMIT
        roll_lines = '\n'.join(
            f'条目{i}：这是足够长的一行滚动记录文本用于测试超过八千字符时自动切分新片段_{i:04d}' for i in range(1, 260)
        )
        half_txt = roll_lines[:6000]
        full_plus_new = roll_lines[1000:] + '\n末尾超限后新增的关键消息'
        cap_groups = scs._coalesce_frame_rows(
            [
                {'id': 30, 'timestamp': '2026-12-07T10:00:00Z', 'app_name': 'Weixin.exe', 'window_name': '微信',
                 'browser_url': None, 'device_name': 'DISPLAY1'},
                {'id': 31, 'timestamp': '2026-12-07T10:01:00Z', 'app_name': 'Weixin.exe', 'window_name': '微信',
                 'browser_url': None, 'device_name': 'DISPLAY1'},
            ],
            {30: {'text': half_txt}, 31: {'text': full_plus_new}},
            [],
        )
        self.assertEqual(len(cap_groups), 2)
        self.assertIn('末尾超限后新增的关键消息', cap_groups[1]['text_clean'])

        dur_groups = scs._coalesce_frame_rows(
            [
                {'id': 40, 'timestamp': '2026-12-07T10:00:00Z', 'app_name': 'chrome.exe', 'window_name': 'Doc',
                 'browser_url': 'https://example.org', 'device_name': 'DISPLAY1'},
                {'id': 41, 'timestamp': '2026-12-07T10:01:30Z', 'app_name': 'chrome.exe', 'window_name': 'Doc',
                 'browser_url': 'https://example.org', 'device_name': 'DISPLAY1'},
                {'id': 42, 'timestamp': '2026-12-07T10:16:00Z', 'app_name': 'chrome.exe', 'window_name': 'Doc',
                 'browser_url': 'https://example.org', 'device_name': 'DISPLAY1'},
            ],
            {40: {'text': '长文档阅读'}, 41: {'text': '长文档阅读'}, 42: {'text': '长文档阅读'}},
            [],
        )
        # 40->41 is within 15 min (coalesces); 42 is 16 min after 40 start_ms (> FRAME_COALESCE_MAX_SPAN_MS) -> new span
        self.assertEqual(len(dur_groups), 2)

        # Verify CLI commands: rebuild-fts, source-sync (mocked transport), screen-reredact, query screen-day
        buf1 = io.StringIO()
        with contextlib.redirect_stdout(buf1):
            self.assertEqual(ri.main(['reeng_ingest.py', 'rebuild-fts']), 0)
        self.assertTrue(json.loads(buf1.getvalue().splitlines()[-1])['ok'])

        buf_ss = io.StringIO()
        with (
            mock.patch.object(scs, '_default_raw_sql', return_value=lambda _q: []),
            mock.patch.object(scs, '_default_http_get', return_value=lambda _p: {'data': []}),
            mock.patch.object(sps, '_default_raw_sql', return_value=lambda _q: []),
            mock.patch.object(spc, 'auth_token', return_value='tok'),
            contextlib.redirect_stdout(buf_ss),
        ):
            self.assertEqual(ri.main(['reeng_ingest.py', 'source-sync']), 0)
        ss = json.loads(buf_ss.getvalue().splitlines()[-1])
        self.assertEqual(ss['source'], 'screenpipe')
        self.assertTrue(ss['screen']['ok'], ss)
        self.assertNotIn('error', ss['transcripts'])

        buf_rr = io.StringIO()
        with contextlib.redirect_stdout(buf_rr):
            self.assertEqual(ri.main(['reeng_ingest.py', 'screen-reredact']), 0)
        self.assertTrue(json.loads(buf_rr.getvalue().splitlines()[-1])['ok'])

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            self.assertEqual(
                ri.main(['reeng_ingest.py', 'query', 'screen-day', '2026-12-07', '--tz', 'utc', '--json']), 0
            )
        day_json = json.loads(buf2.getvalue())
        self.assertIn('tz_offset_min', day_json)


class QueryAndTranscriptSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        prev = ssrc.use(sp_source.ScreenpipeSource(SP_CFG))
        self.addCleanup(ssrc.use, prev)
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_test_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.cfg_path = os.path.join(self.tmpdir, 'config.json')
        self.media_dir = os.path.join(self.tmpdir, 'media')
        self.inbox_dir = os.path.join(self.tmpdir, 'inbox')
        self.log_path = os.path.join(self.tmpdir, 'logs', 'ingest.log')
        with open(self.cfg_path, 'w', encoding='utf-8') as f:
            json.dump(
                {
                    'reference_clock': 'utc',
                    'display_utc_offset_min': 480,
                    'display_tz_label': '北京时间',
                    'overlap_min_speech_s': 15,
                },
                f,
            )
        self.ffmpeg = shutil.which('ffmpeg') or ri.FFMPEG
        self.ffprobe = shutil.which('ffprobe') or ri.FFPROBE
        self._patches = [
            mock.patch.object(ri, 'ROOT', self.tmpdir),
            mock.patch.object(ri, 'DB_PATH', self.db_path),
            mock.patch.object(ri, 'CONFIG_PATH', self.cfg_path),
            mock.patch.object(ri, 'MEDIA_DIR', self.media_dir),
            mock.patch.object(ri, 'INBOX_DIR', self.inbox_dir),
            mock.patch.object(ri, 'LOG_PATH', self.log_path),
            mock.patch.object(ri, 'FFMPEG', self.ffmpeg),
            mock.patch.object(ri, 'FFPROBE', self.ffprobe),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _seed_query_db(self) -> tuple[int, int]:
        con = ri.db()
        try:
            # 2026-12-05T04:00:00Z = 2026-12-05 12:00:00 +08:00
            t0 = int(dt.datetime(2026, 12, 5, 4, 0, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
            t1 = t0 + 3_600_000  # 05:00Z / 13:00+08
            con.execute(
                "INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method)"
                " VALUES ('win', ?, 21000, 100, 'sntp:time.apple.com')",
                (t0,),
            )
            con.execute(
                "INSERT INTO ingest_batches VALUES ('bat_cal', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready',"
                " '{}', 'cf:cal', NULL)",
                (t0, t0, t0 + 60_000),
            )
            con.execute(
                "INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms,"
                " title, device_start_ms, start_source, start_ms, start_uncertainty_ms, updated_at_ms)"
                " VALUES ('med_cal', 'bat_cal', 'iphone', 'cal.m4a', 'sha_cal', 'pcm_cal', 100, 60000,"
                " 'Calibrated Memo', ?, 'audio_match:win_mic', ?, 130, ?)",
                (t0, t0, t0),
            )
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel,"
                " start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms)"
                " VALUES ('utt_cal_1', 'cf_inbox', 'iphone', 'bat_cal', 'mic', ?, ?, 'exact',"
                " 'hello alpha', 'hello alpha', '{\"media_id\": \"med_cal\"}', ?)",
                (t0 + 1000, t0 + 5000, t0),
            )

            con.execute(
                "INSERT INTO ingest_batches VALUES ('bat_est', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready',"
                " '{}', 'cf:est', NULL)",
                (t1, t1, t1 + 60_000),
            )
            con.execute(
                "INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms,"
                " title, device_start_ms, start_source, start_ms, start_uncertainty_ms, updated_at_ms)"
                " VALUES ('med_est', 'bat_est', 'iphone', 'est.m4a', 'sha_est', 'pcm_est', 100, 60000,"
                " 'Estimated Export', NULL, 'export_time_minus_duration', ?, 86400000, ?)",
                (t1, t1),
            )
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel,"
                " start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms)"
                " VALUES ('utt_est_1', 'cf_inbox', 'iphone', 'bat_est', 'mic', ?, ?, 'exact',"
                " 'secret beta', 'secret beta', '{\"media_id\": \"med_est\"}', ?)",
                (t1 + 2000, t1 + 6000, t1),
            )
            con.execute(
                "INSERT INTO ingest_batches VALUES ('bat_up', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready',"
                " '{}', 'cf:up', NULL)",
                (t1 + 120_000, t1 + 120_000, t1 + 180_000),
            )
            con.execute(
                "INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms,"
                " title, device_start_ms, start_source, start_ms, start_uncertainty_ms, updated_at_ms)"
                " VALUES ('med_up', 'bat_up', 'iphone', 'up.m4a', 'sha_up', 'pcm_up', 100, 60000,"
                " 'Estimated Upload', NULL, 'upload_minus_duration', ?, 86400000, ?)",
                (t1 + 120_000, t1 + 120_000),
            )
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel,"
                " start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms)"
                " VALUES ('utt_up_1', 'cf_inbox', 'iphone', 'bat_up', 'mic', ?, ?, 'exact',"
                " 'gamma upload', 'gamma upload', '{\"media_id\": \"med_up\"}', ?)",
                (t1 + 122_000, t1 + 125_000, t1 + 120_000),
            )
            con.commit()
            return t0, t1
        finally:
            con.close()

    def test_unified_readonly_query_json_and_screenpipe_normalization(self) -> None:
        t0, _ = self._seed_query_db()
        # Screenpipe chunk at WIN clock 2026-12-04T23:00:00-05:00 (= 04:00:00Z on WIN clock)
        # + offset_ms 21000 (WIN fast) -> with start_time=21.5s => 04:00:00.500Z true UTC!
        # Second chunk uses 'Z' suffix and starts 10s before t0 (WIN clock) with s=35s -> 04:00:04Z true UTC.
        fake_sp_rows = [
            {
                'id': 99,
                'ts': '2026-12-04T23:00:00-05:00',
                's': 21.5,
                'e': 24.0,
                'inp': 1,
                'tx': 'win alpha line',
                'spk': None,
            },
            {
                'id': 100,
                'ts': '2026-12-05T03:59:50Z',
                's': 35.0,
                'e': 37.0,
                'inp': 0,
                'tx': 'win sys line',
                'spk': None,
            },
        ]

        con_ro = rq.open_ro(self.db_path)
        try:
            # Verify strictly read-only enforcement
            with self.assertRaises(sqlite3.OperationalError):
                con_ro.execute("INSERT INTO devices VALUES ('x', 'x', 'other', 0)")

            # Missing DB must fail rather than create a file
            with self.assertRaises(FileNotFoundError):
                rq.open_ro(os.path.join(self.tmpdir, 'does_not_exist.db'))

            use_fake(self, lambda _q: fake_sp_rows)
            days = rq.query_days(con_ro, include_live=True)
            self.assertEqual(days['count'], 1)
            self.assertEqual(days['days'][0]['date'], '2026-12-05')
            self.assertEqual(days['days'][0]['media_count'], 3)
            self.assertEqual(days['days'][0]['estimated_media_count'], 2)
            self.assertEqual(days['days'][0]['reeng_utterances'], 3)
            self.assertEqual(days['days'][0]['screenpipe_utterances'], 2)

            day = rq.query_day(
                con_ro, '2026-12-05', include_live=True, with_text=False,
            )
            self.assertEqual(day['counts']['total_utterances'], 5)
            self.assertEqual(day['items'][0]['source'], 'screenpipe')
            self.assertEqual(day['items'][0]['start_ms'], t0 + 500)
            self.assertEqual(day['items'][0]['clock_offset_ms'], 21000)
            self.assertEqual(day['items'][2]['channel'], 'sys')
            self.assertEqual(day['items'][2]['start_ms'], t0 + 4000)
            for item in day['items']:
                self.assertNotIn('text', item)
                self.assertTrue(item['redacted'])

            use_fake(self, lambda _q: fake_sp_rows[:1])
            search = rq.query_search(con_ro, 'alpha', include_live=True)
            self.assertEqual(search['count'], 2)
            self.assertEqual([i['source'] for i in search['items']], ['screenpipe', 'reeng'])

            media = rq.query_media(con_ro, exclude_estimated=True)
            self.assertEqual(media['count'], 1)
            self.assertEqual(media['media'][0]['media_id'], 'med_cal')

            media_est = rq.query_media(con_ro, only_estimated=True)
            self.assertEqual(media_est['count'], 2)
        finally:
            con_ro.close()

        # Verify CLI query subcommands work with --json and --no-text
        for args, key in (
            (['query', 'days', '--json'], 'days'),
            (['query', 'day', '2026-12-05', '--no-text', '--json'], 'items'),
            (['query', 'timeline', '2026-12-05T00:00:00Z', '2026-12-05T12:00:00Z', '--no-text', '--json'], 'items'),
            (['query', 'media', '--json'], 'media'),
            (['query', 'search', 'alpha', '--no-text', '--json'], 'items'),
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ri.main(['reeng_ingest.py', *args])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload['ok'])
            self.assertIn(key, payload)

    def _sp_fixture(self):
        """A WIN clock 21 s fast at t0, and a fake Screenpipe /raw_sql over a dict of rows."""
        t0 = int(dt.datetime(2026, 12, 5, 4, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
        con = ri.db()
        con.execute("INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method) "
                    "VALUES ('win', ?, 21000, 50, 'sntp:test')", (t0,))
        con.commit()

        def row(i, ts, s, tx, inp=1, spk=None, fp=None):
            return {'id': i, 'cid': 100 + i, 'ts': ts, 's': s, 'e': s + 2.0, 'inp': inp, 'spk': spk, 'tx': tx,
                    'fp': fp or f'D:\\screenpipe-data\\data\\mic (input)_chunk{i}.mp4'}

        sp: dict = {}
        queries: list = []

        def fake_sql(q):
            queries.append(q)
            if 'MIN(datetime(timestamp))' in q:
                ts = sorted(rq.parse_iso_ms(r['ts']) for r in sp.values())
                return [{'h': dt.datetime.fromtimestamp(ts[0] / 1000, dt.timezone.utc)
                         .strftime('%Y-%m-%d %H:%M:%S') if ts else None}]
            lo = max(int(x) for x in re.findall(r't\.id > (\d+)', q))
            hi = re.search(r't\.id <= (\d+)', q)
            cut = re.search(r"datetime\('([^']+)'\)", q)
            out = [r for r in sp.values() if r['id'] > lo and (not hi or r['id'] <= int(hi[1]))
                   and (not cut or rq.parse_iso_ms(r['ts']) >= rq.parse_iso_ms(cut[1]))]
            return sorted(out, key=lambda r: r['id'])[:int(re.search(r'LIMIT (\d+)', q)[1])]

        return t0, con, row, sp, queries, fake_sql

    def test_screenpipe_sync_incremental_reconcile_and_query_dedup(self) -> None:
        t0, con, row, sp, _queries, fake_sql = self._sp_fixture()
        # WIN clock runs 21 s fast: chunk 04:00:21Z on WIN clock + 1.5 s = 04:00:01.5Z true UTC
        sp.update({r['id']: r for r in [
            row(1, '2026-12-04T23:00:21-05:00', 1.5, ' hello one '),
            row(2, '2026-12-05T04:00:21Z', 5.0, 'two', inp=0, spk=7),
            row(3, '2026-12-05T04:01:21Z', 0.0, 'three'),
            row(4, '2026-12-05T04:02:21Z', 0.0, 'four'),
            row(5, '2026-12-05T04:03:21Z', 0.0, '   '),
            row(9, '2026-11-20T04:00:21Z', 0.0, 'old, outside the reconcile window'),
            row(10, '2026-11-19T04:00:21Z', 0.0, 'oldest line Screenpipe still has'),
        ]})
        now = t0 + 86_400_000
        try:
            with mock.patch.object(sps, '_now_ms', return_value=now):
                r1 = sps.sync(con, raw_sql_fn=fake_sql, page=2)
                self.assertEqual((r1['inserted'], r1['skipped_empty'], r1['max_id']), (6, 1, 10))
                u1 = con.execute("SELECT * FROM l0_utterances WHERE utterance_id='sp:1'").fetchone()
                self.assertEqual((u1['start_ms'], u1['end_ms'], u1['channel']), (t0 + 1500, t0 + 3500, 'mic'))
                self.assertEqual((u1['text_raw'], u1['text_clean'], u1['device_id']),
                                 (' hello one ', 'hello one', 'win'))
                ref = json.loads(u1['audio_ref_json'])
                self.assertEqual((ref['chunk_name'], ref['win_offset_ms']), ('mic (input)_chunk1.mp4', 21000))
                u2 = con.execute(
                    "SELECT channel, raw_speaker_id FROM l0_utterances WHERE utterance_id='sp:2'").fetchone()
                self.assertEqual(tuple(u2), ('sys', 'sp:7'))
                b = con.execute('SELECT * FROM ingest_batches WHERE batch_id=?', (r1['batch_id'],)).fetchone()
                self.assertEqual((b['source_adapter'], b['status']), ('screenpipe_win', 'ready'))
                self.assertEqual(len(json.loads(b['manifest_json'])['windows']), 3)   # Nov 19, Nov 20, Dec 5

                # nothing changed: no batch, everything reconciled as unchanged (rows 9, 10 outside the window)
                r2 = sps.sync(con, raw_sql_fn=fake_sql)
                self.assertIsNone(r2['batch_id'])
                self.assertEqual((r2['inserted'], r2['unchanged']), (0, 4))

                # Screenpipe re-transcribes: text change, a deletion, a chunk rename, a late new id for old audio,
                # and a deletion of old audio outside the reconcile window
                sp[2] = {**sp[2], 'tx': 'two (fixed)'}
                del sp[3]
                sp[4] = {**sp[4], 'fp': 'D:\\screenpipe-data\\data\\merged.mp4'}
                sp[12] = row(12, '2026-12-05T04:00:21Z', 9.0, 'late')
                del sp[9]
                r3 = sps.sync(con, raw_sql_fn=fake_sql)
                self.assertEqual((r3['inserted'], r3['updated'], r3['deleted'], r3['ref_updated']), (1, 1, 1, 1))
                self.assertEqual(r3['changed_windows'], 1)
                self.assertIsNotNone(con.execute("SELECT 1 FROM l0_utterances WHERE utterance_id='sp:9'").fetchone())
                # --full: Screenpipe still covers Nov 19 onwards, so the Nov 20 line it dropped is deleted
                r4 = sps.sync(con, raw_sql_fn=fake_sql, full=True)
                self.assertEqual((r4['deleted'], r4['unchanged'], r4['kept_past_horizon']), (1, 5, 0))
                # Screenpipe prunes its oldest line under its own retention: reeng.db keeps it, even with --full
                del sp[10]
                r5 = sps.sync(con, raw_sql_fn=fake_sql, full=True)
                self.assertEqual((r5['deleted'], r5['kept_past_horizon']), (0, 1))
                ids = [r[0] for r in con.execute(
                    "SELECT utterance_id FROM l0_utterances ORDER BY CAST(substr(utterance_id, 4) AS INTEGER)")]
                self.assertEqual(ids, ['sp:1', 'sp:2', 'sp:4', 'sp:10', 'sp:12'])

            # the query layer shows synced rows as Screenpipe and drops the live copies of them
            live = [{'id': i, 'ts': sp[i]['ts'], 's': sp[i]['s'], 'e': sp[i]['e'], 'inp': sp[i]['inp'],
                     'tx': sp[i]['tx'], 'spk': None} for i in (1, 2)]
            live.append({'id': 13, 'ts': '2026-12-05T04:04:21Z', 's': 0.0, 'e': 1.0, 'inp': 1, 'tx': 'unsynced',
                         'spk': None})
            con_ro = rq.open_ro(self.db_path)
            try:
                live_q = []
                use_fake(self, lambda q: live_q.append(q) or live)
                tl = rq.query_timeline(con_ro, t0 - 60_000, t0 + 3_600_000, include_live=True)
                self.assertIn('t.id > 12', live_q[0])          # live fetch starts above the sync watermark
                self.assertEqual([i['utterance_id'] for i in tl['items']], ['sp:1', 'sp:2', 'sp:12', 'sp:4', 'sp:13'])
                self.assertEqual(tl['counts']['screenpipe_utterances'], 5)
                self.assertEqual(tl['counts']['reeng_utterances'], 0)
                use_fake(self, lambda _q: live)
                days = rq.query_days(con_ro, include_live=True)
                self.assertEqual(sum(d['screenpipe_utterances'] for d in days['days']), 6)
            finally:
                con_ro.close()
        finally:
            con.close()

    def test_screenpipe_sync_clock_jitter_is_not_a_change(self) -> None:
        t0, con, row, sp, _queries, fake_sql = self._sp_fixture()
        sp.update({r['id']: r for r in [row(1, '2026-12-05T04:10:21Z', 0.0, 'a'),
                                        row(2, '2026-12-05T04:20:21Z', 0.0, 'b')]})
        try:
            with mock.patch.object(sps, '_now_ms', return_value=t0 + 86_400_000):
                sps.sync(con, raw_sql_fn=fake_sql)
                # a new SNTP measurement 10 ms off the last one: rows move by 10 ms, nothing for L1 to redo
                con.execute("INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method) "
                            "VALUES ('win', ?, 21010, 50, 'sntp:test')", (t0 + 15 * 60_000,))
                con.commit()
                r = sps.sync(con, raw_sql_fn=fake_sql)
                self.assertEqual((r['retimed_minor'], r['retimed'], r['updated'], r['changed_windows']), (2, 0, 0, 0))
                self.assertIsNone(r['batch_id'])
                self.assertEqual(con.execute("SELECT start_ms FROM l0_utterances WHERE utterance_id='sp:2'")
                                 .fetchone()[0], t0 + 20 * 60_000)        # jitter is not written
                # ...but a chunk merge during jitter is: the ref follows Screenpipe, the stored offset does not
                sp[2] = {**sp[2], 'cid': 777, 'fp': 'D:\\screenpipe-data\\data\\merged.mp4'}
                r = sps.sync(con, raw_sql_fn=fake_sql)
                self.assertEqual((r['retimed_minor'], r['ref_updated'], r['changed_windows']), (2, 1, 0))
                ref = json.loads(con.execute("SELECT audio_ref_json FROM l0_utterances WHERE utterance_id='sp:2'")
                                 .fetchone()[0])
                self.assertEqual((ref['chunk_id'], ref['chunk_name'], ref['win_offset_ms']), (777, 'merged.mp4', 21000))
                r = sps.sync(con, raw_sql_fn=fake_sql)
                self.assertEqual((r['retimed_minor'], r['ref_updated']), (2, 0))   # settles: nothing to write
                # small corrections that add up past 1 s are caught: the stored time did not follow them
                for off, minor, retimed in ((21400, 2, 0), (21800, 2, 0), (22100, 0, 2)):
                    con.execute("UPDATE clock_observations SET offset_ms=? WHERE at_utc_ms=?", (off, t0 + 15 * 60_000))
                    con.commit()
                    r = sps.sync(con, raw_sql_fn=fake_sql)
                    self.assertEqual((r['retimed_minor'], r['retimed']), (minor, retimed))
                self.assertEqual(con.execute("SELECT start_ms FROM l0_utterances WHERE utterance_id='sp:2'")
                                 .fetchone()[0], t0 + 20 * 60_000 + 21_000 - 22_100)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM l0_utterances WHERE ingest_batch_id=?",
                                             (r['batch_id'],)).fetchone()[0], 2)   # retimed rows carry the batch
                # a real correction (the 21 s step when Windows Time synced) is a change
                con.execute("INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method) "
                            "VALUES ('win', ?, 0, 150, 'clock_step:test')", (t0 + 18 * 60_000,))
                con.commit()
                r = sps.sync(con, raw_sql_fn=fake_sql)
                self.assertEqual((r['retimed'], r['updated'], r['changed_windows']), (1, 0, 1))
        finally:
            con.close()

    def test_screenpipe_sync_holds_no_lock_while_fetching_and_yields_to_a_concurrent_round(self) -> None:
        t0, con, row, sp, _queries, fake_sql = self._sp_fixture()
        sp.update({r['id']: r for r in [row(1, '2026-12-05T04:10:21Z', 0.0, 'a'),
                                        row(2, '2026-12-05T04:20:21Z', 0.0, 'b')]})
        writes = []

        def sql_while_others_write(q):
            other = sqlite3.connect(self.db_path, timeout=0)   # fails at once if the sync held a write lock
            try:
                other.execute("INSERT INTO settings (key, value) VALUES (?, 'x')", (f'probe{len(writes)}',))
                other.commit()
                writes.append(q)
            finally:
                other.close()
            return fake_sql(q)

        try:
            with mock.patch.object(sps, '_now_ms', return_value=t0 + 86_400_000):
                r = sps.sync(con, raw_sql_fn=sql_while_others_write)
                self.assertEqual(r['inserted'], 2)
                self.assertGreaterEqual(len(writes), 1)

                sp[3] = row(3, '2026-12-05T04:30:21Z', 0.0, 'c')

                def sql_with_concurrent_round(q):
                    if 'MIN(datetime(timestamp))' in q:          # another round commits a newer watermark
                        other = sqlite3.connect(self.db_path)
                        other.execute("UPDATE settings SET value='99' WHERE key='sp_sync_max_id'")
                        other.commit()
                        other.close()
                    return fake_sql(q)

                r = sps.sync(con, raw_sql_fn=sql_with_concurrent_round)
                self.assertIn('skipped', r)
                self.assertIsNone(r['batch_id'])                  # same shape as a normal round
                self.assertEqual(con.execute("SELECT value FROM settings WHERE key='sp_sync_max_id'").fetchone()[0],
                                 '99')
                self.assertIsNone(con.execute("SELECT 1 FROM l0_utterances WHERE utterance_id='sp:3'").fetchone())

                # a concurrent round that found no new ids but changed older rows: same watermark, still yield
                con.execute("UPDATE settings SET value='2' WHERE key='sp_sync_max_id'")
                con.commit()

                def sql_with_quiet_concurrent_round(q):
                    if 'MIN(datetime(timestamp))' in q:
                        other = sqlite3.connect(self.db_path)
                        other.execute("UPDATE settings SET value='{\"at_ms\": 1}' WHERE key='sp_sync_last_json'")
                        other.commit()
                        other.close()
                    return fake_sql(q)

                r = sps.sync(con, raw_sql_fn=sql_with_quiet_concurrent_round)
                self.assertIn('skipped', r)
                self.assertIsNone(con.execute("SELECT 1 FROM l0_utterances WHERE utterance_id='sp:3'").fetchone())
        finally:
            con.close()

    def test_config_naming_only_the_source_gets_screenpipe_defaults(self) -> None:
        # A config.json that only says "screen_source": "screenpipe" gets the adapter's sp_exe / sp_url / sp_data_dir
        prev = ssrc.use(None)
        self.addCleanup(ssrc.use, prev)
        with open(self.cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        with open(self.cfg_path, 'w', encoding='utf-8') as f:
            json.dump({**cfg, 'screen_source': 'screenpipe'}, f)
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        ri.ensure_schema(con)
        seen: list[dict] = []

        def fake_raw_sql(query: str, cfg: dict, **_kw) -> list[dict]:
            seen.append(cfg)
            self.assertIn('FROM audio_transcriptions', query)
            return [{'id': 5, 'ts': '2026-12-05T04:00:00Z', 's': 1.0, 'e': 2.0, 'inp': 1, 'tx': 'hello', 'spk': None}]

        try:
            src = ri.screen_source()
            self.assertIsInstance(src, sp_source.ScreenpipeSource)
            with mock.patch.object(spc, 'raw_sql', fake_raw_sql):
                t0 = rq.parse_iso_ms('2026-12-05T04:00:00Z')
                lines = src.live_utterances(con, t0 - 60_000, t0 + 60_000)
        finally:
            con.close()
        self.assertEqual([(it['start_ms'], it['channel'], it['text']) for it in lines], [(t0 + 1000, 'mic', 'hello')])
        self.assertEqual(
            {k: seen[0][k] for k in ('sp_exe', 'sp_url', 'sp_data_dir')},
            {k: spc.DEFAULT_CONFIG[k] for k in ('sp_exe', 'sp_url', 'sp_data_dir')},
        )
        self.assertEqual(src.audio_dir, os.path.join(spc.DEFAULT_CONFIG['sp_data_dir'], 'data'))


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        prev = ssrc.use(sp_source.ScreenpipeSource(SP_CFG))
        self.addCleanup(ssrc.use, prev)
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_p1b_ocr_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.con = ri.sqlite3.connect(self.db_path)
        self.con.row_factory = ri.sqlite3.Row
        self.con.executescript(ri.SCHEMA)
        rfts.ensure_fts_schema(self.con)
        self.con.commit()

    def tearDown(self) -> None:
        self.con.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _indexed_spans(self) -> set[str]:
        return {r[0] for r in self.con.execute(
            'SELECT s.span_id FROM l0_screen_fts f JOIN l0_screen_spans s ON s.rowid = f.rowid'
        )}

    def test_snapshot_path_sync_and_redaction_strip(self) -> None:
        frames = [
            {
                'id': 10,
                'timestamp': '2026-12-08T02:00:00Z',
                'app_name': 'Alma.exe',
                'window_name': 'Alma',
                'browser_url': None,
                'focused': 1,
                'capture_trigger': 'interval',
                'text_source': 'hybrid',
                'device_name': 'DP-1',
                'payload_full_text_length': 5,
                'payload_accessibility_length': 0,
                'snapshot_path': r'C:\snap\alma_10.jpg',
            },
            {
                'id': 11,
                'timestamp': '2026-12-08T02:01:00Z',
                'app_name': '1Password.exe',
                'window_name': '1Password Vault',
                'browser_url': None,
                'focused': 1,
                'capture_trigger': 'interval',
                'text_source': 'ocr',
                'device_name': 'DP-1',
                'payload_full_text_length': 10,
                'payload_accessibility_length': 0,
                'snapshot_path': r'C:\snap\secret_11.jpg',
            },
        ]

        def raw_sql_fn(q: str):
            if 'MIN(datetime' in q or 'FROM _bulk_logical_ui_events' in q or 'SELECT id FROM frames' in q:
                return []
            if 'WHERE id > 0' in q:
                return frames
            return []

        def http_get_fn(_q: str):
            return {
                'data': [
                    {'content': {'frame_id': 10, 'text': '短', 'app_name': 'Alma.exe', 'window_name': 'Alma'}},
                    {
                        'content': {
                            'frame_id': 11, 'text': 'my secret vault password', 'app_name': '1Password.exe',
                            'window_name': '1Password Vault',
                        }
                    },
                ]
            }

        res = scs.sync_frames(self.con, raw_sql_fn=raw_sql_fn, http_get_fn=http_get_fn, settle_sec=0)
        self.assertTrue(res['ok'])
        r10 = self.con.execute("SELECT meta_json, redacted FROM l0_screen_spans WHERE span_id='sp_frame:10'").fetchone()
        r11 = self.con.execute("SELECT meta_json, redacted FROM l0_screen_spans WHERE span_id='sp_frame:11'").fetchone()
        self.assertEqual(r10['redacted'], 0)
        self.assertEqual(json.loads(r10['meta_json'])['snapshot_path'], r'C:\snap\alma_10.jpg')
        self.assertEqual(r11['redacted'], 1)
        self.assertNotIn('snapshot_path', json.loads(r11['meta_json']))

    def test_backfill_snapshot_paths_and_error_starvation_guard(self) -> None:
        now = 1765162000000
        # Two spans without snapshot_path: one normal, one redacted
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:300', 'screenpipe_frames', 'win', None, 'frame', now, now + 2000,
             'Weixin.exe', '微信', None, 'im_chat', 'ocr', '旧', '旧', 0,
             json.dumps({'first_id': 300, 'last_id': 302}), now),
        )
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:305', 'screenpipe_frames', 'win', None, 'frame', now + 3000, now + 4000,
             'Weixin.exe', '[redacted]', None, 'auth', 'ocr', '', '', 1,
             json.dumps({'first_id': 305, 'last_id': 305}), now),
        )

        img_old = os.path.join(self.tmpdir, 'old_ok.jpg')
        img_bad = os.path.join(self.tmpdir, 'corrupt.jpg')
        for p in (img_old, img_bad):
            with open(p, 'wb') as f:
                f.write(b'jpg')

        # Newer corrupt span + older valid span
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:401', 'screenpipe_frames', 'win', None, 'frame', now + 20000, now + 21000,
             'Weixin.exe', '坏图', None, 'im_chat', 'ocr', '坏', '坏', 0,
             json.dumps({'first_id': 401, 'last_id': 401, 'snapshot_path': img_bad}), now),
        )
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:400', 'screenpipe_frames', 'win', None, 'frame', now + 10000, now + 11000,
             'Weixin.exe', '好图', None, 'im_chat', 'ocr', '好', '好', 0,
             json.dumps({'first_id': 400, 'last_id': 400, 'snapshot_path': img_old}), now),
        )
        self.con.commit()

        bf = snapshots.backfill_snapshot_paths(
            self.con,
            apps=['Weixin.exe'],
            raw_sql_fn=lambda _q: [
                {'id': 301, 'snapshot_path': r'C:\snap\301.jpg'}, {'id': 305, 'snapshot_path': r'C:\snap\305.jpg'},
            ],
        )
        self.assertTrue(bf['ok'])
        self.assertEqual(bf['updated'], 1)
        m300 = json.loads(
            self.con.execute("SELECT meta_json FROM l0_screen_spans WHERE span_id='sp_frame:300'").fetchone()[0]
        )
        m305 = json.loads(
            self.con.execute("SELECT meta_json FROM l0_screen_spans WHERE span_id='sp_frame:305'").fetchone()[0]
        )
        self.assertEqual(m300.get('snapshot_path'), r'C:\snap\301.jpg')
        self.assertEqual(m300.get('snapshot_frame_id'), 301)
        self.assertNotIn('snapshot_path', m305)

        # Corrupt span fails 3 times with limit=1 -> 4th run skips it and reaches older sp_frame:400
        def flaky_ocr(path: str):
            if path == img_bad:
                raise RuntimeError('corrupt image header')
            return ['老图识别成功文本'], {'engine': 'test', 'elapsed_ms': 12}

        for _ in range(3):
            r_err = rocr.enrich_screen_spans(self.con, ocr_fn=flaky_ocr, limit=1)
            self.assertEqual(r_err['errors'], 1)
            self.assertEqual(r_err['enriched'], 0)

        r_ok = rocr.enrich_screen_spans(self.con, ocr_fn=flaky_ocr, limit=1)
        self.assertEqual(r_ok['errors'], 0)
        self.assertEqual(r_ok['enriched'], 1)
        s400 = self.con.execute("SELECT text_clean FROM l0_screen_spans WHERE span_id='sp_frame:400'").fetchone()
        self.assertIn('老图识别成功文本', s400['text_clean'])


class DiarizeTests(unittest.TestCase):
    def setUp(self) -> None:
        prev = ssrc.use(sp_source.ScreenpipeSource(SP_CFG))
        self.addCleanup(ssrc.use, prev)
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_p1b_spk_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.con = ri.sqlite3.connect(self.db_path)
        self.con.row_factory = ri.sqlite3.Row
        ri.ensure_schema(self.con)
        self.con.commit()

    def tearDown(self) -> None:
        self.con.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_win_screenpipe_diarization_multiprototype_margin_watermark_and_sp_sync(self) -> None:
        from semantic import l1_engine as l1
        from semantic import schema as sem_schema

        sem_schema.ensure_semantic_schema(self.con)
        now = 1796800000_000
        # Confirmed: spk:self (机主: win, iphone:17) and spk:mobile:iphone:33 (杨过: iphone:33, vp:spk:win:300)
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:self', '机主', 'claimed', 1, 'confirmed', ?)",
            (now,),
        )
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:mobile:iphone:33', '杨过', 'claimed', 0, "
            "'confirmed', ?)",
            (now,),
        )
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:mobile:iphone:99', '手机说话人 99', "
            "'diarization_label', 0, 'uncalibrated', ?)",
            (now,),
        )
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_aliases VALUES ('mobile:iphone:17', 'spk:self', ?, 'user')",
            (now,),
        )
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_aliases VALUES ('vp:spk:win:300', 'spk:mobile:iphone:33', ?, 'user')",
            (now,),
        )

        v_self_win = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        v_self_ip = rdi._l2_norm(np.array([0.85, 0.52, 0.0, 0.0], dtype=np.float32))
        v_peer_ip = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
        v_peer_win = rdi._l2_norm(np.array([0.0, 0.0, 0.85, 0.52], dtype=np.float32))
        v_unnamed = rdi._l2_norm(np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32))
        v_ambig = rdi._l2_norm(v_self_win + v_peer_ip)  # ~0.707 to both -> margin 0.0 < 0.10
        v_stranger = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)  # orthogonal to both known speakers

        def _put_vp(ref: str, dev: str, lid: int, cnt: int, vec: np.ndarray) -> None:
            self.con.execute(
                'INSERT OR REPLACE INTO speaker_voiceprints '
                '(speaker_ref, device_id, local_id, dim, sample_count, embedding_blob, model_id, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?)',
                (ref, dev, lid, int(vec.size), cnt, ri.sqlite3.Binary(vec.tobytes()), rdi.MODEL_ID, now),
            )

        _put_vp('spk:self', 'win', 0, 20, v_self_win)
        _put_vp('spk:mobile:iphone:17', 'iphone', 17, 240, v_self_ip)
        _put_vp('spk:mobile:iphone:33', 'iphone', 33, 17, v_peer_ip)
        _put_vp('spk:win:300', 'win', 300, 68, v_peer_win)
        _put_vp('spk:mobile:iphone:99', 'iphone', 99, 50, v_unnamed)

        sp_dir = os.path.join(self.tmpdir, 'sp_data')
        os.makedirs(sp_dir, exist_ok=True)
        chunk_a = 'mic_a.mp4'
        chunk_b = 'mic_b.mp4'
        for cn in (chunk_a, chunk_b):
            with open(os.path.join(sp_dir, cn), 'wb') as f:
                f.write(b'stub')

        # Build 20s synthetic PCM buffers where amplitude selects the embedding
        pcm_a = np.zeros(20 * rdi.SR, dtype=np.float32)
        pcm_a[0: 3 * rdi.SR] = 0.15            # sp:10 -> v_self_ip (3.0s)
        pcm_a[4 * rdi.SR: int(5.5 * rdi.SR)] = 0.35  # sp:11 -> v_peer_win (1.5s, provisional=1)
        pcm_a[6 * rdi.SR: int(6.6 * rdi.SR)] = 0.15  # sp:12 -> 0.6s, skipped short
        pcm_b = np.zeros(20 * rdi.SR, dtype=np.float32)
        pcm_b[0: 3 * rdi.SR] = 0.55            # sp:13 -> v_ambig (rejected low margin)
        pcm_b[4 * rdi.SR: 7 * rdi.SR] = 0.80   # sp:14 -> v_stranger (unmatched, unnamed ignored in known_only)

        utts = [
            ('sp:10', 'mic', now, now + 3000, 'sp:240', chunk_a, 0, 3000, '我来负责这个模块'),
            ('sp:11', 'mic', now + 4000, now + 5500, 'sp:2', chunk_a, 4000, 1500, '行没问题'),
            ('sp:12', 'mic', now + 6000, now + 6600, 'sp:2', chunk_a, 6000, 600, '嗯'),
            ('sp:13', 'mic', now + 10000, now + 13000, 'sp:240', chunk_b, 0, 3000, '重叠说话'),
            ('sp:14', 'sys', now + 14000, now + 17000, 'sp:300', chunk_b, 4000, 3000, '陌生人声音'),
        ]
        for uid, ch, s_ms, e_ms, raw_spk, cn, off_ms, dur_ms, txt in utts:
            ref_json = json.dumps({
                'kind': 'screenpipe_chunk', 'chunk_id': 1, 'chunk_name': cn,
                'offset_ms': off_ms, 'dur_ms': dur_ms, 'win_chunk_ts': '2026-12-09T09:00:00Z',
            })
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
                'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, audio_ref_json, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (uid, 'screenpipe_win', 'win', ch, s_ms, e_ms, 'exact', txt, txt, raw_spk, ref_json, now),
            )
        self.con.commit()

        def fake_decode(path: str) -> np.ndarray:
            return pcm_a if path.endswith(chunk_a) else pcm_b

        def fake_embed(seg: np.ndarray) -> np.ndarray:
            amp = float(np.mean(np.abs(seg)))
            if amp < 0.25:
                return v_self_ip
            if amp < 0.45:
                return v_peer_win
            if amp < 0.65:
                return v_ambig
            return v_stranger

        vp_before = self.con.execute(
            'SELECT speaker_ref, sample_count, embedding_blob FROM speaker_voiceprints ORDER BY speaker_ref'
        ).fetchall()

        res = rdi.diarize_source_utterances(
            self.con, audio_dir=sp_dir, decode_fn=fake_decode, embed_fn=fake_embed,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['gallery_speakers'], 2)  # unnamed iphone:99 excluded under known_only=True
        self.assertEqual(res['chunks_processed'], 2)
        self.assertEqual(res['assigned'], 2)
        self.assertEqual(res['skipped_short'], 1)
        self.assertEqual(res['rejected_low_margin'], 1)
        self.assertEqual(res['unmatched'], 1)
        self.assertEqual(res['max_id'], 14)

        rows = {
            r['utterance_id']: dict(r)
            for r in self.con.execute(
                'SELECT utterance_id, raw_speaker_id, speaker_ref, speaker_provisional FROM l0_utterances'
            )
        }
        self.assertEqual(rows['sp:10']['speaker_ref'], 'spk:self')
        self.assertEqual(rows['sp:10']['speaker_provisional'], 0)
        self.assertEqual(rows['sp:10']['raw_speaker_id'], 'sp:240')  # untouched!
        self.assertEqual(rows['sp:11']['speaker_ref'], 'spk:mobile:iphone:33')
        self.assertEqual(rows['sp:11']['speaker_provisional'], 1)
        self.assertEqual(rows['sp:12']['speaker_ref'], 'spk:unknown')
        self.assertEqual(rows['sp:13']['speaker_ref'], 'spk:unknown')
        self.assertEqual(rows['sp:14']['speaker_ref'], 'spk:unknown')

        # Confirmed voiceprints must never drift during WIN diarization
        vp_after = self.con.execute(
            'SELECT speaker_ref, sample_count, embedding_blob FROM speaker_voiceprints ORDER BY speaker_ref'
        ).fetchall()
        self.assertEqual([tuple(r) for r in vp_before], [tuple(r) for r in vp_after])

        # Second incremental tick scans 0 utterances / 0 chunks via watermark
        res2 = rdi.diarize_source_utterances(
            self.con, audio_dir=sp_dir, decode_fn=fake_decode, embed_fn=fake_embed,
        )
        self.assertEqual(res2['utterances_scanned'], 0)
        self.assertEqual(res2['chunks_processed'], 0)

        # In L1, CAM++'s speaker_ref wins over the raw speaker id, and a vp: alias never takes over raw sp:300
        reg = {
            'aliases': dict(self.con.execute('SELECT raw_speaker_key, speaker_ref FROM speaker_aliases').fetchall()),
            'directory': {
                'spk:self': {'display_name': '机主'},
                'spk:mobile:iphone:33': {'display_name': '杨过'},
            },
        }
        s10, name10, _, _ = l1._normalize_speaker_ref(rows['sp:10'], reg)
        self.assertEqual((s10, name10), ('spk:self', '机主'))
        s14, _, _, _ = l1._normalize_speaker_ref(rows['sp:14'], reg)
        self.assertEqual(s14, 'spk:win:300')  # NOT hijacked by vp:spk:win:300!

        # transcript_sync re-updating text of sp:10 must NOT wipe CAM++ speaker_ref
        self.con.execute("INSERT OR REPLACE INTO settings VALUES ('sp_sync_max_id', '14')")
        self.con.commit()

        def fake_raw_sql(q: str) -> list[dict]:
            if 'MIN(datetime(timestamp))' in q:
                return [{'h': '2026-12-09 08:00:00'}]
            if 't.id > 14' in q:
                return []
            if 't.id <= 14' in q:
                return [{
                    'id': 10, 'cid': 1, 'ts': '2026-12-09T09:00:00Z', 's': 0.0, 'e': 3.0,
                    'inp': 1, 'spk': 240, 'tx': '我来负责这个模块（修订）', 'fp': f'D:\\sp\\{chunk_a}',
                }]
            return []

        sps.sync(self.con, raw_sql_fn=fake_raw_sql, full=True)
        r10_after = self.con.execute(
            "SELECT speaker_ref, text_clean FROM l0_utterances WHERE utterance_id='sp:10'"
        ).fetchone()
        self.assertEqual(r10_after['speaker_ref'], 'spk:self')
        self.assertEqual(r10_after['text_clean'], '我来负责这个模块（修订）')


if __name__ == '__main__':
    unittest.main()
