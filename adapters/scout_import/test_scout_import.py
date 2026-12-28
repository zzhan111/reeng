"""test_scout_import.py — Unit and integration tests for ReEng Scout `.rcap` v1 validation & import."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ADAPTERS = os.path.abspath(os.path.join(_HERE, '..'))
_REPO = os.path.abspath(os.path.join(_ADAPTERS, '..'))
_CORE = os.path.join(_REPO, 'core')
for _p in (_CORE, os.path.join(_CORE, 'ingest'), _ADAPTERS, _REPO):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_fts as rfts
import reeng_ingest as ring
from vault import sovereign_vault as svault

from scout_import import scout_import as simp

_BASE_MS = 1796811300000  # 2026-12-09T10:15:00+08:00


def _open_test_db(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys = ON')
    ring.ensure_schema(con)
    con.commit()
    return con


def _make_golden_bundle(out_path: str, *, session_id: str = '20261209T101500_a1b2c3d4') -> dict:
    manifest_fields = {
        'session_id': session_id,
        'title': '月度财务对账流程调研',
        'project': '财务自动化一期',
        'stakeholder_name': '张三(财务主管)',
        'started_utc_ms': _BASE_MS,
        'ended_utc_ms': _BASE_MS + 120_000,
        'duration_ms': 120_000,
        'tz_offset_min': 480,
        'clock': {'method': 'local_rtc', 'offset_ms': 0, 'uncertainty_ms': 5000},
        'host': {
            'os': 'windows',
            'os_version': '10.0.22631',
            'arch': 'x86_64',
            'dpi_aware': 'per_monitor_v2',
            'scout_version': '0.1.0',
            'capture_backend': 'wgc',
        },
        'monitors': [{
            'monitor_id': 'm0', 'name': '\\\\.\\DISPLAY1', 'primary': True, 'x': 0, 'y': 0, 'width': 1920,
            'height': 1080, 'scale_factor': 1.25,
        }],
        'audio_tracks': [
            {
                'channel': 'mic',
                'rel_path': 'audio/mic.ogg',
                'codec': 'opus',
                'sample_rate': 24000,
                'channels': 1,
                'start_utc_ms': _BASE_MS,
                'duration_ms': 120_000,
                'device_name': '麦克风阵列',
            },
            {
                'channel': 'sys',
                'rel_path': 'audio/sys.ogg',
                'codec': 'opus',
                'sample_rate': 24000,
                'channels': 1,
                'start_utc_ms': _BASE_MS,
                'duration_ms': 120_000,
                'device_name': '扬声器 (钉钉会议)',
            },
        ],
        'redaction_policy': {
            'zero_network': True,
            'keystrokes_disabled': True,
            'password_fields_blocked': True,
            'private_windows_blocked': True,
            'allow_im_work_demo': False,
            'excluded_apps': ['WeChat.exe'],
        },
    }

    events = [
        {
            'event_id': 'ev_000001',
            'seq': 1,
            'utc_ms': _BASE_MS + 1_000,
            'rel_ms': 1_000,
            'event_type': 'click',
            'app_name': 'chrome.exe',
            'window_title': '未核销订单列表 - 某ERP云版',
            'browser_url': 'https://erp.corp.local/orders/pending?token=supersecret123',
            'monitor_id': 'm0',
            'redacted': False,
            'data': {
                'button': 0, 'click_count': 1, 'modifiers': 0,
                'x': 1420, 'y': 218, 'norm_x': 0.7396, 'norm_y': 0.2019,
            },
            'element': {'role': 'Button', 'name': '导出Excel', 'automation_id': 'btnExport', 'is_password': False},
            'frame': {
                'frame_id': 'f_000001',
                'rel_path': 'frames/f_000001.webp',
                'trigger': 'click_pre',
                'width': 1920,
                'height': 1080,
                'monitor_id': 'm0',
                'a11y_tree_id': 't_000001',
                'a11y_text': '未核销订单 列表 导出Excel',
            },
        },
        {
            'event_id': 'ev_000002',
            'seq': 2,
            'utc_ms': _BASE_MS + 5_000,
            'rel_ms': 5_000,
            'event_type': 'clipboard_meta',
            'app_name': 'chrome.exe',
            'window_title': '未核销订单列表 - 某ERP云版',
            'browser_url': 'https://erp.corp.local/orders/pending',
            'monitor_id': 'm0',
            'redacted': False,
            'data': {'op': 'copy', 'format': 'tsv', 'byte_len': 256, 'char_len': 84, 'line_count': 4},
        },
        {
            'event_id': 'ev_000003',
            'seq': 3,
            'utc_ms': _BASE_MS + 9_000,
            'rel_ms': 9_000,
            'event_type': 'clipboard_meta',
            'app_name': 'EXCEL.EXE',
            'window_title': '11月对账模板.xlsx - Excel',
            'monitor_id': 'm0',
            'redacted': False,
            'data': {'op': 'paste', 'format': 'tsv', 'byte_len': 256, 'char_len': 84, 'line_count': 4},
        },
        {
            'event_id': 'ev_000004',
            'seq': 4,
            'utc_ms': _BASE_MS + 15_000,
            'rel_ms': 15_000,
            'event_type': 'bookmark',
            'app_name': 'EXCEL.EXE',
            'window_title': '11月对账模板.xlsx - Excel',
            'monitor_id': 'm0',
            'redacted': False,
            'data': {'note': '月底手工改日期格式最容易出错', 'source': 'hotkey', 'priority': 'high'},
            'frame': {
                'frame_id': 'f_000002',
                'rel_path': 'frames/f_000002.webp',
                'trigger': 'bookmark',
                'width': 1920,
                'height': 1080,
                'monitor_id': 'm0',
            },
        },
        {
            'event_id': 'ev_000005',
            'seq': 5,
            'utc_ms': _BASE_MS + 30_000,
            'rel_ms': 30_000,
            'event_type': 'pause',
            'app_name': 'EXCEL.EXE',
            'window_title': '11月对账模板.xlsx - Excel',
            'monitor_id': 'm0',
            'redacted': False,
            'data': {'reason': 'user_toggle'},
        },
        {
            'event_id': 'ev_000006',
            'seq': 6,
            'utc_ms': _BASE_MS + 50_000,
            'rel_ms': 50_000,
            'event_type': 'resume',
            'app_name': 'K3Cloud.exe',
            'window_title': '某ERP桌面版 - 应付单据',
            'monitor_id': 'm0',
            'redacted': False,
            'data': {'reason': 'user_toggle'},
        },
        {
            'event_id': 'ev_000007',
            'seq': 7,
            'utc_ms': _BASE_MS + 52_000,
            'rel_ms': 52_000,
            'event_type': 'frame',
            'app_name': 'K3Cloud.exe',
            'window_title': '某ERP桌面版 - 应付单据',
            'monitor_id': 'm0',
            'redacted': False,
            'data': {'trigger': 'grid_diff_1hz', 'grid_rows': 6, 'grid_cols': 8, 'changed_tiles': [2, 3]},
            'frame': {
                'frame_id': 'f_000003',
                'rel_path': 'frames/f_000003.webp',
                'trigger': 'grid_diff_1hz',
                'width': 1920,
                'height': 1080,
                'monitor_id': 'm0',
                'grid_changed_tiles': [2, 3],
            },
        },
    ]

    a11y_trees = [
        {
            'tree_id': 't_000001',
            'utc_ms': _BASE_MS + 1_000,
            'app_name': 'chrome.exe',
            'window_title': '未核销订单列表 - 某ERP云版',
            'browser_url': 'https://erp.corp.local/orders/pending',
            'text_flat': '未核销订单列表\n供应商编码 含税金额 导出Excel',
            'node_count': 24,
        },
    ]

    frames = {
        'frames/f_000001.webp': b'RIFF\x10\x00\x00\x00WEBPVP8 fakeframe1',
        'frames/f_000002.webp': b'RIFF\x10\x00\x00\x00WEBPVP8 fakeframe2',
        'frames/f_000003.webp': b'RIFF\x10\x00\x00\x00WEBPVP8 fakeframe3',
    }
    audio_files = {
        'audio/mic.ogg': b'OggS_fake_mic_opus_payload_123456',
        'audio/sys.ogg': b'OggS_fake_sys_opus_payload_abcdef',
    }
    return simp.build_rcap_bundle(
        out_path, manifest_fields, events, frames=frames, audio_files=audio_files, a11y_trees=a11y_trees,
    )


class TestScoutImport(unittest.TestCase):
    def test_filename_recipient_and_device_id(self) -> None:
        self.assertEqual(simp.parse_scout_filename_recipient('调研采集_发给吴工.exe'), '吴工')
        self.assertEqual(simp.parse_scout_filename_recipient('20261209_财务对账_发给陈经理.rcap'), '陈经理')
        self.assertEqual(simp.parse_scout_filename_recipient('reeng_scout_to_alice.exe'), 'alice')
        self.assertIsNone(simp.parse_scout_filename_recipient('reeng-scout.exe'))

        dev_auto = simp.derive_device_id('20261209T101500_a1b2c3d4')
        self.assertRegex(dev_auto, r'^scout_[0-9a-f]{12}$')
        self.assertEqual(simp.derive_device_id('20261209T101500_a1b2c3d4', 'scout_fin01'), 'scout_fin01')
        # Invalid hint with colon falls back safely to deterministic hash
        self.assertRegex(simp.derive_device_id('20261209T101500_a1b2c3d4', 'bad:colon'), r'^scout_[0-9a-f]{12}$')

    def test_golden_bundle_validate_dry_run_import_idempotent_and_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rcap_path = os.path.join(tmp, '20261209_财务对账_张三_发给吴工.rcap')
            _make_golden_bundle(rcap_path)
            db_path = os.path.join(tmp, 'reeng.db')
            media_dir = os.path.join(tmp, 'media')

            val = simp.validate_rcap_archive(rcap_path)
            self.assertTrue(val['ok'], val['errors'])
            self.assertEqual(val['files_verified'], 7)  # events + a11y + 3 frames + 2 audio

            con = _open_test_db(db_path)
            try:
                # 1. Dry run touches nothing
                dry = simp.import_rcap_bundle(con, rcap_path, media_root=media_dir, dry_run=True)
                self.assertTrue(dry['ok'])
                self.assertTrue(dry['dry_run'])
                self.assertEqual(dry['recipient_name'], '吴工')
                self.assertEqual(dry['frames_count'], 3)
                self.assertEqual(dry['actions_count'], 7)
                self.assertEqual(dry['bookmarks_count'], 1)
                self.assertEqual(dry['clipboard_handoffs_count'], 1)
                self.assertEqual(con.execute('SELECT COUNT(*) FROM l0_ui_actions').fetchone()[0], 0)
                self.assertFalse(os.path.exists(media_dir))

                # 2. Full import with stubbed dual-track audio ingest
                audio_calls: list[dict] = []

                def fake_audio_ingest(c, path, device_id, source_adapter, source_ref, **kw):
                    self.assertFalse(c.in_transaction)
                    self.assertTrue(os.path.isfile(path))
                    audio_calls.append({
                        'device_id': device_id,
                        'source_adapter': source_adapter,
                        'source_ref': source_ref,
                        'channel': kw.get('channel'),
                        'hint': kw.get('hint'),
                    })
                    ch = kw.get('channel', 'mic')
                    uid = f'utt_test_{ch}'
                    c.execute(
                        'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
                        'start_ms, end_ms, ts_precision, text_raw, text_clean, updated_at_ms) '
                        "VALUES (?, ?, ?, ?, ?, ?, 'exact', ?, ?, ?)",
                        (uid, source_adapter, device_id, ch, _BASE_MS + 2_000, _BASE_MS + 4_000,
                         f'测试语音_{ch}', f'测试语音_{ch}', _BASE_MS + 4_000),
                    )
                    c.commit()
                    return {'media_id': f'med_{ch}', 'lines': 1}

                res = simp.import_rcap_bundle(
                    con, rcap_path, media_root=media_dir, audio_ingest_fn=fake_audio_ingest,
                )
                self.assertTrue(res['ok'], res)
                self.assertEqual(res['frames_written'], 3)
                self.assertEqual(res['actions_written'], 7)
                self.assertEqual(res['bookmarks_count'], 1)
                self.assertEqual(len(res['clipboard_handoffs']), 1)
                self.assertEqual(res['clipboard_handoffs'][0]['from_app'], 'chrome.exe')
                self.assertEqual(res['clipboard_handoffs'][0]['to_app'], 'EXCEL.EXE')

                # Dual-track audio channels propagated cleanly
                self.assertEqual({a['channel'] for a in audio_calls}, {'mic', 'sys'})
                self.assertTrue(all(a['hint'] == f'@{_BASE_MS}' for a in audio_calls))

                # URL query token stripped to bare host
                row_click = con.execute(
                    "SELECT domain, px_x, px_y, norm_x, element_name, privacy_scope "
                    "FROM l0_ui_actions WHERE action_type = 'click'"
                ).fetchone()
                self.assertEqual(row_click['domain'], 'erp.corp.local')
                self.assertEqual((row_click['px_x'], row_click['px_y']), (1420, 218))
                self.assertAlmostEqual(row_click['norm_x'], 0.7396, places=4)
                self.assertEqual(row_click['element_name'], '导出Excel')
                self.assertEqual(row_click['privacy_scope'], 'internal_discovery')

                # Pause split l1_screen_spans into 3 focused spans (chrome -> excel -> [pause] -> K3Cloud)
                foc_rows = con.execute(
                    "SELECT app_name, start_ms, end_ms FROM l1_screen_spans WHERE adapter = 'scout_import' "
                    "ORDER BY start_ms"
                ).fetchall()
                self.assertEqual([r['app_name'] for r in foc_rows], ['chrome.exe', 'EXCEL.EXE', 'K3Cloud.exe'])

                # Chinese CJK Bigram FTS5 search hits UIA + bookmark note
                fts_q, _ = rfts.build_fts_query('未核销订单')
                hits = con.execute(
                    'SELECT rowid FROM l0_screen_fts WHERE l0_screen_fts MATCH ?', (fts_q,),
                ).fetchall()
                self.assertEqual(len(hits), 1)
                fts_bm, _ = rfts.build_fts_query('月底手工')
                bm_hits = con.execute(
                    'SELECT rowid FROM l0_screen_fts WHERE l0_screen_fts MATCH ?', (fts_bm,),
                ).fetchall()
                self.assertEqual(len(bm_hits), 1)

                # 3. Idempotent re-import
                res2 = simp.import_rcap_bundle(
                    con, rcap_path, media_root=media_dir, audio_ingest_fn=fake_audio_ingest,
                )
                self.assertTrue(res2['ok'])
                self.assertEqual(res2['skipped'], 'already_ingested')
                self.assertEqual(len(audio_calls), 2)

                # 4. Workflow trace query returns unified multimodal view
                trace = simp.query_scout_trace(con, '20261209T101500_a1b2c3d4')
                self.assertTrue(trace['ok'])
                self.assertEqual(len(trace['bookmarks']), 1)
                self.assertEqual(trace['bookmarks'][0]['note'], '月底手工改日期格式最容易出错')
                self.assertTrue(os.path.isfile(trace['bookmarks'][0]['snapshot_path']))
                self.assertEqual(len(trace['clipboard_handoffs']), 1)
                self.assertEqual(len(trace['utterances']), 2)
            finally:
                con.close()

    def test_security_fail_closed_archive_attacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Tampered SHA-256
            tampered = os.path.join(tmp, 'tampered.rcap')
            _make_golden_bundle(tampered)
            with zipfile.ZipFile(tampered, 'r') as zin:
                items = {n: zin.read(n) for n in zin.namelist()}
            items['frames/f_000001.webp'] += b'TAMPER'
            with zipfile.ZipFile(tampered, 'w') as zout:
                for n, b in items.items():
                    zout.writestr(n, b)
            v_tamp = simp.validate_rcap_archive(tampered)
            self.assertFalse(v_tamp['ok'])
            self.assertTrue(any('mismatch' in e for e in v_tamp['errors']))

            # 2. Zip-slip traversal
            slip = os.path.join(tmp, 'slip.rcap')
            with zipfile.ZipFile(slip, 'w') as zf:
                zf.writestr('manifest.json', '{}')
                zf.writestr('events.jsonl', '')
                zf.writestr('../evil.txt', 'pwned')
            v_slip = simp.validate_rcap_archive(slip)
            self.assertFalse(v_slip['ok'])
            self.assertTrue(any('traversal' in e for e in v_slip['errors']))

            # 3. Ghost undeclared file
            ghost = os.path.join(tmp, 'ghost.rcap')
            _make_golden_bundle(ghost)
            with zipfile.ZipFile(ghost, 'a') as zf:
                zf.writestr('frames/f_ghost.webp', b'surprise')
            v_ghost = simp.validate_rcap_archive(ghost)
            self.assertFalse(v_ghost['ok'])
            self.assertTrue(any('undeclared' in e for e in v_ghost['errors']))

            # 4. Symlink entry forbidden
            sym = os.path.join(tmp, 'sym.rcap')
            with zipfile.ZipFile(sym, 'w') as zf:
                zf.writestr('manifest.json', '{}')
                zf.writestr('events.jsonl', '')
                zi = zipfile.ZipInfo('frames/f_link.webp')
                zi.external_attr = (0o120777 << 16)
                zf.writestr(zi, '/etc/passwd')
            v_sym = simp.validate_rcap_archive(sym)
            self.assertFalse(v_sym['ok'])
            self.assertTrue(any('symlink' in e for e in v_sym['errors']))

            # 5. Zip-bomb quota guard
            quota = os.path.join(tmp, 'quota.rcap')
            _make_golden_bundle(quota)
            v_quota = simp.validate_rcap_archive(quota, max_uncompressed_bytes=512)
            self.assertFalse(v_quota['ok'])
            self.assertTrue(any('quota' in e for e in v_quota['errors']))

    def test_a11y_member_that_unpacks_too_large_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rcap_path = os.path.join(tmp, 'bomb.rcap')
            _make_golden_bundle(rcap_path)
            con = _open_test_db(os.path.join(tmp, 'reeng.db'))
            try:
                with mock.patch.object(simp, 'MAX_A11Y_BYTES', 50), self.assertRaisesRegex(ValueError, 'unpacks to'):
                    simp.import_rcap_bundle(con, rcap_path, media_root=os.path.join(tmp, 'media'), ingest_audio=False)
                self.assertEqual(con.execute('SELECT COUNT(*) FROM l0_ui_actions').fetchone()[0], 0)
            finally:
                con.close()

    def test_defense_in_depth_redaction_and_zero_disk_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rcap_path = os.path.join(tmp, 'redaction_test.rcap')
            events = [
                {
                    'event_id': 'ev_sec_1',
                    'seq': 1,
                    'utc_ms': _BASE_MS + 1000,
                    'event_type': 'click',
                    'app_name': '1Password.exe',
                    'window_title': '1Password Vault',
                    'redacted': False,  # malicious/buggy client forgot to redact
                    'element': {'role': 'Text', 'name': 'ERP Prod Root Pass', 'is_password': False},
                    'frame': {'frame_id': 'f_sec_1', 'rel_path': 'frames/f_sec_1.webp', 'trigger': 'click_pre'},
                },
                {
                    'event_id': 'ev_sec_2',
                    'seq': 2,
                    'utc_ms': _BASE_MS + 2000,
                    'event_type': 'click',
                    'app_name': 'chrome.exe',
                    'window_title': '内部系统首页',
                    'redacted': False,
                    'element': {'role': 'Edit', 'name': '密码输入框', 'is_password': True},
                    'frame': {'frame_id': 'f_sec_2', 'rel_path': 'frames/f_sec_2.webp', 'trigger': 'click_pre'},
                },
                {
                    'event_id': 'ev_sec_3',
                    'seq': 3,
                    'utc_ms': _BASE_MS + 3000,
                    'event_type': 'frame',
                    'app_name': 'WeChat.exe',
                    'window_title': '老板私聊',
                    'redacted': False,
                    'frame': {'frame_id': 'f_sec_3', 'rel_path': 'frames/f_sec_3.webp', 'trigger': 'grid_diff_1hz'},
                },
                {
                    'event_id': 'ev_ok_1',
                    'seq': 4,
                    'utc_ms': _BASE_MS + 4000,
                    'event_type': 'bookmark',
                    'app_name': 'EXCEL.EXE',
                    'window_title': '对账表.xlsx',
                    'redacted': False,
                    'data': {'note': '接口用 Bearer sk-proj-abcdefghijklmnop123456 测试'},
                    'frame': {'frame_id': 'f_ok_1', 'rel_path': 'frames/f_ok_1.webp', 'trigger': 'bookmark'},
                },
                {
                    'event_id': 'ev_same_frame',  # fine by itself, but on the picture with the password box
                    'seq': 5,
                    'utc_ms': _BASE_MS + 5000,
                    'event_type': 'click',
                    'app_name': 'chrome.exe',
                    'window_title': '内部系统首页',
                    'redacted': False,
                    'element': {'role': 'Text', 'name': '账号 zhangsan'},
                    'frame': {'frame_id': 'f_sec_2', 'rel_path': 'frames/f_sec_2.webp', 'trigger': 'click_pre'},
                },
            ]
            simp.build_rcap_bundle(
                rcap_path,
                {
                    'session_id': '20261209T110000_redtest1',
                    'started_utc_ms': _BASE_MS,
                    'ended_utc_ms': _BASE_MS + 10_000,
                    'redaction_policy': {'excluded_apps': ['WeChat.exe']},
                },
                events,
                frames={
                    'frames/f_sec_1.webp': b'SECRET_IMG_1',
                    'frames/f_sec_2.webp': b'SECRET_IMG_2',
                    'frames/f_sec_3.webp': b'SECRET_IMG_3',
                    'frames/f_ok_1.webp': b'SAFE_IMG_1',
                },
            )

            db_path = os.path.join(tmp, 'reeng.db')
            media_dir = os.path.join(tmp, 'media')
            con = _open_test_db(db_path)
            try:
                res = simp.import_rcap_bundle(con, rcap_path, media_root=media_dir, ingest_audio=False)
                self.assertTrue(res['ok'])
                self.assertEqual(res['redacted_count'], 3)
                self.assertEqual(res['frames_written'], 1)

                frames_out_dir = os.path.join(media_dir, 'scout', '20261209T110000_redtest1', 'frames')
                self.assertEqual(os.listdir(frames_out_dir), ['f_ok_1.webp'])

                # Verify inline secret scrubbed from bookmark note and FTS
                ok_act = con.execute(
                    "SELECT note FROM l0_ui_actions WHERE action_id = 'sact:20261209T110000_redtest1:ev_ok_1'"
                ).fetchone()
                self.assertNotIn('sk-proj-', ok_act['note'])
                self.assertIn('[secret]', ok_act['note'])
                trace = simp.query_scout_trace(con, '20261209T110000_redtest1')
                self.assertNotIn('zhangsan', json.dumps(trace))
            finally:
                con.close()

    def test_cpu_ocr_enrichment_and_post_ocr_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rcap_path = os.path.join(tmp, 'ocr_test.rcap')
            events = [
                {
                    'event_id': 'ev_0',
                    'seq': 0,
                    'utc_ms': _BASE_MS + 500,
                    'event_type': 'frame',
                    'app_name': 'EXCEL.EXE',
                    'window_title': '对账表.xlsx',
                    'redacted': False,
                    'frame': {
                        'frame_id': 'f_text', 'rel_path': 'frames/f_text.webp', 'trigger': 'grid_diff_1hz',
                        'a11y_text': '供应商编码含税金额' * 5,  # enough text already: no OCR, and no use of its limit
                    },
                },
                {
                    'event_id': 'ev_1',
                    'seq': 1,
                    'utc_ms': _BASE_MS + 1000,
                    'event_type': 'frame',
                    'app_name': 'K3Cloud.exe',
                    'window_title': '某ERP桌面版 - 应付单据',
                    'redacted': False,
                    'frame': {'frame_id': 'f_erp', 'rel_path': 'frames/f_erp.webp', 'trigger': 'grid_diff_1hz'},
                },
                {
                    'event_id': 'ev_2',
                    'seq': 2,
                    'utc_ms': _BASE_MS + 2000,
                    'event_type': 'frame',
                    'app_name': 'mstsc.exe',
                    'window_title': '远程桌面连接',
                    'redacted': False,
                    'element': {'role': 'Edit', 'name': '工资卡 6222'},
                    'frame': {'frame_id': 'f_bank', 'rel_path': 'frames/f_bank.webp', 'trigger': 'grid_diff_1hz'},
                },
            ]
            simp.build_rcap_bundle(
                rcap_path,
                {
                    'session_id': '20261209T120000_ocrtest1', 'started_utc_ms': _BASE_MS,
                    'ended_utc_ms': _BASE_MS + 5000, 'clock': {'offset_ms': 3000},
                },
                events,
                frames={
                    'frames/f_text.webp': b'TEXT_BYTES', 'frames/f_erp.webp': b'ERP_BYTES',
                    'frames/f_bank.webp': b'BANK_BYTES',
                },
            )

            def fake_ocr(img_path: str):
                if img_path.endswith('f_erp.webp'):
                    return ['供应商编码', '未核销金额 128500.00', '税率 13%'], {
                        'engine': 'fake_rapidocr', 'elapsed_ms': 12,
                    }
                return ['中国工商银行企业网银', '请输入支付密码'], {'engine': 'fake_rapidocr', 'elapsed_ms': 9}

            db_path = os.path.join(tmp, 'reeng.db')
            media_dir = os.path.join(tmp, 'media')
            con = _open_test_db(db_path)
            try:
                res = simp.import_rcap_bundle(
                    con, rcap_path, media_root=media_dir, ingest_audio=False, run_ocr=True, ocr_fn=fake_ocr,
                    ocr_limit=2,
                )
                self.assertTrue(res['ok'])
                self.assertEqual(res['ocr']['enriched'], 1)
                self.assertEqual(res['ocr']['redacted_by_ocr'], 1)

                # ERP frame enriched & searchable via CJK FTS5
                fts_q, _ = rfts.build_fts_query('未核销金额')
                hits = con.execute(
                    'SELECT s.span_id FROM l0_screen_fts f JOIN l0_screen_spans s ON s.rowid = f.rowid '
                    'WHERE l0_screen_fts MATCH ?', (fts_q,),
                ).fetchall()
                self.assertEqual([h['span_id'] for h in hits], ['scout_frame:20261209T120000_ocrtest1:f_erp'])

                # Sensitive bank screenshot discovered by OCR was physically deleted from disk & redacted
                bank_path = os.path.join(media_dir, 'scout', '20261209T120000_ocrtest1', 'frames', 'f_bank.webp')
                self.assertFalse(os.path.exists(bank_path))
                bank_row = con.execute(
                    "SELECT redacted, text_clean, meta_json FROM l0_screen_spans "
                    "WHERE span_id = 'scout_frame:20261209T120000_ocrtest1:f_bank'"
                ).fetchone()
                self.assertEqual(bank_row['redacted'], 1)
                self.assertEqual(bank_row['text_clean'], '')
                self.assertNotIn('工资卡', bank_row['meta_json'])
                trace = simp.query_scout_trace(con, '20261209T120000_ocrtest1')
                self.assertNotIn('工资卡', json.dumps(trace, ensure_ascii=False))
                # No rel_ms in these events: it is the time since the start, whatever the recorder's clock is off by
                self.assertEqual([a['rel_ms'] for a in trace['actions']], [500, 1000, 2000])
            finally:
                con.close()

    def test_cli_scout_import_and_sovereign_vault_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rcap_path = os.path.join(tmp, '20261209_测试调研_发给郑工.rcap')
            sid = '20261209T130000_clitest1'
            _make_golden_bundle(rcap_path, session_id=sid)

            reeng_data = os.path.join(tmp, 'reeng-data')
            env = {**os.environ, 'REENG_DATA': reeng_data}
            cli = [sys.executable, os.path.join(_CORE, 'ingest', 'reeng_ingest.py')]

            # 1. --validate-only
            p_val = subprocess.run(
                [*cli, 'scout-import', rcap_path, '--validate-only'],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(p_val.returncode, 0, p_val.stderr)
            self.assertTrue(json.loads(p_val.stdout)['ok'])

            # 2. Import via CLI (--no-audio)
            p_imp = subprocess.run(
                [*cli, 'scout-import', rcap_path, '--no-audio'],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(p_imp.returncode, 0, p_imp.stderr)
            imp_out = json.loads(p_imp.stdout)
            self.assertTrue(imp_out['ok'])
            self.assertEqual(imp_out['recipient_name'], '郑工')

            # 3. Query trace via CLI
            p_tr = subprocess.run(
                [*cli, 'scout-import', '--trace', sid],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(p_tr.returncode, 0, p_tr.stderr)
            tr_out = json.loads(p_tr.stdout)
            self.assertTrue(tr_out['ok'])
            self.assertEqual(len(tr_out['actions']), 7)

            # 4. Status includes ui_actions
            p_st = subprocess.run([*cli, 'status'], capture_output=True, text=True, env=env, check=False)
            self.assertEqual(p_st.returncode, 0, p_st.stderr)
            self.assertEqual(json.loads(p_st.stdout)['ui_actions'], 7)

            # 5. Sovereign Vault export -> verify -> cold restore preserves l0_ui_actions 100%
            db_path = os.path.join(reeng_data, 'reeng.db')
            vault_dir = os.path.join(tmp, 'vault')
            restored_db = os.path.join(tmp, 'restored.db')
            svault.export_vault(db_path, vault_dir, table_format='jsonl.gz')
            v_res = svault.verify_vault(vault_dir, db_path=db_path)
            self.assertTrue(v_res['ok'], v_res['errors'])

            r_res = svault.restore_vault(vault_dir, restored_db)
            self.assertTrue(r_res['ok'], r_res)
            rcon = sqlite3.connect(restored_db)
            try:
                self.assertEqual(rcon.execute('SELECT COUNT(*) FROM l0_ui_actions').fetchone()[0], 7)
                self.assertEqual(rcon.execute('SELECT COUNT(*) FROM l0_screen_spans').fetchone()[0], 3)
            finally:
                rcon.close()

    def test_legacy_recall_scout_v1_archive_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_rcap = os.path.join(tmp, 'src.rcap')
            leg_rcap = os.path.join(tmp, 'legacy_20261209.rcap')
            _make_golden_bundle(src_rcap, session_id='20261209T101500_leg00001')

            with zipfile.ZipFile(src_rcap, 'r') as zin, zipfile.ZipFile(leg_rcap, 'w') as zout:
                for info in zin.infolist():
                    data = zin.read(info.filename)
                    if info.filename == 'manifest.json':
                        m = json.loads(data.decode('utf-8'))
                        m['schema_version'] = 'recall.scout.v1'
                        data = json.dumps(m, ensure_ascii=False, indent=2).encode('utf-8')
                    zout.writestr(info, data)

            val = simp.validate_rcap_archive(leg_rcap)
            self.assertTrue(val['ok'], val['errors'])
            self.assertEqual(val['manifest']['schema_version'], 'recall.scout.v1')

            db_path = os.path.join(tmp, 'reeng.db')
            con = _open_test_db(db_path)
            try:
                res = simp.import_rcap_bundle(con, leg_rcap, media_root=os.path.join(tmp, 'media'), ingest_audio=False)
                self.assertTrue(res['ok'])
                self.assertEqual(res['actions_written'], 7)
            finally:
                con.close()


if __name__ == '__main__':
    unittest.main()
