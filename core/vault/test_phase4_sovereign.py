"""test_phase4_sovereign.py — End-to-end tests for Phase 4 Sovereign Vault, sensors, and model hot-swap recompute."""
from __future__ import annotations

import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.abspath(os.path.join(_HERE, '..'))
_REPO = os.path.abspath(os.path.join(_CORE, '..'))
for _p in (
    _CORE,
    os.path.join(_CORE, 'ingest'),
    os.path.join(_CORE, 'gateway'),
    os.path.join(_REPO, 'adapters'),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_fts as rfts
import reeng_ingest as ring
import reeng_query as rq
from edge_sensors import edge_sensors as edge_sns
from gateway import realtime_api as rt_api
from gateway.reeng_mcp import ReEngMCPServer
from hyprland_sensor import hyprland_sensor as hypr_sns
from semantic import digital_twin as twin
from semantic import l1_engine as l1
from semantic import l2_engine as l2
from semantic import l3_engine as l3
from semantic import recompute as sem_recompute
from semantic import schema as sem_schema
from semantic import semantic_db as sdb

from vault import sovereign_vault as svault


class _FakeHotSwapLLM:
    """Deterministic fake OpenAI-compatible client simulating a swapped model (e.g. qwen3-32b-local)."""

    def __init__(self, model_tag: str, title_prefix: str, commitment_what: str) -> None:
        self.model = model_tag
        self.model_tag = model_tag
        self.backend_tag = 'vllm-hot-swap'
        self._title_prefix = title_prefix
        self._commitment_what = commitment_what
        self.calls = 0

    def is_breaker_open(self) -> bool:
        return False

    def extract_json(self, **kwargs):
        self.calls += 1
        data = {
            'title': f'{self._title_prefix}：季度报价与交付排期',
            'topics': ['季度报价', '交付排期'],
            'summary_bullets': [
                {'text': f'{self._title_prefix}确认周五前发出更新版季度报价单', 'evidence_indices': [1]},
            ],
            'participants': [
                {'speaker_ref': 'spk:self', 'display_name': 'Alex', 'role_hint': 'owner', 'confidence_grade': 'high'},
                {
                    'speaker_ref': 'spk:person:zhaoliu', 'display_name': '赵六', 'role_hint': 'peer',
                    'confidence_grade': 'high',
                },
            ],
            'decisions': [
                {
                    'statement': f'{self._title_prefix}采用架构C主权方案交付',
                    'rationale': '零厂商锁死且支持冷恢复',
                    'status': 'agreed',
                    'confidence_grade': 'high',
                    'evidence_indices': [1],
                },
            ],
            'commitments': [
                {
                    'promisor': 'spk:self',
                    'promisee': 'spk:person:zhaoliu',
                    'direction': 'i_owe',
                    'what': self._commitment_what,
                    'due_raw': '2026-12-11',
                    'confidence_grade': 'high',
                    'evidence_indices': [1],
                },
            ],
            'action_items': [
                {
                    'title': '核对主权导出校验脚本',
                    'owner_ref': 'spk:self',
                    'owner_name': 'Alex',
                    'due_raw': '2026-12-11',
                    'priority_hint': 'high',
                    'confidence_grade': 'high',
                    'evidence_indices': [2],
                },
            ],
            'open_questions': [],
            'entities': [
                {
                    'canonical_name': '赵六', 'kind': 'person', 'surface_forms': ['赵六'],
                    'suspected_asr_variants': [], 'confidence_grade': 'high', 'evidence_indices': [1],
                },
                {
                    'canonical_name': 'ReEng主权库', 'kind': 'project', 'surface_forms': ['ReEng'],
                    'suspected_asr_variants': [], 'confidence_grade': 'high', 'evidence_indices': [2],
                },
            ],
            'commentary_notes': [],
        }
        return {
            'data': data,
            'usage': {'completion_tokens': 256},
            'timings': {},
            'elapsed_ms': 12,
            'model_id': self.model_tag,
            'backend_tag': self.backend_tag,
        }


def _seed_full_reeng_db(db_path: str, media_file_path: str) -> dict[str, object]:
    """Build a complete reeng.db with L0, voiceprint BLOB, L1, L2, overrides, tombstones, L3, Twin, Vocab."""
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys = ON')
    ring.ensure_schema(con)
    sem_schema.ensure_semantic_schema(con)

    t0 = 1796608800000  # 2026-12-07 10:00:00 UTC+8 -> 02:00 UTC
    con.execute("INSERT OR IGNORE INTO settings VALUES ('reference_clock', 'utc')")
    con.execute("INSERT OR IGNORE INTO devices VALUES ('win', 'WIN', 'desktop', ?)", (t0,))
    con.execute("INSERT OR IGNORE INTO devices VALUES ('iphone', 'iPhone', 'phone', ?)", (t0,))
    con.execute(
        'INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method, detail_json) '
        "VALUES ('win', ?, -15, 12, 'sntp:time.apple.com', '{\"rtt_ms\": 20}')",
        (t0,),
    )
    con.execute(
        "INSERT INTO ingest_batches VALUES ('bat_1', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready', '{}', 'cf:m1', NULL)",
        (t0, t0, t0 + 60_000),
    )

    media_bytes = b'RIFF\x24\x00\x00\x00WAVEfmt reeng-sovereign-test-audio-payload'
    with open(media_file_path, 'wb') as f:
        f.write(media_bytes)
    m_sha = svault._sha256_bytes(media_bytes)
    con.execute(
        'INSERT INTO media VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (
            'med_001', 'bat_1', 'iphone', media_file_path, m_sha, 'pcm_' + m_sha[:12], len(media_bytes), 30_000,
            '同步会录音', t0, 'm4a:creation_time', t0, 500, t0,
        ),
    )

    # Voiceprint binary float32 BLOB
    emb = np.linspace(0.1, 0.9, 16, dtype=np.float32)
    emb_bytes = emb.tobytes()
    con.execute(
        'INSERT INTO speaker_voiceprints VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        ('spk:mobile:iphone:1', 'iphone', 1, 16, 4, emb_bytes, 'campplus_zh_cn_16k', t0),
    )

    # Speaker registry & aliases
    con.execute("INSERT INTO speaker_registry VALUES ('spk:self', 'Alex', 'claimed', 1, 'confirmed', ?)", (t0,))
    con.execute(
        "INSERT INTO speaker_registry VALUES ('spk:person:zhaoliu', '赵六', 'claimed', 0, 'confirmed', ?)", (t0,)
    )
    con.execute("INSERT INTO speaker_aliases VALUES ('spk:win:1', 'spk:self', ?, 'user')", (t0,))
    con.execute("INSERT INTO speaker_aliases VALUES ('spk:mobile:iphone:1', 'spk:person:zhaoliu', ?, 'user')", (t0,))

    # L0 utterances
    utts = [
        (
            'utt_001', 'desktop_win', 'win', None, 'mic', t0, t0 + 12_000, 'exact',
            '我周五前把季度报价单发给赵六，架构C主权方案就这么定了。',
            '我周五前把季度报价单发给赵六，架构C主权方案就这么定了。', 'spk:win:1', 'spk:self', 0.95, 0, 'zh',
            'NEUTRAL', '[]', t0, t0 + 12_000, None, 1, t0,
        ),
        (
            'utt_002', 'cf_inbox', 'iphone', 'bat_1', 'imported', t0 + 14_000, t0 + 28_000, 'exact',
            '好的，我会同步核对主权导出校验脚本和会议纪要。', '好的，我会同步核对主权导出校验脚本和会议纪要。',
            'spk:mobile:iphone:1', 'spk:person:zhaoliu', 0.91, 0, 'zh', 'HAPPY', '[]', t0 + 14_000, t0 + 28_000,
            None, 1,
            t0,
        ),
    ]
    con.executemany(
        'INSERT INTO l0_utterances VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        utts,
    )

    # L0 screen span
    con.execute(
        "INSERT INTO l0_screen_spans VALUES ('scr_001', 'desktop_frames', 'win', NULL, 'frame', ?, ?, "
        "'DingTalk.exe', '季度报价同步会 - 钉钉会议', 'meeting.dingtalk.com', 'meeting_active', 'rapidocr', "
        "'季度报价单与架构C排期', '季度报价单与架构C排期', 0, '{\"rapidocr_done\": 1, \"snapshot_path\": "
        "\"/tmp/snap1.png\"}', ?)",
        (t0 - 5_000, t0 + 35_000, t0),
    )

    # L1 scene
    scene_id = 'scn_01PHASE4TEST0001'
    meta = {
        'title_hint': '季度报价同步会',
        'screen_context_summary': {'meeting_titles': ['季度报价同步会']},
        'dominant_focused_apps': ['DingTalk.exe'],
    }
    gov = {'share_tier': 'L2_shareable_derivative', 'consent': {'notice_status': 'ok'}}
    con.execute(
        'INSERT INTO l1_scenes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            scene_id, '2026-12-07', t0, t0 + 28_000, 26_000, 0, 'sealed', 'complete',
            'meeting', 0.94, None, None, 0, 'win', '[]', '[]',
            json.dumps(meta, ensure_ascii=False), json.dumps(gov, ensure_ascii=False),
            'l1ck_test_1', 'l1ch_test_1', l1.L1Config().rule_schema_ver, 0, None, t0,
        ),
    )
    con.execute("INSERT INTO l1_scene_utterances VALUES (?, 1, 'utt_001', 'primary', 'spk:self', 0)", (scene_id,))
    con.execute(
        "INSERT INTO l1_scene_utterances VALUES (?, 2, 'utt_002', 'primary', 'spk:person:zhaoliu', 0)", (scene_id,)
    )

    # L2 extraction using initial model `inkling-2-mini`
    bundle = sdb.load_scene_bundle(con, scene_id)
    assert bundle is not None
    fake_v1 = _FakeHotSwapLLM('inkling-2-mini', 'Inkling初版', '周五前发出季度报价单')
    ext_v1 = l2.extract_scene_l2(bundle, llm_client=fake_v1, extraction_mode='default', now_ms=t0 + 40_000)
    sdb.persist_l2_extraction(con, bundle, ext_v1, is_active=True)
    con.execute('UPDATE l2_extractions SET l3_exportable = 1 WHERE scene_id = ?', (scene_id,))

    # User override & tombstone
    sdb.apply_user_override(
        con,
        op_type='override_type',
        target_scene_id=scene_id,
        payload={'scene_type': 'meeting', 'reason': 'confirmed_by_user'},
        origin_device='cli',
        override_id='ovr_phase4_keep_01',
    )
    con.execute(
        "INSERT INTO tombstones VALUES ('scene', 'scn_purged_old', '2026-12-06', 'privacy_purge', ?)",
        (t0 - 100_000,),
    )

    # Vocab approved candidate
    con.execute(
        "INSERT INTO vocab_candidates VALUES ('voc_01', 'ReEng主权库', 'project', 'bias_only', 'ReEng', 'approved', "
        "2, 4, '[]', 0.9, ?, ?, 'synced', ?)",
        (t0, t0, t0),
    )

    # L3 distill + Twin persona + Audit
    l3.distill_l3_memory(con, scene_ids=[scene_id], force=True, now_ms=t0 + 50_000)
    twin.refresh_persona_profile(con)
    twin.propose_action(
        con, tier=twin.T3_EXTERNAL_EXEC, action_type='send_email', payload={'to': 'a@example.com'}, reason='test'
    )

    # Build all 4 FTS5 tables
    rfts.rebuild_fts(con)
    sem_schema.rebuild_l2_fts(con)
    sem_schema.rebuild_facts_fts(con)
    con.commit()
    con.close()
    return {
        'scene_id': scene_id, 't0': t0, 'media_bytes': media_bytes, 'emb_bytes': emb_bytes,
        'l2_ck_v1': ext_v1['l2_cache_key'],
    }


class Phase4SovereignTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'source_reeng.db')
        self.media_path = os.path.join(self.tmp.name, 'orig_med_001.wav')
        self.seed = _seed_full_reeng_db(self.db_path, self.media_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # --- 1. ReEng Sovereign Vault v1: Export / Verify / Cold Restore (100% Parity) ---

    def test_vault_export_verify_cold_restore_100pct_parity(self) -> None:
        vault_dir = os.path.join(self.tmp.name, 'vault_v1')
        exp = svault.export_vault(self.db_path, vault_dir, table_format='jsonl.gz')
        self.assertTrue(exp['ok'])
        self.assertEqual(exp['vault_version'], svault.VAULT_VERSION)
        self.assertGreaterEqual(exp['tables_exported'], 20)
        self.assertGreaterEqual(exp['events_count'], 5)
        self.assertTrue(os.path.isfile(os.path.join(vault_dir, 'vault.manifest.json')))
        self.assertTrue(os.path.isfile(os.path.join(vault_dir, 'events.jsonl')))

        # Verify against original DB
        ver = svault.verify_vault(vault_dir, db_path=self.db_path)
        self.assertTrue(ver['ok'], msg=ver.get('errors'))
        self.assertEqual(ver['parity']['parity_pct'], 100.0)
        self.assertTrue(ver['parity']['overall_match'])
        self.assertTrue(ver['parity']['fts_match'])

        # Cold restore into a completely fresh SQLite DB
        restored_db = os.path.join(self.tmp.name, 'cold_restored.db')
        res = svault.restore_vault(vault_dir, restored_db)
        self.assertTrue(res['ok'], msg=res.get('verify_errors'))
        self.assertEqual(res['parity']['parity_pct'], 100.0)
        self.assertTrue(res['parity']['overall_match'])
        self.assertTrue(res['parity']['fts_match'])

        # Verify binary voiceprint BLOB survived bit-identically & Chinese FTS5 works immediately
        con = rq.open_ro(restored_db)
        try:
            vp = con.execute(
                "SELECT embedding_blob FROM speaker_voiceprints WHERE speaker_ref='spk:mobile:iphone:1'"
            ).fetchone()
            self.assertEqual(bytes(vp['embedding_blob']), self.seed['emb_bytes'])
            search_res = rq.query_search(con, '季度报价单', scope='all')
            self.assertGreaterEqual(search_res['count'], 2)
            # Verify user override, tombstone, speakers, commitments, L3 facts & edges all intact
            self.assertEqual(con.execute('SELECT COUNT(*) FROM user_overrides').fetchone()[0], 1)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM tombstones').fetchone()[0], 1)
            self.assertGreaterEqual(con.execute('SELECT COUNT(*) FROM memory_facts').fetchone()[0], 2)
            self.assertGreaterEqual(con.execute('SELECT COUNT(*) FROM memory_edges').fetchone()[0], 1)
        finally:
            con.close()

    def test_vault_covers_every_table(self) -> None:
        con = sqlite3.connect(self.db_path)
        self.addCleanup(con.close)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        plain = {t for t in tables if not t.startswith('sqlite_') and '_fts' not in t}
        self.assertEqual(
            plain - set(svault.VAULT_TABLES) - svault.DERIVED_TABLES, set(),
            'a new table must join VAULT_TABLES, or DERIVED_TABLES when a worker tick can rebuild it',
        )
        self.assertEqual(set(svault._TABLE_ORDER_BY), set(svault.VAULT_TABLES))
        self.assertEqual(svault.unexported_tables(con), {})
        con.execute('CREATE TABLE side_notes (x)')
        con.execute('INSERT INTO side_notes VALUES (1)')
        self.assertEqual(svault.unexported_tables(con), {'side_notes': 1})

    def test_vault_keeps_people_decisions_and_resets_derived_state(self) -> None:
        con = sqlite3.connect(self.db_path)
        con.execute("INSERT INTO person_overrides VALUES ('status', '王五', '{\"left\": \"2026-12-20\"}', 5)")
        con.execute(
            "INSERT INTO proactive_dispatches (dispatch_id, dedup_key, trigger_kind, title, summary_text, markdown, "
            "created_at_ms) "
            "VALUES ('pd1', 'k1', 'morning_radar', 't', 's', 'm', 7)"
        )
        con.execute("INSERT INTO settings VALUES ('people_sync_watermark_ms', '99')")
        con.commit()
        con.close()

        def restored(name: str, **opts: object) -> tuple[dict, sqlite3.Connection]:
            vault_dir = os.path.join(self.tmp.name, f'vault_{name}')
            svault.export_vault(self.db_path, vault_dir, **opts)
            res = svault.restore_vault(vault_dir, os.path.join(self.tmp.name, f'{name}.db'))
            self.assertTrue(res['ok'], msg=res['verify_errors'])
            db = sqlite3.connect(os.path.join(self.tmp.name, f'{name}.db'))
            self.addCleanup(db.close)
            return res, db

        res, full = restored('people')
        self.assertTrue(res['parity']['overall_match'])
        self.assertEqual(full.execute('SELECT kind, subject FROM person_overrides').fetchall(), [('status', '王五')])
        self.assertEqual(full.execute('SELECT dispatch_id FROM proactive_dispatches').fetchall(), [('pd1',)])
        # person_mentions is not in the vault: a kept watermark would leave the people directory empty for good
        self.assertIsNone(full.execute("SELECT 1 FROM settings WHERE key = 'people_sync_watermark_ms'").fetchone())
        _, l0_only = restored('people_l0', l0_only=True)
        self.assertEqual(l0_only.execute('SELECT COUNT(*) FROM person_overrides').fetchone()[0], 1)

    def test_vault_of_an_older_version_still_verifies(self) -> None:
        vault_dir = os.path.join(self.tmp.name, 'vault_old')
        svault.export_vault(self.db_path, vault_dir)
        man_path = os.path.join(vault_dir, 'vault.manifest.json')
        with open(man_path, encoding='utf-8') as f:
            man = json.load(f)
        del man['parity']['domains']['people_and_dispatches']  # written before the domain existed
        man['parity']['overall_sha256'] = '0' * 64
        with open(man_path, 'w', encoding='utf-8') as f:
            json.dump(man, f)
        res = svault.restore_vault(vault_dir, os.path.join(self.tmp.name, 'old.db'))
        self.assertTrue(res['ok'], msg=res['verify_errors'])
        self.assertTrue(res['parity']['overall_match'])

    def test_vault_restores_after_a_scene_was_tombstoned(self) -> None:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        sdb._tombstone_scene(con, self.seed['scene_id'], reason='re_segmented', now_ms=self.seed['t0'] + 90_000)
        con.commit()
        con.close()
        vault_dir = os.path.join(self.tmp.name, 'vault_tomb')
        svault.export_vault(self.db_path, vault_dir)
        res = svault.restore_vault(vault_dir, os.path.join(self.tmp.name, 'tomb.db'))
        self.assertEqual((res['ok'], res['verify_errors'], res['verify_warnings']), (True, [], []))
        self.assertEqual(res['parity']['actual_fts']['l2_extractions_fts'], 0)

    def test_drifted_source_index_is_a_warning_on_restore(self) -> None:
        con = sqlite3.connect(self.db_path)
        con.execute(
            "INSERT INTO l2_extractions_fts (rowid, scene_id, extraction_mode, tokens) "
            "VALUES (999, 'gone', 'default', '旧')"
        )
        con.commit()
        con.close()
        vault_dir = os.path.join(self.tmp.name, 'vault_drift')
        svault.export_vault(self.db_path, vault_dir)
        res = svault.restore_vault(vault_dir, os.path.join(self.tmp.name, 'drift.db'))
        self.assertTrue(res['ok'], msg=res['verify_errors'])
        self.assertIn('FTS5 row count mismatch', res['verify_warnings'][0])
        # An index left empty on purpose is still reported as an error
        bare = svault.restore_vault(vault_dir, os.path.join(self.tmp.name, 'bare.db'), rebuild_fts=False)
        self.assertFalse(bare['ok'])

    def test_vault_export_reads_one_snapshot(self) -> None:
        # A tick that commits while the export runs must not end up in half of the files.
        orig = svault.compute_db_parity

        def parity_then_a_tick(con: sqlite3.Connection) -> dict:
            out = orig(con)
            w = sqlite3.connect(self.db_path)
            w.execute("INSERT INTO speaker_registry VALUES ('spk:late', '晚到', 'claimed', 0, 'confirmed', 1)")
            w.commit()
            w.close()
            return out

        vault_dir = os.path.join(self.tmp.name, 'vault_snap')
        with mock.patch.object(svault, 'compute_db_parity', parity_then_a_tick):
            svault.export_vault(self.db_path, vault_dir)
        res = svault.restore_vault(vault_dir, os.path.join(self.tmp.name, 'snap.db'))
        self.assertTrue(res['ok'], msg=res['verify_errors'])
        self.assertEqual(res['restored_tables']['speaker_registry'], 2)

    def test_vault_encrypted_media_and_fail_closed_tamper_guards(self) -> None:
        vault_dir = os.path.join(self.tmp.name, 'vault_enc')
        secret = 'sovereign-passphrase-2026!'
        exp = svault.export_vault(
            self.db_path,
            vault_dir,
            include_media=True,
            encrypt_passphrase=secret,
        )
        self.assertTrue(exp['ok'])
        self.assertEqual(exp['media_exported'], 1)
        self.assertTrue(exp['media_encrypted'])

        # Wrong passphrase must fail closed on verify and restore
        bad_ver = svault.verify_vault(vault_dir, encrypt_passphrase='wrong-password')
        self.assertFalse(bad_ver['ok'])
        self.assertTrue(any('media verify failed' in e for e in bad_ver['errors']))

        restored_db = os.path.join(self.tmp.name, 'restored_enc.db')
        restored_media = os.path.join(self.tmp.name, 'restored_media')
        with self.assertRaises(ValueError):
            svault.restore_vault(vault_dir, restored_db, target_media_dir=restored_media, encrypt_passphrase='wrong')

        # Correct passphrase restores media bit-identically and remaps media.path
        ok_res = svault.restore_vault(
            vault_dir, restored_db, target_media_dir=restored_media, encrypt_passphrase=secret
        )
        self.assertTrue(ok_res['ok'], msg=ok_res.get('verify_errors'))
        self.assertEqual(ok_res['media_restored'], 1)
        self.assertEqual(ok_res['parity']['parity_pct'], 100.0)
        con = rq.open_ro(restored_db)
        try:
            new_path = con.execute("SELECT path FROM media WHERE media_id='med_001'").fetchone()['path']
            self.assertTrue(new_path.startswith(os.path.abspath(restored_media)))
            with open(new_path, 'rb') as nf:
                self.assertEqual(nf.read(), self.seed['media_bytes'])
        finally:
            con.close()

        # Tamper detection on events.jsonl fails closed
        ev_path = os.path.join(vault_dir, 'events.jsonl')
        with open(ev_path, 'a', encoding='utf-8') as f:
            f.write('{"event_type":"tampered","ts_ms":1,"entity_id":"x","table":"tombstones","data":{},"event_sha256":"bad"}\n')
        tampered = svault.verify_vault(vault_dir)
        self.assertFalse(tampered['ok'])
        self.assertTrue(any('sha256 mismatch' in e or 'tampered' in e for e in tampered['errors']))

        # Path traversal in manifest must be rejected
        man_path = os.path.join(vault_dir, 'vault.manifest.json')
        with open(man_path, encoding='utf-8') as mf_in:
            man = json.load(mf_in)
        man['file_hashes']['../escape.txt'] = '0' * 64
        with open(man_path, 'w', encoding='utf-8') as mf:
            json.dump(man, mf)
        trav = svault.verify_vault(vault_dir)
        self.assertFalse(trav['ok'])
        self.assertTrue(any('traversal' in e or 'unsafe' in e for e in trav['errors']))

    def test_vault_l0_only_export_replays_immutable_events(self) -> None:
        vault_dir = os.path.join(self.tmp.name, 'vault_l0_only')
        exp = svault.export_vault(self.db_path, vault_dir, l0_only=True)
        self.assertTrue(exp['ok'])
        self.assertGreaterEqual(exp['events_count'], 4)

        cold_l0 = os.path.join(self.tmp.name, 'cold_l0.db')
        res = svault.restore_vault(vault_dir, cold_l0, replay_events=True)
        self.assertTrue(res['ok'])
        self.assertGreaterEqual(res['events_replayed'], 4)
        con = rq.open_ro(cold_l0)
        try:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM l0_utterances').fetchone()[0], 2)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM l1_scenes').fetchone()[0], 0)
            # Immutable governance state survived even in L0-only vault via events.jsonl replay!
            self.assertEqual(con.execute('SELECT COUNT(*) FROM user_overrides').fetchone()[0], 1)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM speaker_registry').fetchone()[0], 2)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM speaker_aliases').fetchone()[0], 2)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM tombstones').fetchone()[0], 1)
        finally:
            con.close()

    # --- 2. Multi-Device Sensors: Omarchy Hyprland + Voice Recorder + Smartwatch ---

    def test_hyprland_sensor_survives_a_failed_push(self) -> None:
        hypr_dir = os.path.join(self.tmp.name, 'hypr', 'sig')
        os.makedirs(hypr_dir)
        titles = ['一' * 3 + ' - 腾讯会议', '二' * 3 + ' - 腾讯会议', '三' * 3 + ' - 腾讯会议']
        events = ''.join(f'activewindow>>chromium,{t}\n' for t in titles).encode()
        pushes: list[list[str]] = []

        def push(_url: str, spans: list[dict], **_kw: object) -> dict:
            pushes.append([sp['window_title'] for sp in spans])
            if len(pushes) == 1:
                raise urllib.error.URLError('WIN is asleep')
            return {}

        def hyprland(server: socket.socket) -> None:
            conn, _ = server.accept()
            with conn:
                cut = events.index('二'.encode()) + 1  # inside a character
                conn.sendall(events[:cut])
                read_first.wait(5)
                conn.sendall(events[cut:])

        read_first = threading.Event()
        parse = hypr_sns.parse_hyprland_event_line

        def parse_and_tell(line: str) -> tuple[str, str] | None:
            read_first.set()
            return parse(line)

        with (
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server,
            mock.patch.dict(os.environ, {'HYPRLAND_INSTANCE_SIGNATURE': 'sig', 'XDG_RUNTIME_DIR': self.tmp.name}),
            mock.patch.object(hypr_sns, 'push_spans_http', push),
            mock.patch.object(hypr_sns, 'query_hyprctl_clients', return_value=[]),
            mock.patch.object(hypr_sns, 'parse_hyprland_event_line', parse_and_tell),
            mock.patch('sys.stderr'),
        ):
            server.bind(os.path.join(hypr_dir, '.socket2.sock'))
            server.listen(1)
            peer = threading.Thread(target=hyprland, args=(server,))
            peer.start()
            res = hypr_sns.run_live_hyprland_sensor(
                push_url='http://win/v1/sensors/spans', push_token='sensor-test-token', duration_s=5
            )
            peer.join()
        self.assertEqual(res['spans_emitted'], 3)
        self.assertEqual(pushes, [titles[:1], titles[:2], titles[2:]])

    def _run_sensor_main(
        self, argv: list[str], push: mock.Mock, env: dict[str, str] | None = None
    ) -> tuple[int, str, str, mock.Mock]:
        """Run hyprland_sensor.main against a fake Hyprland that sends three meeting windows and hangs up."""
        hypr_dir = os.path.join(self.tmp.name, 'hypr', 'sig')
        os.makedirs(hypr_dir, exist_ok=True)
        sock_path = os.path.join(hypr_dir, '.socket2.sock')
        if os.path.exists(sock_path):
            os.unlink(sock_path)
        events = ''.join(f'activewindow>>chromium,{t} - 腾讯会议\n' for t in ('一', '二', '三')).encode()

        def hyprland(server: socket.socket) -> None:
            try:
                conn, _ = server.accept()
            except OSError:  # main() exited before it looked for Hyprland
                return
            with conn:
                conn.sendall(events)

        clean = {k: v for k, v in os.environ.items() if k not in ('REENG_MCP_TOKEN', 'RECALL_MCP_TOKEN')}
        clean.update({'HYPRLAND_INSTANCE_SIGNATURE': 'sig', 'XDG_RUNTIME_DIR': self.tmp.name, **(env or {})})
        out, err = io.StringIO(), io.StringIO()
        find_socket = mock.Mock(wraps=hypr_sns.find_hyprland_socket2)
        with (
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server,
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(hypr_sns, 'push_spans_http', push),
            mock.patch.object(hypr_sns, 'find_hyprland_socket2', find_socket),
            mock.patch.object(hypr_sns, 'query_hyprctl_clients', return_value=[]),
            mock.patch('sys.stdout', out),
            mock.patch('sys.stderr', err),
        ):
            server.bind(sock_path)
            server.listen(1)
            server.settimeout(5)
            peer = threading.Thread(target=hyprland, args=(server,), daemon=True)
            peer.start()
            try:
                rc = hypr_sns.main(argv)
            except SystemExit as exc:
                rc = exc.code
            if find_socket.called:
                peer.join(6)
        return rc, out.getvalue(), err.getvalue(), find_socket

    def test_hyprland_sensor_push_needs_a_token(self) -> None:
        url = 'http://win:8765/v1/sensors/spans'
        tok_file = os.path.join(self.tmp.name, 'tok.txt')
        empty_file = os.path.join(self.tmp.name, 'empty.txt')
        json_file = os.path.join(self.tmp.name, 'tok.json')
        with open(tok_file, 'w', encoding='utf-8') as f:
            f.write('file-token\nsecond line\n')
        open(empty_file, 'w').close()

        # Refused before it looks for Hyprland or sends anything; RECALL_MCP_TOKEN is not a source
        for argv, env, want in (
            (['--push-url', url], {}, 'REENG_MCP_TOKEN'),
            (['--push-url', url], {'RECALL_MCP_TOKEN': 'recall-only-token'}, '--token-file'),
            (['--push-url', url, '--token-file', empty_file], {'REENG_MCP_TOKEN': 'env-token'}, '--token-file'),
            (['--push-url', url, '--token-file', os.path.join(self.tmp.name, 'missing')], {},
             'cannot read --token-file'),
        ):
            push = mock.Mock(return_value={})
            rc, _, err, find_socket = self._run_sensor_main(argv, push, env)
            self.assertEqual(rc, 2, argv)
            self.assertIn(want, err)
            self.assertNotIn('Traceback', err)
            push.assert_not_called()
            find_socket.assert_not_called()

        # Spool only needs no token
        spool = os.path.join(self.tmp.name, 'spool.jsonl')
        push = mock.Mock(return_value={})
        rc, out, _, _ = self._run_sensor_main(['--spool', spool], push)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['spans_emitted'], 3)
        with open(spool, encoding='utf-8') as f:
            self.assertEqual(len(f.readlines()), 3)
        push.assert_not_called()

        # The file wins over the environment; JSON files use the gateway's keys
        with mock.patch.dict(os.environ, {'REENG_MCP_TOKEN': 'env-token', 'RECALL_MCP_TOKEN': 'recall-token'}):
            self.assertEqual(hypr_sns.load_push_token(tok_file), 'file-token')
            self.assertEqual(hypr_sns.load_push_token(None), 'env-token')
            for key in ('mcp_token', 'token', 'bearer_token'):
                with open(json_file, 'w', encoding='utf-8') as f:
                    json.dump({key: ' json-token '}, f)
                self.assertEqual(hypr_sns.load_push_token(json_file), 'json-token', key)
        with mock.patch.dict(os.environ, {'RECALL_MCP_TOKEN': 'recall-token'}):
            os.environ.pop('REENG_MCP_TOKEN', None)
            self.assertIsNone(hypr_sns.load_push_token(None))
        with self.assertRaises(ValueError):
            hypr_sns.run_live_hyprland_sensor(push_url=url)

    def test_hyprland_sensor_stops_when_the_gateway_rejects_the_token(self) -> None:
        url = 'http://win:8765/v1/sensors/spans'
        tok_file = os.path.join(self.tmp.name, 'tok.json')
        with open(tok_file, 'w', encoding='utf-8') as f:
            json.dump({'mcp_token': 'file-sensor-token'}, f)
        for code, argv_tok, env, token, fix in (
            (401, ['--token-file', tok_file], {}, 'file-sensor-token', 'token'),
            (403, [], {'REENG_MCP_TOKEN': 'env-sensor-token'}, 'env-sensor-token', '--allow-write'),
        ):
            spool = os.path.join(self.tmp.name, f'spool-{code}.jsonl')
            push = mock.Mock(side_effect=urllib.error.HTTPError(url, code, 'rejected', {}, None))
            rc, out, err, _ = self._run_sensor_main(['--push-url', url, '--spool', spool, *argv_tok], push, env)
            self.assertEqual(rc, hypr_sns.EXIT_PUSH_REJECTED, code)
            self.assertEqual(push.call_count, 1, code)  # no retry: the same token is refused every time
            self.assertEqual(push.call_args.kwargs['token'], token)
            self.assertIn(f'HTTP {code}', err)
            self.assertIn('3 spans not sent', err)
            self.assertIn(fix, err)
            self.assertNotIn(token, out + err)
            with open(spool, encoding='utf-8') as f:
                self.assertEqual(len(f.readlines()), 3)  # the spool keeps everything

    def test_hyprland_sensor_keeps_retrying_when_the_gateway_is_down(self) -> None:
        url = 'http://win:8765/v1/sensors/spans'

        def failing_once(exc: Exception) -> tuple[mock.Mock, list[int]]:
            sizes: list[int] = []  # the sensor reuses its list of unsent spans, so count them at call time

            def push(_url: str, spans: list[dict], **_kw: object) -> dict:
                sizes.append(len(spans))
                if len(sizes) == 1:
                    raise exc
                return {}

            return mock.Mock(side_effect=push), sizes

        for exc in (urllib.error.HTTPError(url, 503, 'unavailable', {}, None), urllib.error.URLError('refused')):
            push, sizes = failing_once(exc)
            rc, out, err, _ = self._run_sensor_main(['--push-url', url], push, {'REENG_MCP_TOKEN': 'env-sensor-token'})
            self.assertEqual(rc, 0, exc)
            self.assertEqual(json.loads(out)['spans_emitted'], 3)
            self.assertEqual(sizes, [1, 2, 1])  # the failed span went out with the next batch
            self.assertIn('1 spans waiting', err)
            self.assertNotIn('env-sensor-token', out + err)

        # While the gateway stays down, the oldest spans beyond MAX_UNSENT_SPANS are dropped
        self.assertEqual(hypr_sns.MAX_UNSENT_SPANS, 5_000)
        sizes: list[int] = []

        def always_down(_url: str, spans: list[dict], **_kw: object) -> dict:
            sizes.append(len(spans))
            raise urllib.error.HTTPError(url, 503, 'unavailable', {}, None)

        with mock.patch.object(hypr_sns, 'MAX_UNSENT_SPANS', 1):
            rc, _, _, _ = self._run_sensor_main(['--push-url', url], mock.Mock(side_effect=always_down),
                                                {'REENG_MCP_TOKEN': 'env-sensor-token'})
        self.assertEqual(rc, 0)
        self.assertEqual(sizes, [1, 2, 2])

    def test_hyprland_sensor_compression_privacy_and_gateway_push(self) -> None:
        t0 = 1796620000000
        col = hypr_sns.HyprlandSpanCollector(device_id='omarchy')

        # VSCode (10 s), an Alt-Tab flash (1.2 s: dropped), a WeChat chat (title generalized), 1Password (redacted)
        spans: list[dict] = []
        spans.extend(col.on_focus_change('code', 'reeng /home/someuser/secret/config.py alice@example.com', ts_ms=t0))
        # Homogeneous coalesce
        spans.extend(
            col.on_focus_change('code', 'reeng /home/someuser/secret/config.py alice@example.com', ts_ms=t0 + 4_000)
        )
        # Short 1.2s Alt-Tab flash on terminal -> dropped
        spans.extend(col.on_focus_change('Alacritty', 'zsh', ts_ms=t0 + 10_000))
        spans.extend(col.on_focus_change('WeChat', '与张三的私密群聊', ts_ms=t0 + 11_200))
        spans.extend(col.on_focus_change('1password', '1Password Vault - Bank', ts_ms=t0 + 25_000))
        spans.extend(col.on_focus_change('chromium', '深入理解SQLite - 哔哩哔哩 Bilibili', ts_ms=t0 + 35_000))

        # Layer 3 alive_special track: meeting stays alive in background even while focused on VSCode
        spans.extend(col.on_clients_snapshot([
            {'class': 'code', 'title': 'reeng'},
            {'class': 'chromium', 'title': '产品评审 - 腾讯会议'},
            {'class': '1password', 'title': '1Password'},
        ], ts_ms=t0 + 15_000))
        spans.extend(col.on_clients_snapshot([
            {'class': 'code', 'title': 'reeng'},
            {'class': 'chromium', 'title': '产品评审 - 腾讯会议'},
        ], ts_ms=t0 + 40_000))
        spans.extend(col.flush(ts_ms=t0 + 50_000))

        # Alacritty 1.2s flash was debounced out
        self.assertFalse(any(s['app_name'] == 'Alacritty' for s in spans))
        # Path & email stripped from VSCode title
        code_sp = next(s for s in spans if s['app_name'] == 'code')
        self.assertNotIn('/home/someuser', code_sp['window_title'])
        self.assertNotIn('alice@example.com', code_sp['window_title'])
        # WeChat private chat title generalized (no contact name leaked)
        wc_sp = next(s for s in spans if s['app_name'] == 'WeChat')
        self.assertEqual(wc_sp['window_title'], 'WeChat (chat)')
        self.assertNotIn('张三', wc_sp['window_title'])
        # 1Password redacted
        pw_sp = next(s for s in spans if s['app_name'] == '1password')
        self.assertEqual(pw_sp['redacted'], 1)
        self.assertEqual(pw_sp['window_title'], '[redacted_auth]')
        # Bilibili inferred as media_ent / bilibili.com
        bili_sp = next(s for s in spans if s['domain'] == 'bilibili.com')
        self.assertEqual(bili_sp['category'], 'media_ent')
        # Alive meeting track captured independently
        alive_sp = next(s for s in spans if s['span_kind'] == 'alive_special')
        self.assertEqual(alive_sp['category'], 'meeting_active')
        self.assertEqual(alive_sp['domain'], 'meeting.tencent.com')

        # Push over HTTP to ReEngRealtimeServer: RO rejects 403; RW accepts 200 & indexes into DB + FTS
        token = 'sensor-test-token'
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        direct.addheaders.append(('Authorization', f'Bearer {token}'))
        srv_ro = rt_api.ReEngRealtimeServer(
            ('127.0.0.1', 0), db_path=self.db_path, allow_write=False, auth_token=token
        )
        ro_port = srv_ro.server_address[1]
        th_ro = threading.Thread(target=srv_ro.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th_ro.start()
        try:
            ro_req = urllib.request.Request(
                f'http://127.0.0.1:{ro_port}/v1/sensors/spans',
                data=json.dumps({'device_id': 'omarchy', 'spans': spans}).encode('utf-8'),
                method='POST',
                headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                direct.open(ro_req, timeout=5)
            self.assertEqual(ctx_err.exception.code, 403)
            ctx_err.exception.close()
        finally:
            srv_ro.shutdown()
            srv_ro.server_close()

        srv = rt_api.ReEngRealtimeServer(('127.0.0.1', 0), db_path=self.db_path, allow_write=True, auth_token=token)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        th.start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                hypr_sns.push_spans_http(f'http://127.0.0.1:{port}/v1/sensors/spans', spans, token='wrong-token')
            self.assertEqual(ctx_err.exception.code, 401)
            ctx_err.exception.close()
            push_res = hypr_sns.push_spans_http(
                f'http://127.0.0.1:{port}/v1/sensors/spans',
                spans,
                token=token,
                device_id='omarchy',
            )
            self.assertTrue(push_res['ok'])
            self.assertEqual(push_res['l1_written'], len(spans))
            self.assertGreaterEqual(push_res['l0_written'], 3)
            self.assertEqual(push_res['redacted'], 1)

            # Check GET /v1/vault/parity & /v1/recompute/runs
            with direct.open(f'http://127.0.0.1:{port}/v1/vault/parity', timeout=5) as r2:
                par = json.loads(r2.read().decode('utf-8'))
            self.assertTrue(par['ok'])
            self.assertIn('overall_sha256', par['parity'])

            with direct.open(f'http://127.0.0.1:{port}/v1/recompute/runs', timeout=5) as r3:
                rr = json.loads(r3.read().decode('utf-8'))
            self.assertTrue(rr['ok'])
        finally:
            srv.shutdown()
            srv.server_close()

        # Verify Omarchy spans searchable in reeng.db and redacted 1Password excluded from FTS
        con = rq.open_ro(self.db_path)
        try:
            hits_bili = rq.query_search(con, '哔哩哔哩', scope='screen')
            self.assertGreaterEqual(hits_bili['count'], 1)
            hits_secret = rq.query_search(con, 'Bank', scope='screen')
            self.assertEqual(hits_secret['count'], 0)
        finally:
            con.close()

    def test_recorder_and_watch_edge_sensors_dedup_and_context(self) -> None:
        self.assertIsNotNone(edge_sns.parse_filename_timestamp_ms('REC_2026-12-08_14-30-15.m4a'))
        self.assertIsNotNone(edge_sns.parse_filename_timestamp_ms('20261208_091500_plaud.wav'))

        rec_dir = os.path.join(self.tmp.name, 'usb_recorder')
        os.makedirs(rec_dir, exist_ok=True)
        rec_file = os.path.join(rec_dir, '20261208_143015_client_visit.wav')
        with open(rec_file, 'wb') as f:
            f.write(b'fake-recorder-audio-bytes-001')

        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA foreign_keys = ON')
        ingested_refs: list[str] = []
        placed: dict[str, dict] = {}

        def fake_ingest(db_con, path, device_id, adapter, source_ref, **kwargs):
            ingested_refs.append(source_ref)
            placed[os.path.basename(path)] = {k: kwargs.get(k) for k in ('hint', 'upload_utc_ms')}
            t = 1796711415000
            sha = svault._sha256_file(path)
            bid = f'bat_{len(ingested_refs)}_{sha[:6]}'
            db_con.execute(
                "INSERT INTO ingest_batches VALUES (?, ?, ?, ?, ?, ?, 0, 'ready', '{}', ?, NULL)",
                (bid, adapter, device_id, t, t, t + 5000, source_ref),
            )
            db_con.execute(
                'INSERT INTO media VALUES (?, ?, ?, ?, ?, NULL, ?, 5000, ?, ?, ?, ?, 1000, ?)',
                (
                    f'med_{sha[:10]}', bid, device_id, path, sha, os.path.getsize(path), kwargs.get('title'), t,
                    'filename_ts', t, t,
                ),
            )
            db_con.commit()
            return {'ok': True, 'source_ref': source_ref}

        try:
            untimed = os.path.join(rec_dir, 'memo.wav')
            with open(untimed, 'wb') as f:
                f.write(b'fake-recorder-audio-bytes-003')
            os.utime(untimed, (1796711000, 1796711000))
            r1 = edge_sns.import_recorder_dir(
                con, rec_dir, device_id='plaud_1', clock_offset_ms=5000, ingest_fn=fake_ingest,
            )
            self.assertTrue(r1['ok'])
            self.assertEqual(r1['imported_count'], 2)
            self.assertEqual(r1['skipped_count'], 0)
            # The file name holds the start on the recorder's clock (5 s fast here); an mtime is the end
            start_ms = edge_sns.parse_filename_timestamp_ms(rec_file)
            self.assertEqual(
                placed['20261208_143015_client_visit.wav'], {'hint': f'@{start_ms - 5000}', 'upload_utc_ms': None}
            )
            self.assertEqual(placed['memo.wav'], {'hint': None, 'upload_utc_ms': 1796711000_000})

            # Second scan deduplicates 100%
            r2 = edge_sns.import_recorder_dir(con, rec_dir, device_id='plaud_1', ingest_fn=fake_ingest)
            self.assertEqual(r2['imported_count'], 0)
            self.assertEqual(r2['skipped_count'], 2)

            # A limit is about new recordings: those already here do not use it up
            for name in ('note_a.wav', 'note_b.wav'):
                with open(os.path.join(rec_dir, name), 'wb') as f:
                    f.write(name.encode())
            r3 = edge_sns.import_recorder_dir(con, rec_dir, device_id='plaud_1', limit=1, ingest_fn=fake_ingest)
            self.assertEqual([i['file'] for i in r3['imported']], ['note_a.wav'])

            # Smartwatch bundle: voice memo + wearable context span
            w_dir = os.path.join(self.tmp.name, 'watch_drop')
            os.makedirs(w_dir, exist_ok=True)
            w_audio = os.path.join(w_dir, 'quick_memo.m4a')
            with open(w_audio, 'wb') as f:
                f.write(b'fake-watch-audio-bytes-002')
            w_man = os.path.join(w_dir, 'watch_bundle.json')
            with open(w_man, 'w', encoding='utf-8') as f:
                json.dump(
                    {
                        'device_id': 'apple_watch',
                        'device_label': 'Apple Watch Ultra',
                        'clock_offset_ms': -80,
                        'memos': [{
                            'path': 'quick_memo.m4a', 'ref': 'watch:memo:1', 'recorded_at_ms': 1796720000000,
                            'title': '通勤灵感',
                        }],
                        'context_spans': [{
                            'start_ms': 1796719500000, 'end_ms': 1796721000000, 'activity': 'commute',
                            'note': '地铁通勤口述记录',
                        }],
                    },
                    f, ensure_ascii=False,
                )
            w1 = edge_sns.import_watch_bundle(con, w_man, ingest_fn=fake_ingest)
            self.assertTrue(w1['ok'])
            self.assertEqual(w1['memos_imported_count'], 1)
            self.assertEqual(w1['context_spans_written'], 1)
            self.assertEqual(placed['quick_memo.m4a'], {'hint': '@1796720000080', 'upload_utc_ms': None})
            w2 = edge_sns.import_watch_bundle(con, w_man, ingest_fn=fake_ingest)
            self.assertEqual(w2['memos_imported_count'], 0)
            self.assertEqual(w2['memos_skipped_count'], 1)

            # Wearable context is searchable via CJK FTS5
            hits = rq.query_search(con, '地铁通勤', scope='screen')
            self.assertGreaterEqual(hits['count'], 1)
        finally:
            con.close()

    # --- 3. Multimodal Model Hot-Swap Recomputation & Lossless Rollback ---

    def test_recompute_rollback_restores_an_extraction_of_the_other_mode(self) -> None:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            sid = self.seed['scene_id']
            idle_dir = os.path.join(self.tmp.name, 'sp_idle_mode')
            os.makedirs(idle_dir)

            def active() -> list[tuple]:
                return [tuple(r) for r in con.execute(
                    'SELECT extraction_mode, l2_cache_key FROM l2_extractions WHERE scene_id = ? AND is_active = 1',
                    (sid,),
                )]

            # Extracted as commented media, then retyped to a meeting before any new extraction
            con.execute("UPDATE l2_extractions SET extraction_mode = 'commentary_only' WHERE scene_id = ?", (sid,))
            con.commit()
            before = active()
            run = sem_recompute.execute_recompute(
                con, profile_name='mode_swap', profile_overrides={'llm_model': 'qwen3-32b-local'}, layers=['l2'],
                llm_client=_FakeHotSwapLLM('qwen3-32b-local', 'Qwen3新版', '周四发报价单'), pending_dir=idle_dir,
            )
            self.assertEqual(run['stats']['l2_recomputed'], 1)
            self.assertEqual([m for m, _ in active()], ['default'])
            sem_recompute.rollback_recompute(con, run['run_id'])
            self.assertEqual(active(), before)
        finally:
            con.close()

    def test_model_hotswap_recompute_preserves_overrides_and_rollbacks_cleanly(self) -> None:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA foreign_keys = ON')
        try:
            before_parity = svault.compute_db_parity(con)

            # Plan hot-swap from inkling-2-mini -> qwen3-32b-local
            plan = sem_recompute.plan_recompute(
                con,
                profile_name='qwen3_upgrade',
                profile_overrides={'llm_model': 'qwen3-32b-local', 'ocr_engine': 'rapidocr_ppocrv6'},
                layers=['ocr', 'l2', 'l3', 'twin', 'fts'],
            )
            self.assertTrue(plan['ok'])
            self.assertEqual(plan['counts']['l2_scenes'], 1)
            self.assertEqual(plan['counts']['ocr_spans'], 1)
            self.assertIn('model_changed:inkling-2-mini->qwen3-32b-local', plan['targets']['l2_scenes'][0]['reason'])

            # A plan may count screens to read again, but a run must not claim to have done it
            with self.assertRaisesRegex(ValueError, 'ocr'):
                sem_recompute.execute_recompute(con, layers=['ocr', 'l3'], allow_llm=False)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM recompute_runs').fetchone()[0], 0)

            # screen-source pending ASR deferral guard (pending >= 4 defers LLM work)
            busy_dir = os.path.join(self.tmp.name, 'sp_busy')
            os.makedirs(busy_dir, exist_ok=True)
            for i in range(4):
                open(os.path.join(busy_dir, f'p{i}.mp4'), 'wb').close()
            fake_v2 = _FakeHotSwapLLM('qwen3-32b-local', 'Qwen3新版', '周四下午提前发出最终版季度报价单')
            defer_res = sem_recompute.execute_recompute(
                con,
                profile_name='qwen3_busy_test',
                profile_overrides={'llm_model': 'qwen3-32b-local'},
                layers=['l2'],
                llm_client=fake_v2,
                pending_dir=busy_dir,
            )
            self.assertEqual(defer_res['status'], 'partial')
            self.assertEqual(defer_res['stats']['l2_deferred_asr_busy'], 1)
            self.assertEqual(fake_v2.calls, 0)

            # Execute hot-swap with idle pending dir
            idle_dir = os.path.join(self.tmp.name, 'sp_idle')
            os.makedirs(idle_dir, exist_ok=True)
            run_res = sem_recompute.execute_recompute(
                con,
                profile_name='qwen3_upgrade',
                profile_overrides={'llm_model': 'qwen3-32b-local', 'llm_backend_tag': 'vllm-hot-swap'},
                layers=['l2', 'l3', 'twin', 'fts'],
                llm_client=fake_v2,
                pending_dir=idle_dir,
            )
            self.assertTrue(run_res['ok'])
            self.assertEqual(run_res['status'], 'completed')
            self.assertEqual(run_res['stats']['l2_recomputed'], 1)
            self.assertEqual(fake_v2.calls, 1)

            # New model is active; old inkling-2-mini extraction kept inactive (is_active=0)
            l2_rows = con.execute(
                'SELECT l2_cache_key, model_id, is_active FROM l2_extractions WHERE scene_id=? ORDER BY is_active DESC',
                (self.seed['scene_id'],),
            ).fetchall()
            self.assertEqual(len(l2_rows), 2)
            self.assertEqual(l2_rows[0]['model_id'], 'qwen3-32b-local')
            self.assertEqual(l2_rows[0]['is_active'], 1)
            self.assertEqual(l2_rows[1]['model_id'], 'inkling-2-mini')
            self.assertEqual(l2_rows[1]['is_active'], 0)

            # User overrides, speakers, and tombstones 100% preserved
            self.assertEqual(con.execute('SELECT COUNT(*) FROM user_overrides').fetchone()[0], 1)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM speaker_aliases').fetchone()[0], 2)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM tombstones').fetchone()[0], 1)

            # Lossless 1-click rollback restores exact prior active L2 & L3 state
            rb = sem_recompute.rollback_recompute(con, run_res['run_id'])
            self.assertTrue(rb['ok'])
            self.assertEqual(rb['status'], 'rolled_back')
            self.assertEqual(rb['restored_l2'], 1)
            self.assertEqual(rb['deactivated_l2'], 1)

            act_after = con.execute(
                'SELECT model_id, l2_cache_key FROM l2_extractions WHERE scene_id=? AND is_active=1',
                (self.seed['scene_id'],),
            ).fetchone()
            self.assertEqual(act_after['model_id'], 'inkling-2-mini')
            self.assertEqual(act_after['l2_cache_key'], self.seed['l2_ck_v1'])

            after_parity = svault.compute_db_parity(con)
            self.assertEqual(
                after_parity['domains']['memory_graph']['sha256'],
                before_parity['domains']['memory_graph']['sha256'],
            )
            self.assertEqual(
                after_parity['domains']['user_overrides']['sha256'],
                before_parity['domains']['user_overrides']['sha256'],
            )

            # Force L3 re-distill on existing l2_cache_key updates l3_distill_runs & reinforces facts;
            # rollback must still restore bit-identical memory_graph SHA-256!
            force_l3_run = sem_recompute.execute_recompute(
                con,
                profile_name='force_l3_check',
                layers=['l3', 'twin', 'fts'],
                force=True,
                allow_llm=False,
            )
            self.assertTrue(force_l3_run['ok'])
            rb_l3 = sem_recompute.rollback_recompute(con, force_l3_run['run_id'])
            self.assertTrue(rb_l3['ok'])
            self.assertEqual(
                svault.compute_db_parity(con)['domains']['memory_graph']['sha256'],
                before_parity['domains']['memory_graph']['sha256'],
            )

            # L1 rule-version bump recompute preserves user_overrides & speakers
            l1_plan = sem_recompute.plan_recompute(
                con,
                profile_name='l1_v2_bump',
                profile_overrides={'l1_rule_ver': 'l1_rules_v2.0'},
                layers=['l1', 'fts'],
            )
            self.assertEqual(l1_plan['counts']['l1_dates'], 1)
            l1_run = sem_recompute.execute_recompute(
                con,
                profile_name='l1_v2_bump',
                profile_overrides={'l1_rule_ver': 'l1_rules_v2.0'},
                layers=['l1', 'fts'],
                allow_llm=False,
            )
            self.assertTrue(l1_run['ok'])
            self.assertEqual(l1_run['stats']['l1_dates_processed'], 1)
            # What those rules just produced is not stale for them, and is for any other version
            done = sem_recompute.plan_recompute(
                con, profile_overrides={'l1_rule_ver': 'l1_rules_v2.0'}, layers=['l1'],
            )
            self.assertEqual(done['counts']['l1_dates'], 0)
            self.assertEqual(sem_recompute.plan_recompute(con, layers=['l1'])['counts']['l1_dates'], 1)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM user_overrides').fetchone()[0], 1)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM tombstones').fetchone()[0], 1)
        finally:
            con.close()

    # --- 4. MCP v0.4.0 & CLI End-to-End ---

    def test_mcp_v04_vault_and_recompute_tools_and_cli(self) -> None:
        rw = ReEngMCPServer(self.db_path, allow_write=True)
        vault_out = os.path.join(self.tmp.name, 'mcp_vault')

        def call(srv, tool, args):
            resp = srv.handle_message(
                {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': tool, 'arguments': args}}
            )
            self.assertFalse(resp['result']['isError'], msg=resp['result'])
            return json.loads(resp['result']['content'][0]['text'])

        exp = call(rw, 'reeng_vault_export', {'out_dir': vault_out})
        self.assertTrue(exp['ok'])

        ro = ReEngMCPServer(self.db_path, allow_write=False)
        ver = call(ro, 'reeng_vault_verify', {'vault_dir': vault_out, 'compare_current_db': True})
        self.assertTrue(ver['ok'])
        self.assertEqual(ver['parity']['parity_pct'], 100.0)

        plan = call(ro, 'reeng_recompute_plan', {'llm_model': 'qwen3-next'})
        self.assertTrue(plan['ok'])
        self.assertEqual(plan['counts']['l2_scenes'], 1)

        runs = call(ro, 'reeng_recompute_runs', {'limit': 5})
        self.assertTrue(runs['ok'])

        # CLI vault verify & restore end-to-end via subprocess
        env = dict(os.environ)
        env['REENG_DATA'] = self.tmp.name
        cli_db = os.path.join(self.tmp.name, 'cli_restored.db')
        proc = subprocess.run(
            [
                sys.executable, os.path.join(_CORE, 'ingest', 'reeng_ingest.py'), 'vault', 'restore', vault_out,
                '--target-db', cli_db,
            ],
            env=env, capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        cli_res = json.loads(proc.stdout)
        self.assertTrue(cli_res['ok'])
        self.assertEqual(cli_res['parity']['parity_pct'], 100.0)

        # Remote resanitize=False bypass attempt must still redact password managers
        con_rw = sqlite3.connect(self.db_path)
        con_rw.row_factory = sqlite3.Row
        try:
            bypass_res = hypr_sns.ingest_sensor_spans(
                con_rw,
                [{
                    'span_id': 'sp_bypass_test',
                    'start_ms': self.seed['t0'] + 90_000,
                    'end_ms': self.seed['t0'] + 95_000,
                    'app_name': '1password',
                    'window_title': 'My Master Password',
                    'resanitize': False,
                }],
                source_adapter='custom_remote',
            )
            self.assertEqual(bypass_res['redacted'], 1)
            row = con_rw.execute(
                "SELECT window_title, redacted FROM l1_screen_spans WHERE span_id='sp_bypass_test'"
            ).fetchone()
            self.assertEqual(row['redacted'], 1)
            self.assertEqual(row['window_title'], '[redacted_auth]')

            # A span sent again as redacted takes back the text it brought the first time
            span = {'span_id': 'sp_note', 'start_ms': self.seed['t0'], 'app_name': 'watch', 'text_clean': '体检报告'}
            for redacted, text in ((False, '体检报告'), (True, '')):
                hypr_sns.ingest_sensor_spans(con_rw, [{**span, 'redacted': redacted}], source_adapter='custom_remote')
                kept = con_rw.execute(
                    "SELECT text_raw, text_clean FROM l0_screen_spans WHERE span_id = 'sp_note'"
                ).fetchone()
                self.assertEqual(tuple(kept), (text, text))
        finally:
            con_rw.close()

        # Partial --since export + cold restore preserves FK integrity
        since_vault = os.path.join(self.tmp.name, 'vault_since')
        sexp = svault.export_vault(self.db_path, since_vault, since_iso='2026-12-07T00:00:00Z')
        self.assertTrue(sexp['ok'])
        since_db = os.path.join(self.tmp.name, 'since_restored.db')
        sres = svault.restore_vault(since_vault, since_db)
        self.assertTrue(sres['ok'])

    def test_legacy_recall_vault_and_env_compat(self) -> None:
        import gzip
        import hashlib
        import hmac
        import struct

        # 1. Legacy RECV1 encrypted blob remains decryptable
        salt = b'0123456789abcdef'
        nonce = b'abcdef012345'
        iters = 20_000
        enc_key, mac_key = svault._derive_keys('legacy-pass', salt, iters)
        header = svault._LEGACY_ENC_MAGIC_STDLIB + struct.pack('>I', iters) + salt + nonce
        plain = b'legacy-audio-payload-bytes'
        ct = svault._sha256_ctr_xor(plain, enc_key, nonce)
        tag = hmac.new(mac_key, header + ct, hashlib.sha256).digest()
        self.assertEqual(svault.decrypt_media_bytes(header + ct + tag, 'legacy-pass'), plain)

        # 2. Legacy recall.vault.v1 manifest & __recall_table_schema__ jsonl.gz still verify and restore
        vdir = os.path.join(self.tmp.name, 'legacy_vault')
        svault.export_vault(self.db_path, vdir, table_format='jsonl.gz')
        manifest_path = os.path.join(vdir, svault.MANIFEST_FILENAME)
        with open(manifest_path, encoding='utf-8') as f:
            manifest = json.load(f)
        manifest['vault_version'] = 'recall.vault.v1'
        pdir = os.path.join(vdir, svault.PARQUET_DIRNAME)
        for fn in os.listdir(pdir):
            if fn.endswith('.jsonl.gz'):
                fpath = os.path.join(pdir, fn)
                with gzip.open(fpath, 'rb') as gz:
                    raw = gz.read().replace(b'__reeng_table_schema__', b'__recall_table_schema__', 1)
                with open(fpath, 'wb') as rf, gzip.GzipFile(filename='', mode='wb', fileobj=rf, mtime=0) as gz:
                    gz.write(raw)
                rel = f'{svault.PARQUET_DIRNAME}/{fn}'
                manifest['file_hashes'][rel] = svault._sha256_file(fpath)
        with open(manifest_path, 'w', encoding='utf-8') as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        ver = svault.verify_vault(vdir, db_path=self.db_path)
        self.assertTrue(ver['ok'], msg=ver)
        legacy_restored = os.path.join(self.tmp.name, 'legacy_restored.db')
        res = svault.restore_vault(vdir, legacy_restored)
        self.assertTrue(res['ok'], msg=res)
        self.assertEqual(res['parity']['parity_pct'], 100.0)

        # 3. Env var & DB path fallbacks (RECALL_DATA / recall.db / RECALL_MCP_TOKEN)
        leg_dir = os.path.join(self.tmp.name, 'legacy_root')
        os.makedirs(leg_dir, exist_ok=True)
        leg_db = os.path.join(leg_dir, 'recall.db')
        open(leg_db, 'wb').close()
        with mock.patch.dict(os.environ, {'RECALL_DATA': leg_dir, 'RECALL_MCP_TOKEN': 'tok-leg'}, clear=False):
            os.environ.pop('REENG_DATA', None)
            os.environ.pop('REENG_MCP_TOKEN', None)
            self.assertEqual(rq.resolve_data_root(), leg_dir)
            self.assertEqual(rq.resolve_db_path(leg_dir), leg_db)
            self.assertEqual(rt_api.load_auth_token(), 'tok-leg')


if __name__ == '__main__':
    unittest.main()
