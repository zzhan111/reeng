"""Tests for the L3 memory graph, speaker claims, minutes, briefings and the vocabulary loop."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.abspath(os.path.join(_HERE, '..'))
_INGEST = os.path.join(_CORE, 'ingest')
for _p in (_CORE, _INGEST):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_ingest as ri
from gateway import context_block
from gateway.reeng_mcp import ReEngMCPServer

from semantic import collaboration as collab
from semantic import l2_engine as l2
from semantic import l3_engine as l3
from semantic import recompute as sem_recompute
from semantic import schema as sem_schema
from semantic import semantic_db as sdb
from semantic import semantic_query as sq
from semantic import speaker_claim as spk_claim

T0 = 1796601600_000  # 2026-12-07T00:00:00Z


def _seed_scene_with_l2(
    con: sqlite3.Connection,
    scene_id: str,
    start_ms: int,
    *,
    scene_type: str = 'meeting',
    primary_date: str = '2026-12-07',
    title: str = '同步会',
    topics: list[str] | None = None,
    decisions: list[dict] | None = None,
    commitments: list[dict] | None = None,
    action_items: list[dict] | None = None,
    open_questions: list[dict] | None = None,
    entities: list[dict] | None = None,
    participants: list[dict] | None = None,
    summary_bullets: list[dict] | None = None,
    utterances: list[tuple[str, str, str, str, int, int, str]] | None = None,
    privacy_class: str = 'L2_private_structured',
    notice_status: str = 'disclosed_verbal',
    local_private_lock: bool = False,
) -> None:
    end_ms = start_ms + 300_000
    gov = {
        'policy_profile': 'personal',
        'privacy_class': privacy_class,
        'local_private_lock': local_private_lock,
        'consent': {'notice_status': notice_status, 'capture_context': 'personal_local', 'updated_at_ms': start_ms},
        'retention': {'policy_id': 'personal_default', 'tombstone_state': 'active'},
    }
    con.execute(
        'INSERT INTO l1_scenes '
        '(scene_id, primary_date, start_ms, end_ms, speech_ms, spans_midnight, lifecycle, tx_state, '
        'scene_type, scene_type_confidence, media_subtype, media_ingest_path, has_user_commentary, '
        'primary_device_id, tracks_json, sub_windows_json, meta_json, governance_json, '
        'l1_cache_key, l1_content_hash, l1_rule_ver, l1_degraded_no_llm, split_from_scene_id, updated_at_ms) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            scene_id, primary_date, start_ms, end_ms, 120_000, 0, 'sealed', 'complete',
            scene_type, 0.9, None, None, 0, 'win', '[]', '[]', '{}', json.dumps(gov, ensure_ascii=False),
            f'ck_{scene_id}', f'ch_{scene_id}', 'l1_rules_v1.0', 0, None, start_ms,
        ),
    )
    con.execute(
        "INSERT OR IGNORE INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, status) "
        "VALUES (?, 'desktop_win', 'win', ?, 'ready')",
        (f'bat_{scene_id}', start_ms),
    )
    for idx, u in enumerate(utterances or []):
        uid, ch, raw_spk, spk_ref, u_s, u_e, txt = u
        con.execute(
            'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, '
            'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, '
            'updated_at_ms) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                uid, 'desktop_win', 'win', f'bat_{scene_id}', ch, u_s, u_e, 'exact', txt, txt, raw_spk, spk_ref,
                0.88, u_e,
            ),
        )
        con.execute(
            'INSERT INTO l1_scene_utterances VALUES (?,?,?,?,?,?)',
            (scene_id, idx, uid, 'primary', spk_ref, 0),
        )

    payload = {
        'schema_version': 'l2.v1',
        'scene_id': scene_id,
        'l2_cache_key': f'l2ck_{scene_id}',
        'extraction_mode': 'default',
        'extraction_status': 'ok',
        'generated_at_ms': start_ms + 1000,
        'title': title,
        'topics': topics or ['架构评审'],
        'summary_bullets': summary_bullets or [],
        'participants': participants or [],
        'decisions': decisions or [],
        'commitments': commitments or [],
        'action_items': action_items or [],
        'open_questions': open_questions or [],
        'commentary_notes': [],
        'entities': entities or [],
        'governance': gov,
        'l3_handoff': {
            'exportable': privacy_class == 'L2_shareable_derivative', 'blocked_reasons': [],
            'derivative_ready': privacy_class == 'L2_shareable_derivative',
        },
    }
    pj = json.dumps(payload, ensure_ascii=False)
    con.execute(
        'INSERT INTO l2_extractions VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (
            scene_id, f'l2ck_{scene_id}', 'default', 'ok', 1, 'inkling-2-mini', 'l2_v1', l2.POLICY_VERSION, pj,
            1 if privacy_class == 'L2_shareable_derivative' else 0, start_ms + 1000,
        ),
    )
    sem_schema.upsert_l2_fts(con, scene_id, f'l2ck_{scene_id}', 'default', pj, is_active=True)


class Phase2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_p2_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.con = sqlite3.connect(self.db_path)
        self.con.row_factory = sqlite3.Row
        ri.ensure_schema(self.con)
        self.con.execute("INSERT OR IGNORE INTO devices VALUES ('win', 'WIN', 'desktop', ?)", (T0,))
        self.con.execute("INSERT OR IGNORE INTO settings VALUES ('reference_clock', 'utc')")
        self.con.execute(
            "INSERT OR IGNORE INTO speaker_registry VALUES ('spk:self', '我', 'claimed', 1, 'confirmed', ?)", (T0,)
        )
        self.con.commit()

    def tearDown(self) -> None:
        self.con.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_schema_v1_to_v2_job_queue_migration(self) -> None:
        p_v1 = os.path.join(self.tmpdir, 'v1.db')
        c1 = sqlite3.connect(p_v1)
        c1.row_factory = sqlite3.Row
        c1.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        c1.execute(
            'CREATE TABLE l0_utterances (utterance_id TEXT PRIMARY KEY, start_ms INTEGER, end_ms INTEGER, text_clean '
            'TEXT, speaker_ref TEXT)'
        )
        c1.execute(
            "CREATE TABLE job_queue (job_id TEXT PRIMARY KEY, job_type TEXT NOT NULL CHECK (job_type IN "
            "('l1_window','l2_extract')), "
            "target_key TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 50, status TEXT NOT NULL, attempts INTEGER "
            "NOT NULL DEFAULT 0, "
            "not_before_ms INTEGER NOT NULL DEFAULT 0, last_error TEXT, created_at_ms INTEGER NOT NULL, updated_at_ms "
            "INTEGER NOT NULL)"
        )
        c1.execute(
            "INSERT INTO job_queue VALUES ('job_1', 'l1_window', '2026-12-07', 30, 'done', 0, 0, NULL, 1000, 1000)"
        )
        c1.commit()
        sem_schema.ensure_semantic_schema(c1)
        c1.commit()
        # Verify old row preserved and new job_types accepted
        old_cnt = c1.execute("SELECT COUNT(*) FROM job_queue WHERE job_id='job_1'").fetchone()[0]
        self.assertEqual(old_cnt, 1)
        c1.execute(
            "INSERT INTO job_queue VALUES ('job_2', 'l3_distill', 'scn_1', 65, 'queued', 0, 0, NULL, '{}', 1001, 1001)"
        )
        c1.execute(
            "INSERT INTO job_queue VALUES ('job_3', 'speaker_claim_sweep', 'all', 70, 'queued', 0, 0, NULL, '{}', "
            "1002, 1002)"
        )
        c1.execute("INSERT INTO memory_facts_fts(memory_facts_fts) VALUES('integrity-check')")
        c1.close()

    def test_l3_bitemporal_supersession_suite_10_scenarios(self) -> None:
        # Chronological scenes exercising 10 distinct version transitions (including quote-free check)
        _seed_scene_with_l2(
            self.con,
            'scn_t1',
            T0 + 100_000,
            topics=['ReEng开发'],
            entities=[
                {
                    'kind': 'project',
                    'canonical_name': 'ReEng项目',
                    'evidence_refs': [
                        {
                            'utterance_id': 'u_dummy',
                            'start_ms': T0,
                            'end_ms': T0 + 1000,
                            'quote_exact': '原文敏感报价',
                            'quote_hash': 'h1',
                        }
                    ],
                }
            ],
            decisions=[
                {
                    'item_id': 'd1',
                    'statement': 'ReEng上线排期定在本周五前完成',
                    'scope': '上线排期',
                    'decided_by': ['spk:self'],
                    'confidence': 0.88,
                    'evidence_refs': [
                        {
                            'utterance_id': 'u1',
                            'start_ms': T0,
                            'end_ms': T0 + 1000,
                            'quote_exact': '周五前上线',
                            'quote_hash': 'qh1',
                        }
                    ],
                },
                {
                    'item_id': 'd2',
                    'statement': '客户报价采用二档方案28万元',
                    'scope': '客户报价',
                    'decided_by': ['spk:self'],
                    'confidence': 0.88,
                },
                {
                    'item_id': 'd3',
                    'statement': 'OCR引擎先试用Windows原生接口',
                    'scope': 'OCR选型',
                    'decided_by': ['spk:self'],
                    'confidence': 0.85,
                },
                {
                    'item_id': 'd4',
                    'statement': '后端联调接口由赵六负责跟进',
                    'scope': '联调负责人',
                    'decided_by': ['spk:win:2'],
                    'confidence': 0.85,
                },
                {
                    'item_id': 'd5',
                    'statement': '保持每天18点自动同步备份',
                    'scope': '备份策略',
                    'decided_by': ['spk:self'],
                    'confidence': 0.86,
                },
            ],
            open_questions=[
                {
                    'item_id': 'q1',
                    'question': 'GPU显存紧张时是否允许RapidOCR跑CUDA',
                    'owner_ref': 'spk:self',
                    'confidence': 0.72,
                },
            ],
            commitments=[
                {
                    'item_id': 'c1',
                    'promisor': 'spk:self',
                    'promisee': 'spk:win:2',
                    'direction': 'i_owe',
                    'what': '周三前发合同初稿给钱总',
                    'due_iso': '2026-12-09',
                    'status': 'open',
                    'confidence': 0.9,
                },
            ],
            action_items=[
                {
                    'item_id': 'a1',
                    'title': '整理周五上线检查清单',
                    'owner_ref': 'spk:self',
                    'status': 'open',
                    'confidence': 0.85,
                },
            ],
        )
        # T2: one reinforcement, and one of each kind of supersession
        t2 = T0 + 20_000_000
        _seed_scene_with_l2(
            self.con,
            'scn_t2',
            t2,
            topics=['ReEng开发'],
            entities=[{'kind': 'project', 'canonical_name': 'ReEng项目'}],
            decisions=[
                {
                    'item_id': 'd1_b',
                    'statement': 'ReEng上线排期延期到下周三上午交付',
                    'scope': '上线排期',
                    'decided_by': ['spk:self'],
                    'confidence': 0.90,
                },
                {
                    'item_id': 'd2_b',
                    'statement': '客户报价调整为三档方案35万元',
                    'scope': '客户报价',
                    'decided_by': ['spk:self'],
                    'confidence': 0.90,
                },
                {
                    'item_id': 'd3_b',
                    'statement': 'OCR引擎改用RapidOCR纯CPU方案',
                    'scope': 'OCR选型',
                    'decided_by': ['spk:self'],
                    'confidence': 0.92,
                },
                {
                    'item_id': 'd4_b',
                    'statement': '后端联调接口改为张三负责跟进',
                    'scope': '联调负责人',
                    'decided_by': ['spk:win:2'],
                    'confidence': 0.88,
                },
                {
                    'item_id': 'd5_b',
                    'statement': '保持每天18点自动同步备份',
                    'scope': '备份策略',
                    'decided_by': ['spk:self'],
                    'confidence': 0.88,
                },
                {
                    'item_id': 'd6_res',
                    'statement': 'GPU显存紧张禁止CUDA，确定RapidOCR仅走CPU',
                    'scope': 'GPU显存紧张',
                    'decided_by': ['spk:self'],
                    'confidence': 0.93,
                },
            ],
            commitments=[
                {
                    'item_id': 'c1_b',
                    'promisor': 'spk:self',
                    'promisee': 'spk:win:2',
                    'direction': 'i_owe',
                    'what': '发合同初稿给钱总改到下周一前交付',
                    'due_iso': '2026-12-14',
                    'status': 'open',
                    'confidence': 0.91,
                },
            ],
        )
        # T3: Retraction / cancellation + procedural preference from 2 user overrides
        t3 = T0 + 40_000_000
        _seed_scene_with_l2(
            self.con,
            'scn_t3',
            t3,
            topics=['ReEng开发'],
            entities=[{'kind': 'project', 'canonical_name': 'ReEng项目'}],
            decisions=[
                {
                    'item_id': 'd2_c',
                    'statement': '不再执行客户报价三档方案，取消该活动报价',
                    'scope': '客户报价',
                    'decided_by': ['spk:self'],
                    'confidence': 0.94,
                },
            ],
        )
        # Two override_type overrides -> distills preference fact
        self.con.execute(
            "INSERT INTO user_overrides VALUES ('ov1', 'scn_t1', 'override_type', '{\"scene_type\":\"meeting\"}', "
            "'cli', ?, ?, NULL)",
            (t3 - 5000, t3 - 5000),
        )
        self.con.execute(
            "INSERT INTO user_overrides VALUES ('ov2', 'scn_t2', 'override_type', '{\"scene_type\":\"meeting\"}', "
            "'cli', ?, ?, NULL)",
            (t3 - 2000, t3 - 2000),
        )
        self.con.commit()

        # Mark a1 as done via review_l2_item override AFTER initial distill
        r1 = l3.distill_l3_memory(self.con, since_days=30, now_ms=t3 + 5000)
        self.assertTrue(r1['ok'])
        self.assertGreaterEqual(r1['facts_superseded'], 5)
        self.assertEqual(r1['questions_resolved'], 1)
        self.assertGreaterEqual(r1['facts_reinforced'], 1)
        self.assertEqual(r1['preferences_created'], 1)

        # Quote-free check: raw quote_exact NEVER present in memory_facts.evidence_json
        ev_rows = [r[0] for r in self.con.execute('SELECT evidence_json FROM memory_facts')]
        for ej in ev_rows:
            self.assertNotIn('quote_exact', ej)
            self.assertNotIn('周五前上线', ej)

        # Point-in-time as_of query: at T1+2000, active schedule should be 周五前; at T3+1000, active should be 下周三
        as_of_t1 = l3.query_memory_facts(self.con, query='上线排期', as_of_ms=T0 + 150_000)
        self.assertEqual(len(as_of_t1['facts']), 1)
        self.assertIn('周五前', as_of_t1['facts'][0]['object_value'])

        cur_sched = l3.query_memory_facts(self.con, query='上线排期', status='active')
        self.assertEqual(len(cur_sched['facts']), 1)
        self.assertIn('下周三', cur_sched['facts'][0]['object_value'])

        # Open question is marked resolved and linked with supports edge
        oq = self.con.execute("SELECT status, valid_to_ms FROM memory_facts WHERE fact_type='open_question'").fetchone()
        self.assertEqual(oq['status'], 'resolved')
        self.assertEqual(oq['valid_to_ms'], t2)
        sup_cnt = self.con.execute("SELECT COUNT(*) FROM memory_edges WHERE edge_type='supports'").fetchone()[0]
        self.assertGreaterEqual(sup_cnt, 1)

        # The project is linked to the scenes that mention it
        edges = self.con.execute("SELECT COUNT(*) FROM memory_edges WHERE dst_ref LIKE '%ReEng项目'").fetchone()[0]
        self.assertGreaterEqual(edges, 1)

        # Applying review_l2_item done on a1 closes its active action_item fact on incremental distill
        sdb.apply_user_override(
            self.con, op_type='review_l2_item', target_scene_id='scn_t1',
            payload={'item_id': 'a1', 'review_state': 'confirmed', 'status': 'done'},
        )
        l3.distill_l3_memory(self.con, since_days=30, force=True, now_ms=t3 + 9000)
        a1_fact = self.con.execute(
            "SELECT status FROM memory_facts WHERE source_scene_id='scn_t1' AND source_item_id='a1'"
        ).fetchone()
        self.assertEqual(a1_fact['status'], 'resolved')

        # Idempotent worker execution & FTS integrity
        r2 = l3.distill_l3_memory(self.con, since_days=30, now_ms=t3 + 10000)
        self.assertEqual(r2['scenes_distilled'], 0)
        self.assertEqual(r2['scenes_skipped_done'], 3)
        self.con.execute("INSERT INTO memory_facts_fts(memory_facts_fts) VALUES('integrity-check')")

    def _replace_active_l2(
        self, scene_id: str, cache_key: str, decisions: list[dict], open_questions: list[dict]
    ) -> None:
        """Simulate an L2 recompute (e.g. after a speaker relabel): new l2_cache_key, old extraction inactive."""
        old = json.loads(self.con.execute(
            'SELECT payload_json FROM l2_extractions WHERE scene_id = ? AND is_active = 1', (scene_id,),
        ).fetchone()[0])
        self.con.execute('UPDATE l2_extractions SET is_active = 0 WHERE scene_id = ?', (scene_id,))
        payload = {**old, 'l2_cache_key': cache_key, 'decisions': decisions, 'open_questions': open_questions}
        pj = json.dumps(payload, ensure_ascii=False)
        self.con.execute(
            'INSERT INTO l2_extractions VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            (scene_id, cache_key, 'default', 'ok', 1, 'inkling-2-mini', 'l2_v1', l2.POLICY_VERSION, pj, 0, T0),
        )
        sem_schema.upsert_l2_fts(self.con, scene_id, cache_key, 'default', pj, is_active=True)
        self.con.commit()

    def test_l3_trust_gating_and_same_scene_rerun_supersedes_stale_facts(self) -> None:
        unrev = {'display_tier': 'confirm', 'review_state': 'unreviewed', 'confidence': 0.68}
        dec_v1 = [
            {'item_id': 'dec_24', 'statement': '考核维度依然是8天的表，看是否完成', 'scope': '考核', **unrev},
            {
                'item_id': 'dec_01',
                'statement': '绩效方案按季度复盘',
                'scope': '绩效',
                'display_tier': 'auto',
                'review_state': 'unreviewed',
                'confidence': 0.88,
            },
        ]
        oq_v1 = [
            {'item_id': 'qst_47', 'question': '剩余10天是否完成18天整体工作标准？', **unrev},
            {
                'item_id': 'qst_09',
                'question': '低置信未决问题',
                'display_tier': 'suppressed',
                'review_state': 'unreviewed',
                'confidence': 0.4,
            },
        ]
        _seed_scene_with_l2(
            self.con, 'scn_perf', T0 + 100_000, topics=['绩效方案'], decisions=dec_v1, open_questions=oq_v1
        )
        self.con.commit()
        l3.distill_l3_memory(self.con, scene_ids=['scn_perf'], now_ms=T0 + 200_000)

        def active() -> dict[str, dict]:
            return {
                r['source_item_id']: {'object_value': r['object_value'], 'meta': json.loads(r['meta_json'])}
                for r in self.con.execute(
                    "SELECT * FROM memory_facts WHERE source_scene_id = 'scn_perf' AND status = 'active'"
                )
            }

        # Suppressed open questions never become facts; trust fields are recorded on the rest
        act = active()
        self.assertEqual(set(act), {'dec_24', 'dec_01', 'qst_47'})
        self.assertEqual(
            {k: act['dec_24']['meta'][k] for k in ('display_tier', 'review_state', 'confidence')},
            {'display_tier': 'confirm', 'review_state': 'unreviewed', 'confidence': 0.68},
        )
        q = {f['source_item_id']: f for f in l3.query_memory_facts(self.con, fact_type='decision')['facts']}
        self.assertEqual((q['dec_24']['trust'], q['dec_01']['trust']), ('unverified', 'auto'))

        # Rerun with a new l2_cache_key: dec_24 is reworded (dec_36), qst_47 disappears, dec_01 stays
        dec_v2 = [
            dec_v1[1],
            {'item_id': 'dec_36', 'statement': '考核维度依然是8天的表，即完没完成', 'scope': '考核', **unrev},
        ]
        self._replace_active_l2('scn_perf', 'l2ck_scn_perf_v2', dec_v2, [])
        keep_id = self.con.execute("SELECT fact_id FROM memory_facts WHERE source_item_id = 'dec_01'").fetchone()[0]
        r2 = l3.distill_l3_memory(self.con, scene_ids=['scn_perf'], now_ms=T0 + 300_000)
        self.assertEqual(r2['facts_superseded_rerun'], 2)
        act = active()
        self.assertEqual(set(act), {'dec_01', 'dec_36'})
        self.assertEqual(
            self.con.execute(
                "SELECT fact_id FROM memory_facts WHERE source_item_id = 'dec_01' AND status = 'active'"
            ).fetchone()[0],
            keep_id,
        )
        for item in ('dec_24', 'qst_47'):
            row = self.con.execute(
                'SELECT status, valid_to_ms, meta_json FROM memory_facts WHERE source_item_id = ?', (item,)
            ).fetchone()
            self.assertEqual((row['status'], row['valid_to_ms']), ('superseded', T0 + 300_000))
            self.assertEqual(json.loads(row['meta_json'])['superseded_by_l2_cache_key'], 'l2ck_scn_perf_v2')
        self.assertEqual(l3.query_memory_facts(self.con, query='8天的表')['count'], 1)

        # Same key again is a no-op; repeated forced reruns never pile up duplicate active facts
        self.assertEqual(
            l3.distill_l3_memory(self.con, scene_ids=['scn_perf'], now_ms=T0 + 310_000)['scenes_skipped_done'], 1
        )
        for k in range(2):
            l3.distill_l3_memory(self.con, scene_ids=['scn_perf'], force=True, now_ms=T0 + 320_000 + k)
        self.assertEqual(
            self.con.execute(
                "SELECT COUNT(*) FROM memory_facts WHERE source_scene_id = 'scn_perf' AND status = 'active'"
            ).fetchone()[0],
            2,
        )

        # An item superseded by an earlier rerun that comes back is distilled again
        self._replace_active_l2('scn_perf', 'l2ck_scn_perf_v3', dec_v1, [])
        l3.distill_l3_memory(self.con, scene_ids=['scn_perf'], now_ms=T0 + 400_000)
        self.assertEqual(set(active()), {'dec_24', 'dec_01'})
        self.con.execute("INSERT INTO memory_facts_fts(memory_facts_fts) VALUES('integrity-check')")

    def test_facts_carry_the_item_ids_of_l2_and_reviews_close_the_right_one(self) -> None:
        def owe(iid: str, what: str) -> dict:
            return {
                'item_id': iid,
                'promisor': 'spk:self',
                'direction': 'i_owe',
                'what': what,
                'status': 'open',
                'confidence': 0.9,
            }

        # L2 drops items it cannot ground, so its ids have gaps
        _seed_scene_with_l2(
            self.con, 'scn_ids', T0 + 100_000,
            commitments=[owe('cmt_02', '发合同'), owe('cmt_05', '约供应商')],
            open_questions=[{'item_id': 'qst_03', 'question': '谁来签字', 'confidence': 0.8}],
        )
        self.con.commit()
        l3.distill_l3_memory(self.con, scene_ids=['scn_ids'], now_ms=T0 + 200_000)

        def facts(status: str = 'active') -> dict[str, tuple[str, str]]:
            return {
                r['object_value']: (r['source_item_id'], r['fact_id'])
                for r in self.con.execute(
                    "SELECT * FROM memory_facts WHERE source_scene_id = 'scn_ids' AND status = ?", (status,)
                )
            }

        first = facts()
        self.assertEqual(
            {k: v[0] for k, v in first.items()}, {'发合同': 'cmt_02', '约供应商': 'cmt_05', '谁来签字': 'qst_03'}
        )

        # Facts of an older version carry positional ids: 约供应商 sits at cmt_02, the id of 发合同 today
        for iid, text in (('cmt_01', '发合同'), ('cmt_02', '约供应商'), ('oq_01', '谁来签字')):
            self.con.execute('UPDATE memory_facts SET source_item_id = ? WHERE object_value = ?', (iid, text))
        sdb.apply_user_override(
            self.con,
            op_type='review_l2_item',
            target_scene_id='scn_ids',
            payload={'item_id': 'cmt_02', 'status': 'done'},
        )
        self.con.execute("DELETE FROM l3_distill_runs WHERE scene_id = 'scn_ids'")
        self.con.commit()
        l3.distill_l3_memory(self.con, scene_ids=['scn_ids'], now_ms=T0 + 300_000)
        self.assertEqual(facts('resolved'), {'发合同': first['发合同']})
        # The other facts are the same rows, now under L2's ids: nothing was created or superseded
        self.assertEqual(facts(), {k: first[k] for k in ('约供应商', '谁来签字')})
        self.assertEqual(facts('superseded'), {})

    def test_facts_about_a_person_carry_their_ref_and_are_found_by_name(self) -> None:
        people = [
            {'speaker_ref': 'spk:person:laoda', 'display_name': '老大'},
            {'speaker_ref': 'spk:win:2', 'display_name': '说话人 2'},
        ]
        # An extraction of an older version: it kept the words of the model
        _seed_scene_with_l2(
            self.con,
            'scn_boss',
            T0 + 100_000,
            participants=people,
            decisions=[
                {
                    'item_id': 'dec_01',
                    'statement': '采用二档报价',
                    'scope': '报价',
                    'decided_by': ['老大'],
                    'confidence': 0.9,
                }
            ],
            commitments=[
                {
                    'item_id': 'cmt_01',
                    'promisor': '说话人2',
                    'direction': 'third_party',
                    'what': '发报价表',
                    'status': 'open',
                    'confidence': 0.9,
                }
            ],
        )
        sdb.rename_speaker(self.con, 'spk:person:laoda', '老大')
        l3.distill_l3_memory(self.con, scene_ids=['scn_boss'], now_ms=T0 + 200_000)

        def facts() -> dict[str, tuple[str, str]]:
            return {
                r['object_value']: (r['subject_ref'], r['fact_id'])
                for r in self.con.execute('SELECT * FROM memory_facts')
            }

        first = facts()
        self.assertEqual(
            {k: v[0] for k, v in first.items()}, {'采用二档报价': 'spk:person:laoda', '发报价表': 'spk:win:2'}
        )

        # Facts distilled by that version have the words as their subject: the next distill corrects them in place
        self.con.execute(
            "UPDATE memory_facts SET subject_ref = '老大', source_item_id = 'dec_07' WHERE fact_type = 'decision'"
        )
        self.con.execute("UPDATE l3_distill_runs SET distill_ver = 'l3.v1'")
        self.con.commit()
        res = l3.distill_l3_memory(self.con, scene_ids=['scn_boss'], now_ms=T0 + 300_000)
        self.assertEqual((res['facts_corrected'], res['facts_created'], res['facts_superseded']), (1, 0, 0))
        self.assertEqual(facts(), first)

        # A name finds the facts of its speaker, also after a rename
        def found(**kw: str) -> list[str]:
            return [f['object_value'] for f in l3.query_memory_facts(self.con, **kw)['facts']]

        self.assertEqual((found(query='老大'), found(subject='老大')), (['采用二档报价'], ['采用二档报价']))
        sdb.rename_speaker(self.con, 'spk:win:2', '贾宝玉')
        self.assertEqual((found(query='贾宝玉'), found(subject='贾宝玉')), (['发报价表'], ['发报价表']))
        self.assertEqual(found(query='说话人'), [])
        sem_schema.rebuild_facts_fts(self.con)
        self.assertEqual(found(query='贾宝玉'), ['发报价表'])

    def test_reports_and_exports_name_people_and_lead_with_the_summary(self) -> None:
        def owe(who: str, what: str, **kw: str) -> dict:
            return {'item_id': what, 'promisor': who, 'what': what, 'status': 'open', 'due_iso': '2026-12-01', **kw}

        _seed_scene_with_l2(
            self.con,
            'scn_who',
            T0,
            participants=[{'speaker_ref': 'spk:win:2', 'display_name': '说话人 2'}],
            decisions=[
                {'item_id': f'd{i}', 'statement': f'第{i}条决定按方案执行', 'confidence': 0.9} for i in range(60)
            ],
            commitments=[
                owe('说话人2', '发报价表', direction='third_party', promisee='维修方'),
                owe('spk:wincl:7', '寄样品', direction='owed_to_me'),
                owe('', '约时间', direction='third_party'),
            ],
        )
        l3.distill_l3_memory(self.con, scene_ids=['scn_who'], now_ms=T0 + 1000)
        want = ['说话人 2 → 维修方：发报价表', '电脑说话人 7 → 我：寄样品', '未指明 → 未指明：约时间']
        brief = collab.generate_pre_meeting_brief(self.con, now_ms=T0 + 2000)['markdown']
        radar = collab.generate_morning_radar(self.con, date='2026-12-09')['markdown']
        for line in want:
            self.assertIn(line, brief)
            self.assertIn(line, radar)
        minutes = collab.export_team_minutes(self.con, scene_ids=['scn_who'], allow_private_scenes=True)['markdown']
        self.assertIn('**说话人 2** → 维修方：发报价表', minutes)

        self.con.commit()
        # Too long for one page: the first one has the summary and what is open, not a list of facts
        srv = ReEngMCPServer(self.db_path, profile='cloud', max_result_bytes=8000)
        call = {'name': 'reeng_daily_report', 'arguments': {'mode': 'evening', 'date': '2026-12-07'}}
        res = srv.handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': call})
        page = json.loads(res['result']['content'][0]['text'])
        self.assertGreater(page['pagination']['total_pages'], 1)
        self.assertIn('会议与沟通进展', page['markdown'])
        self.assertEqual((len(page['open_commitments']), len(page['work_scenes'])), (3, 1))

    def test_tombstone_retires_scene_facts_and_backfill_cleanup_is_dry_run_first(self) -> None:
        unrev = {'display_tier': 'confirm', 'review_state': 'unreviewed', 'confidence': 0.68}
        _seed_scene_with_l2(self.con, 'scn_gone', T0 + 10_000, topics=['团建'], decisions=[
            {'item_id': 'dec_01', 'statement': '团建改去爬山', 'scope': '团建', **unrev},
        ])
        _seed_scene_with_l2(self.con, 'scn_old', T0 + 20_000, primary_date='2026-12-07', decisions=[
            {'item_id': 'dec_01', 'statement': '旧版措辞：考核维度依然是8天的表', 'scope': '考核', **unrev},
            {'item_id': 'dec_02', 'statement': '绩效方案按季度复盘', 'scope': '绩效', **unrev},
        ])
        self.con.commit()
        l3.distill_l3_memory(self.con, scene_ids=['scn_gone', 'scn_old'], now_ms=T0 + 100_000)

        # 1. Tombstoning a scene now retracts its facts and drops them from recall
        self.con.execute('BEGIN IMMEDIATE')
        sdb._tombstone_scene(self.con, 'scn_gone', reason='merged_away', now_ms=T0 + 110_000)
        self.con.commit()
        row = self.con.execute(
            "SELECT status, meta_json FROM memory_facts WHERE source_scene_id = 'scn_gone'").fetchone()
        self.assertEqual(row['status'], 'retracted')
        self.assertEqual(json.loads(row['meta_json'])['retired_reason'], 'scene_tombstoned:merged_away')
        self.assertEqual(l3.query_memory_facts(self.con, query='团建改去爬山')['count'], 0)

        # 2. Legacy state the P1/P2 code no longer produces: a tombstoned scene that still has an active fact,
        # an older L2 output whose fact reused source_item_id dec_01, and polluted vocab candidates
        _seed_scene_with_l2(self.con, 'scn_legacy_tomb', T0 + 30_000, topics=['年会'], decisions=[
            {'item_id': 'dec_01', 'statement': '年会节目每组一个', 'scope': '年会', **unrev},
        ])
        self.con.commit()
        l3.distill_l3_memory(self.con, scene_ids=['scn_legacy_tomb'], now_ms=T0 + 120_000)
        self.con.execute("UPDATE l1_scenes SET lifecycle = 'tombstoned' WHERE scene_id = 'scn_legacy_tomb'")
        self._replace_active_l2('scn_old', 'l2ck_scn_old_v2', [
            {'item_id': 'dec_01', 'statement': '考核维度依然是8天的表，看是否完成', 'scope': '考核', **unrev},
            {'item_id': 'dec_02', 'statement': '绩效方案按季度复盘', 'scope': '绩效', **unrev},
        ], [])
        for vid, term, st in (('voc_a', '8天表', 'pending_review'), ('voc_b', '18天整体工作标准', 'candidate'),
                              ('voc_c', 'ReEng项目', 'pending_review'), ('voc_d', '3次', 'approved')):
            self.con.execute(
                'INSERT INTO vocab_candidates '
                '(candidate_id, canonical_term, kind, status, first_seen_ms, last_seen_ms, updated_at_ms) '
                "VALUES (?, ?, 'term', ?, ?, ?, ?)", (vid, term, st, T0, T0, T0),
            )
        self.con.commit()

        def snapshot() -> list[tuple]:
            return [tuple(r) for r in self.con.execute(
                'SELECT fact_id, status, valid_to_ms, meta_json FROM memory_facts ORDER BY fact_id')] + [
                tuple(r) for r in self.con.execute(
                    'SELECT candidate_id, status FROM vocab_candidates ORDER BY candidate_id')]

        before = snapshot()
        dry = l3.cleanup_stale_facts(self.con, requeue_scene_ids=['scn_old'], now_ms=T0 + 200_000)
        self.assertTrue(dry['dry_run'])
        self.assertEqual(snapshot(), before)
        jobs = self.con.execute("SELECT COUNT(*) FROM job_queue WHERE target_key = 'scn_old'").fetchone()[0]
        self.assertEqual(jobs, 0)
        expected = {
            'tombstoned_scenes': 1, 'tombstoned_facts_retracted': 1, 'stale_scenes': 1, 'stale_facts_superseded': 1,
            'vocab_archived': 2,
        }
        self.assertEqual({k: dry[k] for k in expected}, expected)
        self.assertEqual(sorted(dry['vocab_archived_terms']), ['18天整体工作标准', '8天表'])

        res = l3.cleanup_stale_facts(self.con, dry_run=False, requeue_scene_ids=['scn_old'], now_ms=T0 + 200_000)
        self.assertEqual({k: res[k] for k in expected}, expected)
        active = {
            r['object_value'] for r in self.con.execute("SELECT object_value FROM memory_facts WHERE status = 'active'")
        }
        self.assertEqual(active, {'绩效方案按季度复盘'})  # the current wording only appears after the L2 job reruns L3
        old = self.con.execute(
            "SELECT status, meta_json FROM memory_facts WHERE object_value LIKE '旧版措辞%'").fetchone()
        self.assertEqual(old['status'], 'superseded')
        self.assertEqual(json.loads(old['meta_json'])['superseded_by_l2_cache_key'], 'l2ck_scn_old_v2')
        vocab = {
            r['canonical_term']: r['status']
            for r in self.con.execute('SELECT canonical_term, status FROM vocab_candidates')
        }
        self.assertEqual(vocab, {'8天表': 'archived', '18天整体工作标准': 'archived', 'ReEng项目': 'pending_review',
            '3次': 'approved'})
        job = self.con.execute("SELECT job_type, status FROM job_queue WHERE target_key = 'scn_old'").fetchone()
        self.assertEqual(tuple(job), ('l2_extract', 'queued'))

        # Distilling the current L2 restores its wording; cleanup then finds nothing left to do
        l3.distill_l3_memory(self.con, scene_ids=['scn_old'], now_ms=T0 + 300_000)
        again = l3.cleanup_stale_facts(self.con, dry_run=False, now_ms=T0 + 400_000)
        self.assertEqual(
            (again['tombstoned_facts_retracted'], again['stale_facts_superseded'], again['vocab_archived']), (0, 0, 0),
        )
        self.con.execute("INSERT INTO memory_facts_fts(memory_facts_fts) VALUES('integrity-check')")

    def test_same_slot_supersession_needs_overlapping_text_and_a_real_scope(self) -> None:
        def fact(ftype: str, text: str, scope: str, key: str | None = None) -> dict:
            return {
                'fact_type': ftype, 'subject_ref': 'spk:self', 'predicate': f'decided:{scope}', 'object_value': text,
                'fact_key': key or l3.compute_fact_key(ftype, 'spk:self', scope, text), 'meta': {'scope': scope},
            }

        def rel(old: dict, new: dict) -> str:
            return l3.classify_fact_relation(old, new)[0]

        # WIN: a generic scope plus a 「不做」 in the newer sentence was read as a polarity flip (sim=0)
        generic = (
            '本次讨论', '本次讨论范围', '本次会议', '当前讨论', '会议', '讨论',
            'General', 'default', 'unknown', 'none', '议',
        )
        for scope in generic:
            old_f = fact('decision', '明天一周碰吧好好。', scope)
            new_f = fact('decision', '不打造/不做此类个人IP街拍内容。', scope)
            self.assertEqual(rel(old_f, new_f), 'coexists', scope)
        # A generic scope is no slot, so a weakly overlapping revision only supersedes under a real scope
        old, new = '例会定在周一上午', '例会改到周二下午'
        self.assertEqual(rel(fact('decision', old, '本次讨论'), fact('decision', new, '本次讨论')), 'coexists')
        self.assertEqual(rel(fact('decision', old, '例会安排'), fact('decision', new, '例会安排')), 'supersedes')

        # WIN: 2-character topics left the key unhashed, so unrelated questions collided on one slot
        q_old = fact('open_question', '父亲是否回来/未回来的情况', '寒暄')
        q_new = fact('open_question', '“过下审吧”具体指什么？', '咖啡')
        self.assertNotEqual(q_old['fact_key'], q_new['fact_key'])
        self.assertNotEqual(
            l3.compute_fact_key('decision', 'spk:self', '本次讨论', '明天一周碰吧好好。'),
            l3.compute_fact_key('decision', 'spk:self', '本次讨论', '做个三三几天的账。'),
        )
        self.assertEqual(  # the key stays stable for the same item
            l3.compute_fact_key('open_question', 'spk:self', '寒暄', '父亲是否回来/未回来的情况'), q_old['fact_key'],
        )
        # Even a key collision left over from the old scheme no longer supersedes an unrelated sentence
        legacy = 'open_question:spk:self:general'
        self.assertEqual(
            rel({**q_old, 'fact_key': legacy}, {**q_new, 'fact_key': legacy, 'meta': {'scope': '寒暄'}}), 'coexists',
        )

        # Real updates and polarity flips still supersede, in Chinese and English
        cases = [
            ('ReEng上线排期定在本周五前完成', 'ReEng上线排期延期到下周三上午交付', '上线排期'),
            ('OCR引擎先试用Windows原生接口', 'OCR引擎改用RapidOCR纯CPU方案', 'OCR选型'),
            ('客户报价调整为三档方案35万元', '不再执行客户报价三档方案，取消该活动报价', '客户报价'),
            ('Use Postgres for the billing DB', 'Stop using Postgres for the billing DB', 'billing db'),
            ('Launch on Friday', 'Launch postponed to next Wednesday', 'launch date'),
        ]
        for o, n, scope in cases:
            self.assertEqual(rel(fact('decision', o, scope), fact('decision', n, scope)), 'supersedes', n)
        self.assertEqual(
            rel(fact('decision', 'Use Redis for the cache', 'general'),
                fact('decision', 'Stop the weekly sync', 'general')),
            'coexists',
        )

    def _seed_price_pair(self) -> tuple[str, str]:
        """scn_a decides a price; the later scn_b revises it and supersedes scn_a's fact. Returns both fact ids."""
        _seed_scene_with_l2(self.con, 'scn_a', T0 + 10_000, topics=['报价'], decisions=[
            {'item_id': 'dec_01', 'statement': '客户报价采用二档方案28万元',
             'scope': '客户报价', 'confidence': 0.88},
        ])
        _seed_scene_with_l2(self.con, 'scn_b', T0 + 20_000, topics=['报价'], decisions=[
            {'item_id': 'dec_01', 'statement': '客户报价调整为三档方案35万元',
             'scope': '客户报价', 'confidence': 0.9},
        ])
        self.con.commit()
        l3.distill_l3_memory(self.con, scene_ids=['scn_a', 'scn_b'], now_ms=T0 + 100_000)
        a = self.con.execute(
            "SELECT fact_id, status, superseded_by FROM memory_facts WHERE source_scene_id='scn_a'").fetchone()
        b = self.con.execute("SELECT fact_id FROM memory_facts WHERE source_scene_id='scn_b'").fetchone()
        self.assertEqual((a['status'], a['superseded_by']), ('superseded', b['fact_id']))
        return a['fact_id'], b['fact_id']

    def _fact(self, fact_id: str) -> sqlite3.Row:
        return self.con.execute('SELECT * FROM memory_facts WHERE fact_id = ?', (fact_id,)).fetchone()

    def test_victim_comes_back_when_its_superseder_is_rerun_away_or_tombstoned(self) -> None:
        a_id, b_id = self._seed_price_pair()

        # scn_b reruns and no longer makes the decision: scn_a's price is the truth again
        self._replace_active_l2('scn_b', 'l2ck_scn_b_v2', [], [])
        res = l3.distill_l3_memory(self.con, scene_ids=['scn_b'], now_ms=T0 + 200_000)
        self.assertEqual((res['facts_superseded_rerun'], res['facts_restored']), (1, 1))
        a = self._fact(a_id)
        self.assertEqual((a['status'], a['valid_to_ms'], a['superseded_by']), ('active', None, None))
        meta = json.loads(a['meta_json'])
        self.assertEqual(
            (meta['restored_reason'], meta['restored_from_superseded_by']), ('superseder_scene_rerun', b_id))
        self.assertEqual(l3.query_memory_facts(self.con, query='二档方案')['count'], 1)
        edge = self.con.execute(
            "SELECT valid_to_ms FROM memory_edges WHERE edge_type='supersedes' AND src_ref=? AND dst_ref=?",
            (b_id, a_id),
        ).fetchone()
        self.assertEqual(edge['valid_to_ms'], T0 + 200_000)

        # A reworded revision in the rerun supersedes the restored fact again in the same transaction
        self._replace_active_l2('scn_b', 'l2ck_scn_b_v3', [
            {'item_id': 'dec_02', 'statement': '客户报价调整为三档方案36万元',
             'scope': '客户报价', 'confidence': 0.9},
        ], [])
        l3.distill_l3_memory(self.con, scene_ids=['scn_b'], now_ms=T0 + 300_000)
        b3 = self.con.execute(
            "SELECT fact_id FROM memory_facts WHERE source_scene_id='scn_b' AND status='active'").fetchone()
        self.assertEqual((self._fact(a_id)['status'], self._fact(a_id)['superseded_by']), ('superseded', b3['fact_id']))

        # One rerun that drops the superseder and rewords it: the victim is judged again, so it stays superseded
        self._replace_active_l2('scn_b', 'l2ck_scn_b_v4', [
            {'item_id': 'dec_03', 'statement': '客户报价调整为三档方案38万元',
             'scope': '客户报价', 'confidence': 0.9},
        ], [])
        l3.distill_l3_memory(self.con, scene_ids=['scn_b'], now_ms=T0 + 350_000)
        b4 = self.con.execute(
            "SELECT fact_id FROM memory_facts WHERE source_scene_id='scn_b' AND status='active'").fetchone()
        self.assertEqual((self._fact(a_id)['status'], self._fact(a_id)['superseded_by']), ('superseded', b4['fact_id']))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM memory_facts WHERE status='active'").fetchone()[0], 1)

        # Deleting scn_b restores scn_a's fact once more
        self.con.execute('BEGIN IMMEDIATE')
        sdb._tombstone_scene(self.con, 'scn_b', reason='deleted', now_ms=T0 + 400_000)
        self.con.commit()
        a = self._fact(a_id)
        self.assertEqual(a['status'], 'active')
        self.assertEqual(json.loads(a['meta_json'])['restored_reason'], 'superseder_scene_tombstoned:deleted')

        # A victim whose own L2 no longer produces it stays superseded
        _seed_scene_with_l2(self.con, 'scn_c', T0 + 30_000, topics=['报价'], decisions=[
            {'item_id': 'dec_01', 'statement': '客户报价调整为三档方案35万元',
             'scope': '客户报价', 'confidence': 0.9},
        ])
        self.con.commit()
        l3.distill_l3_memory(self.con, scene_ids=['scn_c'], now_ms=T0 + 500_000)
        self.assertEqual(self._fact(a_id)['status'], 'superseded')
        self._replace_active_l2('scn_a', 'l2ck_scn_a_v2', [], [])
        self.con.execute('BEGIN IMMEDIATE')
        sdb._tombstone_scene(self.con, 'scn_c', reason='deleted', now_ms=T0 + 600_000)
        self.con.commit()
        self.assertEqual(self._fact(a_id)['status'], 'superseded')
        self.con.execute("INSERT INTO memory_facts_fts(memory_facts_fts) VALUES('integrity-check')")

    def test_cleanup_undoes_misfired_cross_scene_supersedes_dry_run_first(self) -> None:
        _, legit_b = self._seed_price_pair()
        # The two WIN misfires, distilled correctly by the fixed code and then forced into the old bad state
        _seed_scene_with_l2(self.con, 'scn_p', T0 + 40_000, topics=['寒暄'], decisions=[
            {'item_id': 'dec_01', 'statement': '明天一周碰吧好好。', 'scope': '本次讨论', 'confidence': 0.8},
        ], open_questions=[{'item_id': 'qst_01', 'question': '父亲是否回来/未回来的情况', 'confidence': 0.7}])
        _seed_scene_with_l2(self.con, 'scn_q', T0 + 50_000, topics=['咖啡'], decisions=[
            {'item_id': 'dec_01', 'statement': '不打造/不做此类个人IP街拍内容。',
             'scope': '本次讨论', 'confidence': 0.8},
        ], open_questions=[{'item_id': 'qst_01', 'question': '“过下审吧”具体指什么？', 'confidence': 0.7}])
        self.con.commit()
        res = l3.distill_l3_memory(self.con, scene_ids=['scn_p', 'scn_q'], now_ms=T0 + 100_000)
        self.assertEqual(res['facts_superseded'], 0)
        ids = {
            (r['source_scene_id'], r['fact_type']): r['fact_id']
            for r in self.con.execute("SELECT * FROM memory_facts WHERE source_scene_id IN ('scn_p', 'scn_q')")
        }
        for ftype in ('decision', 'open_question'):
            victim, by = ids[('scn_p', ftype)], ids[('scn_q', ftype)]
            self.con.execute(
                "UPDATE memory_facts SET status='superseded', valid_to_ms=?, superseded_by=? WHERE fact_id=?",
                (T0 + 50_000, by, victim),
            )
            self.con.execute(
                'INSERT INTO memory_edges (edge_id, src_ref, edge_type, dst_ref, weight, valid_from_ms, '
                "source_scene_id, updated_at_ms) VALUES (?, ?, 'supersedes', ?, 0.9, ?, 'scn_q', ?)",
                (f'edg_bad_{ftype}', by, victim, T0 + 50_000, T0 + 50_000),
            )
        self.con.execute(
            "UPDATE memory_facts SET fact_key='open_question:spk:self:general' WHERE fact_type='open_question'")
        self.con.commit()

        def snapshot() -> list[tuple]:
            return [tuple(r) for r in self.con.execute('SELECT * FROM memory_facts ORDER BY fact_id')] + [
                tuple(r) for r in self.con.execute('SELECT * FROM memory_edges ORDER BY edge_id')]

        before = snapshot()
        dry = l3.cleanup_stale_facts(self.con, now_ms=T0 + 200_000)
        self.assertEqual(snapshot(), before)
        self.assertEqual((dry['misfired_supersedes_edges'], dry['facts_restored']), (2, 2))
        self.assertEqual(
            {s['victim'] for s in dry['misfired_edges_sample']},
            {ids[('scn_p', 'decision')], ids[('scn_p', 'open_question')]},
        )

        res = l3.cleanup_stale_facts(self.con, dry_run=False, now_ms=T0 + 200_000)
        self.assertEqual((res['misfired_supersedes_edges'], res['facts_restored']), (2, 2))
        for ftype in ('decision', 'open_question'):
            v = self._fact(ids[('scn_p', ftype)])
            self.assertEqual((v['status'], v['valid_to_ms'], v['superseded_by']), ('active', None, None))
            self.assertEqual(json.loads(v['meta_json'])['restored_reason'], 'misfired_supersedes:backfill')
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM memory_edges WHERE edge_id LIKE 'edg_bad_%'").fetchone()[0], 0)
        self.assertEqual(l3.query_memory_facts(self.con, query='父亲是否回来')['count'], 1)
        # The genuine price revision keeps its edge and its victim
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM memory_edges WHERE edge_type='supersedes' AND src_ref=?", (legit_b,),
        ).fetchone()[0], 1)
        self.assertEqual(self.con.execute(
            "SELECT status FROM memory_facts WHERE source_scene_id='scn_a'").fetchone()[0], 'superseded')

        again = l3.cleanup_stale_facts(self.con, dry_run=False, now_ms=T0 + 300_000)
        self.assertEqual((again['misfired_supersedes_edges'], again['facts_restored']), (0, 0))
        self.con.execute("INSERT INTO memory_facts_fts(memory_facts_fts) VALUES('integrity-check')")

    def test_l2_rewritten_under_same_cache_key_is_distilled_again(self) -> None:
        _seed_scene_with_l2(self.con, 'scn_r', T0 + 10_000, topics=['例会'], decisions=[
            {'item_id': 'dec_01', 'statement': '例会定在周一上午', 'scope': '例会安排', 'confidence': 0.88},
        ])
        self.con.commit()

        def distill(now_ms: int) -> dict:
            return l3.distill_l3_memory(self.con, scene_ids=['scn_r'], now_ms=now_ms)

        self.assertEqual(distill(T0 + 100_000)['scenes_distilled'], 1)
        self.assertEqual(distill(T0 + 110_000)['scenes_skipped_done'], 1)

        def rewrite(statement: str, generated_at_ms: int) -> None:
            """What persist_l2_extraction's ON CONFLICT upsert does when L2 reruns on unchanged input."""
            row = self.con.execute("SELECT payload_json FROM l2_extractions WHERE scene_id='scn_r'").fetchone()
            payload = {**json.loads(row[0]), 'generated_at_ms': generated_at_ms, 'decisions': [
                {'item_id': 'dec_01', 'statement': statement, 'scope': '例会安排', 'confidence': 0.88},
            ]}
            self.con.execute(
                'UPDATE l2_extractions SET payload_json=?, generated_at_ms=? '
                "WHERE scene_id='scn_r' AND l2_cache_key='l2ck_scn_r'",
                (json.dumps(payload, ensure_ascii=False), generated_at_ms),
            )
            self.con.commit()

        def active() -> set[str]:
            return {r[0] for r in self.con.execute(
                "SELECT object_value FROM memory_facts WHERE source_scene_id='scn_r' AND status='active'")}

        rewrite('例会改到周二下午', T0 + 120_000)
        self.assertFalse(l3.l3_distill_is_current(self.con, 'scn_r'))
        plan = sem_recompute.plan_recompute(self.con, layers=['l3'], scene_ids=['scn_r'])
        self.assertEqual(plan['targets']['l3_scenes'], ['scn_r'])
        res = l3.distill_l3_memory(self.con, scene_ids=['scn_r'], now_ms=T0 + 130_000)
        self.assertEqual((res['scenes_distilled'], res['facts_superseded_rerun']), (1, 1))
        self.assertEqual(active(), {'例会改到周二下午'})
        self.assertEqual(distill(T0 + 140_000)['scenes_skipped_done'], 1)

        # Runs recorded before l2_payload_hash existed: skipped unless the L2 row was generated after them
        self.con.execute("UPDATE l3_distill_runs SET l2_payload_hash = NULL WHERE scene_id='scn_r'")
        self.con.commit()
        self.assertEqual(distill(T0 + 150_000)['scenes_skipped_done'], 1)
        self.con.execute("UPDATE l3_distill_runs SET l2_payload_hash = NULL WHERE scene_id='scn_r'")
        rewrite('例会改到周三下午', T0 + 160_000)
        self.assertEqual(distill(T0 + 170_000)['scenes_distilled'], 1)
        self.assertEqual(active(), {'例会改到周三下午'})

    def test_audio_visual_speaker_claiming_and_one_click_resolve(self) -> None:
        # 6 solo mic lines of 2 s or more for spk:win:1 (self_bootstrap); 2 scenes with spk:win:2 and spk:win:3
        self.con.execute(
            "INSERT OR IGNORE INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, status) "
            "VALUES ('bat_s', 'desktop_win', 'win', ?, 'ready')",
            (T0,),
        )
        for i in range(6):
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, '
                'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, '
                'speaker_confidence, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (f'u_solo_{i}', 'desktop_win', 'win', 'bat_s', 'mic', T0 + i * 20_000, T0 + i * 20_000 + 3000,
                 'exact', '记一下今天整理文档', '记一下今天整理文档', 'sp:1', 'spk:win:1', 0.9, T0 + i * 20_000 + 3000),
            )
        # Note: delete pre-seeded spk:self briefly so self_bootstrap can trigger, OR test spk:win:2 + spk:win:3 claims:
        self.con.execute("DELETE FROM speaker_registry WHERE speaker_ref='spk:self'")

        # Call scene with 1-on-1 DingTalk window + vocative "张三，你看下这个报价" + L2 person entity
        call_s = T0 + 1_000_000
        _seed_scene_with_l2(
            self.con, 'scn_call', call_s, scene_type='call',
            title='张三报价同步',
            entities=[{'kind': 'person', 'canonical_name': '张三'}],
            utterances=[
                ('uc1', 'mic', 'sp:1', 'spk:win:1', call_s + 1000, call_s + 4000, '张三，你看下这个二档报价单'),
                ('uc2', 'sys', 'sp:2', 'spk:win:2', call_s + 5000, call_s + 9000, '好的我看一下周三前确认'),
                ('uc3', 'sys', 'sp:2', 'spk:win:2', call_s + 10000, call_s + 14000, '没有其他问题了'),
            ],
        )
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                'sp_ui:call', 'desktop_ui', 'win', None, 'ui_event', call_s, call_s + 60_000, 'DingTalk.exe',
                '钉钉语音通话 - 张三', None, 'meeting_active', 'ui_event', '张三', '张三', 0, '{}', call_s,
            ),
        )

        # In-person chat where spk:win:3 introduces themselves: "大家好，我是赵六"
        mtg_s = T0 + 2_000_000
        _seed_scene_with_l2(
            self.con, 'scn_intro', mtg_s, scene_type='meeting',
            title='新同学自我介绍',
            utterances=[
                ('ui1', 'mic', 'sp:3', 'spk:win:3', mtg_s + 1000, mtg_s + 5000, '大家好，我是赵六，后续负责测试对接'),
            ],
        )
        self.con.commit()

        disc = spk_claim.discover_speaker_claims(self.con, days=30, auto_apply=True, now_ms=T0 + 3_000_000)
        self.assertTrue(disc['ok'])
        self.assertGreaterEqual(disc['candidates_upserted'], 3)
        self.assertGreaterEqual(disc['auto_applied'], 1)  # 张三 has multi_signal high confidence

        # Confirm spk:self & 赵六 claims were discovered cleanly (auto-applied or pending)
        all_claims = spk_claim.query_speaker_claims(self.con, status='all')['candidates']
        names_by_key = {(c['raw_speaker_key'], c['suggested_name']): c for c in all_claims}
        self.assertIn(('win:1', '我'), names_by_key)
        self.assertIn(('win:2', '张三'), names_by_key)
        self.assertIn(('win:3', '赵六'), names_by_key)

        # 1-click approve for 赵六 triggers rename_speaker and binds alias
        li_cand = names_by_key[('win:3', '赵六')]
        res_app = spk_claim.resolve_speaker_claim(self.con, li_cand['candidate_id'], approve=True)
        self.assertEqual(res_app['status'], 'approved')
        reg_li = self.con.execute(
            "SELECT display_name, name_source FROM speaker_registry WHERE speaker_ref='spk:win:3'"
        ).fetchone()
        self.assertEqual(reg_li['display_name'], '赵六')
        self.assertEqual(reg_li['name_source'], 'claimed')
        alias_li = self.con.execute(
            "SELECT speaker_ref, bound_by FROM speaker_aliases WHERE raw_speaker_key='win:3'"
        ).fetchone()
        self.assertEqual(alias_li['speaker_ref'], 'spk:win:3')
        self.assertEqual(alias_li['bound_by'], 'user')

    def _put_fact(
        self, fid: str, value: str, valid_from_ms: int, *, status: str = 'active', superseded_by: str | None = None,
        fact_type: str = 'decision', subject: str = 'spk:self',
    ) -> None:
        self.con.execute(
            "INSERT INTO memory_facts (fact_id, fact_key, fact_type, subject_ref, predicate, object_value, "
            "valid_from_ms, "
            "recorded_at_ms, superseded_by, status, confidence, source_item_id, updated_at_ms) "
            "VALUES (?, ?, ?, ?, 'decided', ?, ?, ?, ?, ?, 0.9, ?, ?)",
            (fid, fid, fact_type, subject, value, valid_from_ms, valid_from_ms, superseded_by, status, fid,
             valid_from_ms),
        )
        sem_schema.upsert_fact_fts(self.con, fid, fact_type, subject, 'decided', value, status=status)

    def test_reports_reach_older_days_and_skip_rerun_leftovers(self) -> None:
        day = 86_400_000
        self._put_fact('f_old', '库房盘点改用扫码枪', T0 + 1000)
        self._put_fact('f_was', '库房盘点每月一次', T0 + 900, status='superseded', superseded_by='f_old')
        self._put_fact(
            'f_reworded', '库房盘点要用扫码枪', T0 + 800, status='superseded'
        )  # replaced by a re-run of its scene
        self._put_fact('f_wrong', '库房盘点取消', T0 + 700, status='retracted')
        for i in range(90):  # newer than f_old: a newest-first limit used to push the older day out
            self._put_fact(f'f_new{i}', f'新决定{i}', T0 + 3 * day + i)
        for i in range(3):
            self.con.execute(
                "INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, capture_kind, start_ms, end_ms, "
                "app_name, window_title, category, text_source, updated_at_ms) "
                "VALUES (?, 'desktop_frames', 'win', 'frame', ?, ?, 'chrome.exe', '', 'browser', 'rapidocr', 0)",
                (f'sp{i}', T0 + i * 10_000, T0 + i * 10_000 + 5000),
            )
        self.con.commit()

        rep = collab.generate_daily_report(self.con, date='2026-12-07')
        self.assertEqual([f['fact_id'] for f in rep['recent_facts']], ['f_old', 'f_was'])
        self.assertEqual(rep['top_screen_apps'], [{'app_name': 'chrome.exe', 'spans': 3}])
        week = collab.generate_daily_report(self.con, date='2026-12-11', days=7)
        self.assertEqual((len(week['recent_facts']), week['facts_total']), (80, 92))
        self.assertIn('沉淀记忆事实：92', week['markdown'])

        brief = collab.generate_pre_meeting_brief(self.con, project='库房盘点', now_ms=T0 + 4 * day)
        self.assertEqual([f['fact_id'] for f in brief['active_facts']], ['f_old'])
        self.assertEqual([f['fact_id'] for f in brief['superseded_changes']], ['f_was'])
        # The raw tool still shows everything on request
        raw = l3.query_memory_facts(self.con, query='库房盘点', include_history=True)
        self.assertEqual({f['fact_id'] for f in raw['facts']}, {'f_old', 'f_was', 'f_reworded'})

    def test_daily_report_names_scenes_and_people_and_puts_decisions_first(self) -> None:
        promise = {
            'item_id': 'c1', 'promisor': 'spk:win:242', 'direction': 'owed_to_me', 'what': '改签机票', 'status': 'open',
            'due_raw': '周五', 'confidence': 0.9,
        }
        _seed_scene_with_l2(self.con, 'scn_talk', T0, title='子窗#1/1会议摘要', topics=['改签', '充电线'],
                            commitments=[promise])
        _seed_scene_with_l2(self.con, 'scn_bits', T0 + 600_000, title='简短片语/口语碎片')
        self.con.execute(
            "UPDATE l2_extractions SET payload_json = json_set(payload_json, '$.extraction_status', 'skipped_noise') "
            "WHERE scene_id = 'scn_bits'"
        )
        for n, (kind, subject, text) in enumerate((
            ('decision', 'project:库房', '盘点改用扫码枪'),
            ('commitment', 'spk:win:242', '改签机票'),
            ('action_item', 'spk:unknown', '找充电线'),
            ('action_item', 'spk:self', '我去找充电线'),
            ('open_question', 'spk:win:242', '钥匙是不是？'),
        )):  # the newest fact is the open question
            self._put_fact(f'f{n}', text, T0 + n, fact_type=kind, subject=subject)
        self.con.commit()

        rep = collab.generate_daily_report(self.con, date='2026-12-07')
        self.assertEqual([s['scene_id'] for s in rep['work_scenes']], ['scn_talk'])
        self.assertIn('**改签、充电线**（承诺 1 | `scn_talk`）', rep['markdown'])
        facts = rep['markdown'].split('## 关键事实与变更\n')[1].splitlines()
        self.assertEqual(facts, [
            '- [decision/active] 盘点改用扫码枪',
            '- [commitment/active] 说话人 242：改签机票',
            '- [action_item/active] 我去找充电线',
            '- [action_item/active] 找充电线',
            '- [open_question/active] 说话人 242：钥匙是不是？',
        ])
        # Named in the promise, in the topics of its scene, nowhere
        for project, found in (('机票', 1), ('充电线', 1), ('库房', 0)):
            brief = collab.generate_pre_meeting_brief(self.con, project=project, now_ms=T0 + 86_400_000)
            self.assertEqual(len(brief['open_commitments']), found, project)
            line = '- [owed_to_me] 说话人 242 → 我：改签机票 · 截止 周五（2026-12-07）'
            self.assertEqual(brief['markdown'].count(line), found, project)
        block = context_block.build_context_block(self.con, '改签机票')['block_text']
        self.assertIn('- (owed_to_me) 说话人 242 → 我：改签机票 · 截止 周五（2026-12-07）', block)

    def test_morning_radar_sees_overdue_commitments_in_old_scenes(self) -> None:
        def owe(cid: str, **due: str) -> dict:
            return {
                'item_id': cid,
                'promisor': 'spk:self',
                'direction': 'i_owe',
                'what': cid,
                'status': 'open',
                'confidence': 0.9,
                **due,
            }

        _seed_scene_with_l2(self.con, 'scn_old', T0, commitments=[owe('发合同', due_iso='2026-12-09')])
        _seed_scene_with_l2(
            self.con,
            'scn_new',
            T0 + 86_400_000,
            primary_date='2026-12-08',
            commitments=[owe(f'c{i}') for i in range(120)],
        )
        _seed_scene_with_l2(
            self.con, 'scn_locked', T0 + 1, local_private_lock=True, commitments=[owe('私事', due_iso='2026-12-09')]
        )
        self.con.commit()
        morn = collab.generate_morning_radar(self.con, date='2026-12-10', exclude_scene_ids={'scn_locked'})
        self.assertEqual([c['what'] for c in morn['overdue']], ['发合同'])
        self.assertEqual((len(morn['undated']), morn['undated_total']), (20, 120))
        self.assertIn('无明确截止日：120', morn['markdown'])
        # Excluded scenes do not use up the limit
        one = sq.query_commitments_radar(self.con, limit=1, date_to='2026-12-07', exclude_scene_ids={'scn_locked'})
        self.assertEqual([c['what'] for c in one['commitments']], ['发合同'])

    def test_morning_radar_only_counts_what_is_more_than_two_weeks_overdue(self) -> None:
        due = {'甲': '2026-12-10', '乙': '2026-12-10T18:00', '丙': '2026-12-11', '丁': '2026-12-24', '戊': '2026-12-25'}
        _seed_scene_with_l2(
            self.con,
            'scn_due',
            T0,
            commitments=[
                {'item_id': what, 'promisor': 'spk:self', 'direction': 'i_owe', 'what': f'承诺{what}', 'status': 'open',
                 'confidence': 0.9, 'due_iso': day} for what, day in due.items()
            ],
        )
        self.con.commit()
        morn = collab.generate_morning_radar(self.con, date='2026-12-25')
        self.assertEqual([c['item_id'] for c in morn['overdue']], ['丙', '丁'])
        self.assertEqual([c['item_id'] for c in morn['due_today']], ['戊'])
        self.assertEqual(morn['long_overdue_total'], 2)
        self.assertIn('已逾期：2（超过 14 天的 2 条已收起） | 今日到期：1', morn['markdown'])
        self.assertNotIn('承诺甲', morn['markdown'])
        # Still open for whoever asks
        self.assertEqual(sq.query_commitments_radar(self.con)['commitments_count'], 5)

        before = collab.generate_morning_radar(self.con, date='2026-12-24')
        self.assertEqual([c['item_id'] for c in before['overdue']], ['甲', '乙', '丙'])
        self.assertEqual(before['long_overdue_total'], 0)
        self.assertIn('已逾期：3 | 今日到期：1', before['markdown'])

    def test_a_limited_radar_is_the_head_of_the_full_one(self) -> None:
        for n in range(6):
            _seed_scene_with_l2(
                self.con,
                f'scn_{n}',
                T0 + n * 3_600_000,
                commitments=[
                    {'item_id': f'c{n}', 'promisor': 'spk:self' if n % 2 else 'spk:person:li', 'what': f'承诺{n}',
                     'direction': 'i_owe' if n % 2 else 'owed_to_me', 'status': 'open', 'confidence': 0.9},
                ],
                action_items=[
                    {'item_id': f'a{n}{k}', 'title': f'待办{n}{k}', 'status': 'open', 'owner_ref': 'spk:self',
                     'owner_is_self': True, 'confidence': 0.9} for k in range(2 if n < 2 else 0)
                ],
            )
        self.con.commit()
        for filters in ({}, {'direction': 'owed_to_me'}, {'direction': 'i_owe'}, {'include_action_items': False}):
            full = sq.query_commitments_radar(self.con, limit=None, **filters)
            for limit in (1, 3, 50):  # the two lists fill up at different scenes
                part = sq.query_commitments_radar(self.con, limit=limit, **filters)
                for key in ('commitments', 'action_items'):
                    self.assertEqual(part[key], full[key][:limit], (filters, limit, key))
        self.assertEqual([c['what'] for c in full['commitments']], [f'承诺{n}' for n in (5, 4, 3, 2, 1, 0)])

    def test_sanitized_team_minutes_briefings_and_vocab_loop(self) -> None:
        # 1. Eligible meeting with secret + complaint + quote_exact -> sanitized cleanly
        _seed_scene_with_l2(
            self.con,
            'scn_work',
            T0 + 10_000,
            scene_type='meeting',
            title='联调同步会 sk-proj-secret1234567890abcdef',
            topics=['联调进度'],
            participants=[{'speaker_ref': 'spk:self', 'display_name': '我', 'role_hint': None, 'confidence': 0.9}],
            summary_bullets=[
                {
                    'text': '完成 D:\\Users\\someuser\\secret.txt 对齐，token=Bearer_Secret_Token_123456',
                    'evidence_refs': [
                        {
                            'utterance_id': 'u1',
                            'start_ms': T0,
                            'end_ms': T0 + 2000,
                            'quote_exact': '绝密原话',
                            'quote_hash': 'qh1',
                        }
                    ],
                }
            ],
            decisions=[
                {'item_id': 'dw1', 'statement': '本周五完成全链路验收', 'confidence': 0.9},
                {'item_id': 'dw_cmp', 'statement': '个人觉得太烂别往外传', 'confidence': 0.8},
            ],
            commitments=[
                {
                    'item_id': 'cw1',
                    'promisor': 'spk:self',
                    'promisor_name': '我',
                    'promisee_name': '钱总',
                    'direction': 'i_owe',
                    'what': '周四前提交接口文档',
                    'due_iso': '2026-12-07',
                    'status': 'open',
                }
            ],
            action_items=[
                {
                    'item_id': 'aw1',
                    'title': '更新发布脚本',
                    'owner_name': '我',
                    'due_iso': '2026-12-07',
                    'status': 'open',
                }
            ],
        )
        # 2. Private local lock / in_person_chat -> strictly blocked
        _seed_scene_with_l2(
            self.con, 'scn_locked', T0 + 500_000, scene_type='meeting', title='锁定保密会', local_private_lock=True
        )
        _seed_scene_with_l2(self.con, 'scn_chat', T0 + 900_000, scene_type='in_person_chat', title='茶水间闲聊')
        self.con.commit()

        exp = collab.export_team_minutes(self.con, date='2026-12-07', fmt='dingtalk_doc')
        self.assertEqual(exp['exported_count'], 1)
        self.assertEqual(exp['blocked_count'], 2)
        md = exp['markdown']
        self.assertNotIn('secret1234567890abcdef', md)
        self.assertNotIn('Bearer_Secret_Token_123456', md)
        self.assertNotIn('someuser', md)
        self.assertNotIn('别往外传', md)
        self.assertNotIn('绝密原话', json.dumps(exp['minutes'], ensure_ascii=False))
        self.assertIn('[secret]', md)
        self.assertIn('[path]', md)
        self.assertIn('本周五完成全链路验收', md)
        self.assertIn('dingtalk_doc', exp)

        # Promote scn_work to shareable -> exposes in v_l3_eligible_scenes SQL view
        promo = collab.promote_scene_shareable(self.con, 'scn_work')
        self.assertTrue(promo['l3_exportable'])
        v_cnt = self.con.execute("SELECT COUNT(*) FROM v_l3_eligible_scenes WHERE scene_id='scn_work'").fetchone()[0]
        self.assertEqual(v_cnt, 1)

        # L3 distill & briefings (on ?mode=ro connection!)
        l3.distill_l3_memory(self.con, since_days=30, now_ms=T0 + 2_000_000)
        ro_con = sqlite3.connect(f'file:{self.db_path}?mode=ro', uri=True)
        ro_con.row_factory = sqlite3.Row
        try:
            pre = collab.generate_pre_meeting_brief(ro_con, project='联调', days=30, now_ms=T0 + 2_000_000)
            self.assertIn('全链路验收', pre['markdown'])
            morn = collab.generate_morning_radar(ro_con, date='2026-12-07')
            self.assertEqual(len(morn['due_today']), 1)
            daily = collab.generate_daily_report(ro_con, date='2026-12-07')
            self.assertEqual(len(daily['work_scenes']), 3)
            self.assertTrue(any(s['scene_id'] == 'scn_work' for s in daily['work_scenes']))
        finally:
            ro_con.close()

        # Vocab feedback loop: approve replace_rule -> exported hotwords -> injected into L2 prompt
        self.con.execute(
            "INSERT INTO vocab_candidates VALUES ('voc_1', 'Inkling-2-Mini', 'term', 'replace_rule', '英克林', "
            "'pending_review', 2, 3, '[]', 2.5, ?, ?, 'local_only', ?)",
            (T0, T0, T0),
        )
        self.con.commit()
        rev = collab.review_vocab_candidate(self.con, 'voc_1', action='pin', surface_variant='英克林')
        self.assertEqual(rev['status'], 'pinned')
        hw_path = os.path.join(self.tmpdir, 'hotwords.json')
        hw = collab.export_approved_hotwords(self.con, output_path=hw_path)
        self.assertEqual(hw['bias_terms_count'], 1)
        self.assertEqual(hw['replace_rules_count'], 1)
        self.assertTrue(os.path.isfile(hw_path))

        # Closed loop into semantic_db.load_scene_bundle + l2_engine._format_lines_prompt
        self.con.execute(
            "INSERT INTO l0_utterances VALUES ('u_hw', 'desktop_win', 'win', 'bat_scn_work', 'mic', ?, ?, 'exact', "
            "'测试英克林模型', '测试英克林模型', 'sp:1', 'spk:self', 0.9, 0, NULL, NULL, '[]', NULL, NULL, '{}', 1, ?)",
            (T0 + 11000, T0 + 14000, T0 + 14000),
        )
        self.con.execute("INSERT INTO l1_scene_utterances VALUES ('scn_work', 0, 'u_hw', 'primary', 'spk:self', 0)")
        self.con.commit()
        bundle = sdb.load_scene_bundle(self.con, 'scn_work')
        prompt, _ = l2._format_lines_prompt(bundle['utterances'], bundle, 480)
        self.assertIn('常用专名词表：Inkling-2-Mini', prompt)
        self.assertIn('测试Inkling-2-Mini模型', prompt)


if __name__ == '__main__':
    unittest.main()
