"""test_l2_and_worker.py — L2 extraction, media zero-todo guard, confidence calibration,

Map-Reduce, vocab anti-pollution, worker pending-ASR backoff, overrides, and late-data isolation.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest

_CORE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_INGEST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'ingest'))
for _p in (_CORE_DIR, _INGEST_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_ingest as ri

from semantic import l1_engine as l1
from semantic import l2_engine as l2
from semantic import semantic_db as sdb
from semantic import semantic_query as sq
from semantic import worker

BASE_UTC_MS = 1796601600_000  # 2026-12-07T00:00:00Z


class _MockInkling:
    model_tag = 'inkling-2-mini-mock'
    backend_tag = 'llama.cpp-win-cuda'

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self._breaker_open = False

    def is_breaker_open(self) -> bool:
        return self._breaker_open

    def extract_json(self, *, system_prompt, user_prompt, schema_name, json_schema, max_tokens=4096, temperature=0.1):
        self.calls.append({'schema_name': schema_name, 'max_tokens': max_tokens, 'user_prompt': user_prompt})
        data = self.handler(schema_name, user_prompt, len(self.calls))
        return {
            'data': data,
            'usage': {'prompt_tokens': 300, 'completion_tokens': 180},
            'timings': {},
            'elapsed_ms': 420,
            'model_id': self.model_tag,
            'backend_tag': self.backend_tag,
        }


class L2AndWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, 'reeng.db')
        self.pending_dir = os.path.join(self.tmp.name, 'pending-transcriptions')
        os.makedirs(self.pending_dir, exist_ok=True)
        self.con = sqlite3.connect(self.db_path)
        self.con.row_factory = sqlite3.Row
        self.con.execute('PRAGMA foreign_keys = ON')
        ri.ensure_schema(self.con)
        t = BASE_UTC_MS
        self.con.execute("INSERT OR IGNORE INTO devices VALUES ('win', 'WIN', 'desktop', ?)", (t,))
        self.con.execute("INSERT OR IGNORE INTO settings VALUES ('reference_clock', 'utc')")
        self.con.execute(
            "INSERT INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, status) "
            "VALUES ('bat_1', 'desktop_win', 'win', ?, 'ready')",
            (t,),
        )
        self.con.commit()

    def tearDown(self) -> None:
        self.con.close()
        self.tmp.cleanup()

    def _add_utt(
        self, uid: str, off_s: float, dur_s: float, text: str, *, ch='mic', spk_id='win:1', spk_ref='spk:self'
    ):
        s = BASE_UTC_MS + int(off_s * 1000)
        e = s + int(dur_s * 1000)
        self.con.execute(
            'INSERT INTO l0_utterances '
            '(utterance_id, source_adapter, device_id, ingest_batch_id, channel, start_ms, end_ms, ts_precision, '
            'text_raw, text_clean, raw_speaker_id, speaker_ref, speaker_confidence, updated_at_ms) '
            "VALUES (?, 'desktop_win', 'win', 'bat_1', ?, ?, ?, 'exact', ?, ?, ?, ?, 0.9, ?)",
            (uid, ch, s, e, text, text, spk_id, spk_ref, e),
        )

    def test_media_zero_todo_guard_and_on_demand_coexistence(self) -> None:
        # Commentary media scene: lecturer assigns homework (idx 1..2 in sys), user makes commentary (idx 3 in mic)
        bundle = {
            'scene_id': 'scn_med_01',
            'scene_type': 'media_consumption',
            'media_subtype': 'educational',
            'has_user_commentary': True, 'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 120_000,
            'lifecycle': 'sealed',
            'speaker_directory': {'spk:self': {'display_name': '我', 'is_self': True, 'confidence': 0.95}},
            'sub_windows': [
                {'win_idx': 0, 'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 120_000, 'utt_idx_range': [1, 3]}
            ],
            'meta': {
                'media_meta': {
                    'media_subtype': 'educational',
                    'source_hint': {'platform': 'bilibili', 'window_title': 'Qt Quick 实战'},
                },
                'commentary_spans': [{
                    'span_id': 'csp_01', 'start_ms': BASE_UTC_MS + 30_000, 'end_ms': BASE_UTC_MS + 36_000,
                    'commentary_utterance_ids': ['u_comm'],
                    'media_anchor': {'anchor_ms': BASE_UTC_MS + 10_000, 'context_utterance_ids': ['u_lec']},
                }],
            },
            'utterances': [
                {
                    'local_idx': 1, 'utterance_id': 'u_lec', 'start_ms': BASE_UTC_MS + 10_000,
                    'end_ms': BASE_UTC_MS + 20_000, 'channel': 'sys', 'track_role': 'media',
                    'effective_speaker_ref': 'spk:win:4', 'text_clean': '大家周五前把三栏布局练习交上来',
                },
                {
                    'local_idx': 2, 'utterance_id': 'u_comm', 'start_ms': BASE_UTC_MS + 30_000,
                    'end_ms': BASE_UTC_MS + 36_000, 'channel': 'mic', 'track_role': 'user_commentary',
                    'effective_speaker_ref': 'spk:self',
                    'text_clean': '记一下，把回听筛选抽屉改成父容器约束，顺便看下 TranscriptView',
                },
            ],
        }
        # Mock LLM maliciously tries to cite media index 99 (out of range) AND only has commentary index 1
        # First verify entertainment & minimal_media skip LLM completely (0 calls)
        ent_bundle = {**bundle, 'scene_id': 'scn_ent', 'media_subtype': 'entertainment', 'has_user_commentary': False}
        ext_ent = l2.extract_scene_l2(ent_bundle, llm_client=None)
        self.assertEqual(ext_ent['extraction_status'], 'skipped_media_noise')
        self.assertEqual(l2.extract_vocab_candidates(ent_bundle, ext_ent), [])

        min_bundle = {**bundle, 'scene_id': 'scn_min', 'has_user_commentary': False}
        ext_min = l2.extract_scene_l2(min_bundle, llm_client=None)
        self.assertEqual(ext_min['extraction_status'], 'minimal_media')
        self.assertEqual(l2.extract_vocab_candidates(min_bundle, ext_min), [])

        # Commentary mode: mock tries to emit 1 valid commentary todo (idx 1) + 1 hallucinated idx (99)
        mock_comm = _MockInkling(
            lambda sname, prompt, n: (
                {
                    'title': 'Qt Quick 学习批注',
                    'topics': ['Qt Quick'],
                    'commentary_notes': [{
                        'kind': 'idea_to_apply', 'text': '筛选抽屉改父容器约束',
                        'media_context_summary': '锚点布局讲解', 'confidence_grade': 'high', 'evidence_indices': [1],
                    }],
                    'action_items': [
                        {
                            'title': '修改回听筛选抽屉约束', 'owner_ref': 'spk:self', 'owner_name': '我',
                            'due_raw': '下周', 'priority_hint': 'normal', 'confidence_grade': 'high',
                            'evidence_indices': [1],
                        },
                        {
                            'title': '周五前交三栏布局练习', 'owner_ref': 'spk:self', 'owner_name': '我',
                            'due_raw': '周五前', 'priority_hint': 'high', 'confidence_grade': 'high',
                            'evidence_indices': [99],
                        },
                    ],
                    'entities': [{
                        'kind': 'term', 'canonical_name': 'TranscriptView', 'surface_forms': ['TranscriptView'],
                        'suspected_asr_variants': [], 'confidence_grade': 'high', 'evidence_indices': [1],
                    }],
                }
                if sname == 'l2_commentary'
                else {
                    'title': 'Qt Quick 学习要点',
                    'topics': ['Qt Quick'],
                    'takeaways': [{'text': '父容器向下传递尺寸约束', 'evidence_indices': [1]}],
                    'concepts': [{'term': 'reuseItems', 'brief': 'ListView 复用开关', 'vocab_eligible': True}],
                }
            )
        )
        ext_comm = l2.extract_scene_l2(bundle, llm_client=mock_comm, extraction_mode='default')
        self.assertEqual(ext_comm['extraction_status'], 'commentary_only')
        self.assertEqual(mock_comm.calls[0]['max_tokens'], 8192)
        self.assertFalse(ext_comm['l3_handoff']['exportable'])
        self.assertIn('contains_unredacted_quotes', ext_comm['l3_handoff']['blocked_reasons'])
        # Hallucinated/non-commentary todo dropped; only user_commentary todo retained!
        self.assertEqual(len(ext_comm['action_items']), 1)
        self.assertEqual(ext_comm['action_items'][0]['title'], '修改回听筛选抽屉约束')
        self.assertEqual(ext_comm['action_items'][0]['evidence_refs'][0]['utterance_id'], 'u_comm')

        # Also test direct guard when track_role='media' IS inside global_idx_map
        self._add_utt('u_lec', 10, 10, '大家周五前把三栏布局练习交上来', ch='sys', spk_id='win:4', spk_ref='spk:win:4')
        self._add_utt(
            'u_comm', 30, 6, '记一下，把回听筛选抽屉改成父容器约束，顺便看下 TranscriptView', ch='mic', spk_id='win:1',
            spk_ref='spk:self',
        )
        self.con.commit()

        # Persist L1 & both L2 modes and verify coexistence
        l1_res = l1.run_l1_window(
            {'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 100_000, 'target_date': '2026-12-07'},
            [dict(r) for r in self.con.execute('SELECT * FROM l0_utterances')],
            {
                'alive_special_spans': [{
                    'span_id': 'sp1', 'span_kind': 'alive_special', 'start_ms': BASE_UTC_MS,
                    'end_ms': BASE_UTC_MS + 60_000, 'app_name': 'chrome.exe', 'window_title': 'Qt Quick 实战',
                    'domain': 'bilibili.com', 'category': 'media_edu',
                }]
            },
            {'aliases': {'win:1': 'spk:self'}, 'directory': {'spk:self': {'display_name': '我', 'is_self': True}}},
            now_ms=BASE_UTC_MS + 600_000,
        )
        sdb.persist_l1_window(self.con, l1_res)
        sid = l1_res['scenes'][0]['scene_id']
        worker.run_worker_once(self.con, llm_client=mock_comm)
        sdb.enqueue_media_notes_job(self.con, sid)
        worker.run_worker_once(self.con, llm_client=mock_comm)

        det = sq.query_scene_detail(self.con, sid)
        self.assertIsNotNone(det['l2'])
        self.assertEqual(len(det['l2']['commentary_notes']), 1)
        self.assertIsNotNone(det['l2']['media_notes'])
        self.assertEqual(len(det['l2']['media_notes']['takeaways']), 1)

    def test_direction_correction_speaker_null_decay_and_map_reduce(self) -> None:
        # 2 sub-windows: mock LLM intentionally gives wrong commitment direction AND cites spk:unknown
        utts = [
            {
                'local_idx': 1, 'utterance_id': 'u1', 'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 4000,
                'channel': 'mic', 'effective_speaker_ref': 'spk:self', 'speaker_interpolated': False,
                'text_clean': '我周五前把合同发给你',
            },
            {
                'local_idx': 2, 'utterance_id': 'u2', 'start_ms': BASE_UTC_MS + 5000, 'end_ms': BASE_UTC_MS + 6500,
                'channel': 'sys', 'effective_speaker_ref': 'spk:unknown', 'speaker_interpolated': True,
                'text_clean': '行我明天回你',
            },
        ]
        bundle = {
            'scene_id': 'scn_work_01',
            'scene_type': 'call',
            'start_ms': BASE_UTC_MS,
            'end_ms': BASE_UTC_MS + 1_500_000,
            'lifecycle': 'sealed',
            'speaker_directory': {
                'spk:self': {'display_name': '我', 'is_self': True, 'confidence': 0.9},
                'spk:unknown': {'display_name': '说话人待定', 'is_self': False, 'confidence': 0.0},
            },
            'sub_windows': [
                {'win_idx': 0, 'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 900_000, 'utt_idx_range': [1, 1]},
                {
                    'win_idx': 1, 'start_ms': BASE_UTC_MS + 800_000, 'end_ms': BASE_UTC_MS + 1_500_000,
                    'utt_idx_range': [2, 2],
                },
            ],
            'utterances': utts,
        }
        mock_work = _MockInkling(
            lambda sname, prompt, n: (
                {
                    'title': '合同确认',
                    'topics': ['合同'],
                    'summary_bullets': [{'text': '我周五前发合同', 'evidence_indices': [1]}],
                    'participants': [
                        {'speaker_ref': 'spk:self', 'display_name': '我', 'role_hint': None, 'confidence_grade': 'high'}
                    ],
                    'decisions': [],
                    'commitments': [{
                        'promisor': 'spk:self', 'promisee': 'spk:win:2', 'direction': 'owed_to_me',
                        'what': '发合同给对方', 'due_raw': '周五前', 'confidence_grade': 'high',
                        'evidence_indices': [1],
                    }],
                    'action_items': [], 'open_questions': [],
                    'entities': [{
                        'kind': 'project', 'canonical_name': 'ReEng项目', 'surface_forms': ['ReEng'],
                        'suspected_asr_variants': [], 'confidence_grade': 'high', 'evidence_indices': [1],
                    }],
                }
                if n == 1
                else {
                    'title': '合同确认',
                    'topics': ['合同'],
                    'summary_bullets': [{'text': '对方明天回复', 'evidence_indices': [2]}],
                    'participants': [], 'decisions': [],
                    'commitments': [{
                        'promisor': 'spk:unknown', 'promisee': 'spk:self', 'direction': 'i_owe',
                        'what': '明天回复结果', 'due_raw': '明天', 'confidence_grade': 'high', 'evidence_indices': [2],
                    }],
                    'action_items': [{
                        'title': '跟进回复', 'owner_ref': 'spk:unknown', 'owner_name': None, 'due_raw': '明天',
                        'priority_hint': 'normal', 'confidence_grade': 'high', 'evidence_indices': [2],
                    }],
                    'open_questions': [], 'entities': [],
                }
            )
        )
        ext = l2.extract_scene_l2(bundle, llm_client=mock_work, tz_offset_min=480)
        self.assertEqual(len(mock_work.calls), 2)
        self.assertEqual(len(ext['commitments']), 2)
        # First commitment had wrong 'owed_to_me' from LLM -> deterministically fixed to 'i_owe'
        self.assertEqual(ext['commitments'][0]['direction'], 'i_owe')
        # The second one cites an unknown voice: owed_to_me, less confidence, and it needs confirming
        self.assertEqual(ext['commitments'][1]['direction'], 'owed_to_me')
        self.assertEqual(ext['commitments'][1]['display_tier'], 'confirm')
        self.assertLess(ext['commitments'][1]['confidence'], 0.75)
        self.assertEqual(ext['action_items'][0]['display_tier'], 'confirm')
        self.assertFalse(ext['l3_handoff']['exportable'])
        self.assertIn('contains_unredacted_quotes', ext['l3_handoff']['blocked_reasons'])

    def test_days_missed_by_the_sync_are_segmented_later(self) -> None:
        def speak(day: int) -> None:
            t = BASE_UTC_MS + day * 86_400_000
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, start_ms, end_ms, '
                'ts_precision, '
                "text_raw, text_clean, updated_at_ms) VALUES (?, 'desktop_win', 'win', 'mic', ?, ?, 'exact', "
                "'开会', '开会', ?)",
                (f'd{day}', t, t + 5000, t),
            )

        for day in range(4):
            speak(day)
        # No scenes yet: just the latest days, not the whole history
        self.assertEqual(worker.schedule_l1_windows(self.con)['dates'], ['2026-12-09', '2026-12-10'])
        self.assertEqual(worker.schedule_l1_windows(self.con)['dates'], ['2026-12-09', '2026-12-10'])
        for day in (4, 6, 7, 8):
            speak(day)
        self.assertEqual(worker.schedule_l1_windows(self.con)['dates'],
                         ['2026-12-10', '2026-12-11', '2026-12-13', '2026-12-14', '2026-12-15'])
        self.assertEqual(worker.schedule_l1_windows(self.con)['dates'], ['2026-12-14', '2026-12-15'])

    def test_the_model_names_people_by_parts_of_their_label(self) -> None:
        names = {'spk:self': '机主', 'spk:person:laoda': '老大', 'spk:win:2': '说话人 2', 'spk:win:240': '说话人 240',
                 'spk:wincl:6': '电脑说话人 6', 'spk:mobile:iphone:6': '手机说话人 6'}
        for text, want in {
            'spk:win:2': 'spk:win:2',
            '老大': 'spk:person:laoda',
            '疑似:老大': 'spk:person:laoda',
            '机主': 'spk:self',
            '我': 'spk:self',
            '说话人 2 (spk:win:2)': 'spk:win:2',
            '说话人2': 'spk:win:2',
            '240': 'spk:win:240',
            '电脑说话人6': 'spk:wincl:6',
            '说话人待定/spk:win:2': 'spk:win:2',
            '说话人待定': 'spk:unknown',
            'unknown': 'spk:unknown',
            '说话人待定 (spk:unknown)': 'spk:unknown',
            # nobody of the scene, or more than one of them: the words stay
            '对方': '对方',
            '6': '6',
            '说话人2/说话人240': '说话人2/说话人240',
            'spk:win:2 / spk:win:240': 'spk:win:2 / spk:win:240',
        }.items():
            self.assertEqual(l2.resolve_speaker_ref(text, names), want, text)

        t = BASE_UTC_MS
        bundle = {
            'scene_id': 'scn_people',
            'scene_type': 'meeting',
            'start_ms': t,
            'end_ms': t + 60_000,
            'lifecycle': 'sealed',
            'speaker_directory': {ref: {'display_name': name, 'confidence': 0.9} for ref, name in names.items()},
            'sub_windows': [],
            'utterances': [
                {
                    'local_idx': i,
                    'utterance_id': f'p{i}',
                    'start_ms': t + i * 5000,
                    'end_ms': t + i * 5000 + 4000,
                    'channel': 'mic',
                    'effective_speaker_ref': ref,
                    'speaker_interpolated': False,
                    'text_clean': text,
                }
                for i, (ref, text) in enumerate(
                    (('spk:person:laoda', '就定二档报价方案，按这个来做'), ('spk:win:2', '好的我下午把报价表发出来')), 1
                )
            ],
        }
        grade = {'confidence_grade': 'high', 'modality': 'binding_decision'}
        llm = _MockInkling(
            lambda *_: {
                'title': '报价',
                'topics': ['报价'],
                'summary_bullets': [],
                'participants': [],
                'entities': [],
                'decisions': [
                    {
                        'statement': '采用二档报价',
                        'rationale': None,
                        'decided_by': ['老大', '说话人2', '老大'],
                        'scope': '报价',
                        'evidence_indices': [1],
                        **grade,
                    }
                ],
                'commitments': [
                    {
                        'promisor': '说话人2',
                        'promisee': '团队',
                        'direction': 'third_party',
                        'what': '发报价表',
                        'due_raw': None,
                        'evidence_indices': [2],
                        **grade,
                    }
                ],
                'action_items': [
                    {
                        'title': '发报价表',
                        'owner_ref': '2',
                        'owner_name': None,
                        'due_raw': None,
                        'priority_hint': 'normal',
                        'evidence_indices': [2],
                        **grade,
                    }
                ],
                'open_questions': [
                    {'question': '报价表发给谁', 'owner_ref': '说话人 2', 'evidence_indices': [2], **grade}
                ],
            }
        )
        ext = l2.extract_scene_l2(bundle, llm_client=llm, tz_offset_min=480)
        self.assertEqual(ext['decisions'][0]['decided_by'], ['spk:person:laoda', 'spk:win:2'])
        self.assertEqual((ext['commitments'][0]['promisor'], ext['commitments'][0]['promisee']), ('spk:win:2', '团队'))
        self.assertEqual(
            (ext['action_items'][0]['owner_ref'], ext['open_questions'][0]['owner_ref']), ('spk:win:2', 'spk:win:2')
        )

    def test_worker_backoff_vocab_promotion_speaker_rename_and_late_isolation(self) -> None:
        # Morning scene (10:00Z) & Afternoon scene (15:00Z)
        self._add_utt('m1', 100, 5, '我们确认 ReEng项目 下周三发布', ch='mic', spk_id='win:1', spk_ref='spk:self')
        self._add_utt('m2', 110, 5, '好，我周二前完成压测', ch='sys', spk_id='win:2', spk_ref='spk:win:2')
        self._add_utt(
            'a1', 5 * 3600, 5, '下午继续讨论 ReEng项目 部署细节', ch='mic', spk_id='win:1', spk_ref='spk:self'
        )
        self._add_utt('a2', 5 * 3600 + 10, 5, '我今天提交配置', ch='sys', spk_id='win:2', spk_ref='spk:win:2')
        self.con.commit()

        l1_res = worker.schedule_l1_windows(
            self.con, dates=['2026-12-07'], now_ms=BASE_UTC_MS + 10 * 3600 * 1000, enqueue_l2=True
        )
        self.assertEqual(l1_res['total_scenes'], 2)

        # Simulate a busy screen source: 4 files in pending-transcriptions -> worker must defer with 30s backoff!
        for i in range(4):
            with open(os.path.join(self.pending_dir, f'p{i}.wav'), 'w', encoding='utf-8') as f:
                f.write('busy')

        mock_llm = _MockInkling(
            lambda sname, prompt, n: {
                'title': '项目部署沟通',
                'topics': ['ReEng项目'],
                'summary_bullets': [{'text': '确认部署排期', 'evidence_indices': [1]}],
                'participants': [
                    {'speaker_ref': 'spk:self', 'display_name': '我', 'role_hint': None, 'confidence_grade': 'high'},
                    {
                        'speaker_ref': 'spk:win:2', 'display_name': '说话人 2', 'role_hint': None,
                        'confidence_grade': 'high',
                    },
                ],
                'decisions': [{
                    'statement': '采用单槽异步方案', 'rationale': None, 'decided_by': ['spk:self'],
                    'scope': 'ReEng项目', 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
                'commitments': [{
                    'promisor': 'spk:win:2', 'promisee': 'spk:self', 'direction': 'owed_to_me',
                    'what': '完成压测与配置', 'due_raw': '明天', 'confidence_grade': 'high', 'evidence_indices': [2],
                }],
                'action_items': [], 'open_questions': [],
                'entities': [{
                    'kind': 'project', 'canonical_name': 'ReEng项目', 'surface_forms': ['ReEng项目'],
                    'suspected_asr_variants': [], 'confidence_grade': 'high', 'evidence_indices': [1],
                }],
            }
        )

        w_busy = worker.run_worker_once(
            self.con, llm_client=mock_llm, pending_dir=self.pending_dir, now_ms=BASE_UTC_MS + 10 * 3600 * 1000
        )
        self.assertEqual(w_busy['done'], 0)
        self.assertEqual(w_busy['deferred'], 2)
        self.assertEqual(len(mock_llm.calls), 0)

        # Clear pending-transcriptions & advance past 30s backoff -> both L2 jobs finish
        for fn in os.listdir(self.pending_dir):
            os.remove(os.path.join(self.pending_dir, fn))
        w_ok = worker.run_worker_once(
            self.con, llm_client=mock_llm, pending_dir=self.pending_dir,
            now_ms=BASE_UTC_MS + 10 * 3600 * 1000 + 35_000,
        )
        self.assertEqual(w_ok['done'], 2)
        self.assertEqual(len(mock_llm.calls), 2)

        # Vocab candidate appeared in 2 scenes -> auto-promoted to 'pending_review'!
        voc = sq.query_vocab_candidates(self.con, status='pending_review')
        self.assertEqual(voc['count'], 1)
        self.assertEqual(voc['candidates'][0]['canonical_term'], 'ReEng项目')

        # Rename speaker spk:win:2 -> 赵六 (zero L1/L2 recompute, immediately projected in queries!)
        sdb.rename_speaker(self.con, 'spk:win:2', '赵六')
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM job_queue WHERE status IN ('queued','deferred')").fetchone()[0], 0
        )
        radar = sq.query_commitments_radar(self.con, direction='owed_to_me', person='赵六')
        self.assertEqual(radar['commitments_count'], 2)
        self.assertEqual(radar['commitments'][0]['promisor_name'], '赵六')

        # Review L2 item override + stale_after_transcript_update detection
        sid_morning = radar['commitments'][1]['scene_id']
        sdb.apply_user_override(
            self.con, op_type='review_l2_item', target_scene_id=sid_morning,
            payload={'item_id': 'cmt_01', 'review_state': 'confirmed', 'status': 'done'},
        )
        # Re-open commitments shows only 1 remaining open item
        self.assertEqual(sq.query_commitments_radar(self.con, status='open')['commitments_count'], 1)

        # Mutate underlying transcript to verify stale_after_transcript_update flag
        self.con.execute("UPDATE l0_utterances SET text_clean = '改后的文本' WHERE utterance_id = 'm2'")
        self.con.commit()
        det_m = sq.query_scene_detail(self.con, sid_morning)
        self.assertTrue(det_m['l2']['commitments'][0].get('stale_after_transcript_update'))

        # Late-arriving morning audio leaves afternoon scene untouched
        sid_afternoon = radar['commitments'][0]['scene_id']
        aft_before = self.con.execute(
            'SELECT updated_at_ms FROM l1_scenes WHERE scene_id=?', (sid_afternoon,)
        ).fetchone()[0]
        self._add_utt('m_late', 115, 4, '补录一句早晨的备注', ch='mic', spk_id='win:1', spk_ref='spk:self')
        self.con.commit()
        worker.schedule_l1_windows(
            self.con, dates=['2026-12-07'], now_ms=BASE_UTC_MS + 11 * 3600 * 1000, enqueue_l2=False
        )
        aft_after = self.con.execute(
            'SELECT updated_at_ms FROM l1_scenes WHERE scene_id=?', (sid_afternoon,)
        ).fetchone()[0]
        self.assertEqual(aft_before, aft_after)

    def _solo_scene(self) -> str:
        self._add_utt('memo', 100, 10, '记一下明天下午整理一下客户方案和季度复盘材料发给团队评审')
        self.con.commit()
        worker.schedule_l1_windows(self.con, dates=['2026-12-07'], now_ms=BASE_UTC_MS + 3_600_000, enqueue_l2=False)
        return str(self.con.execute('SELECT scene_id FROM l1_scenes').fetchone()[0])

    def test_failed_l2_is_not_requeued_every_tick(self) -> None:
        from unittest import mock

        sid = self._solo_scene()
        clock = [BASE_UTC_MS + 3_600_000]

        def failed() -> int:
            return self.con.execute("SELECT COUNT(*) FROM job_queue WHERE status = 'failed'").fetchone()[0]

        def boom(*_a):
            raise RuntimeError('HTTP Error 400')

        llm = _MockInkling(boom)

        def run_hours(hours: float) -> None:
            for _ in range(int(hours * 6)):  # one tick every 10 minutes, like the scheduled task
                clock[0] += 600_000
                worker.schedule_l1_windows(self.con, dates=['2026-12-07'], now_ms=clock[0])
                worker.run_worker_once(self.con, llm_client=llm, pending_dir=self.pending_dir, now_ms=clock[0])

        with mock.patch.object(sdb, '_now_ms', side_effect=lambda: clock[0]):
            run_hours(48)
            self.assertGreaterEqual(failed(), 3)  # an outage still heals by itself
            self.assertLessEqual(failed(), 6)  # 50 minutes a round without the pause: more than 50
            self.assertLessEqual(len(llm.calls), 30)

            # New content is a new input: it does not wait for the old one's pause
            before = failed()
            self.con.execute("UPDATE l0_utterances SET text_clean = text_clean || '，另外补充报价单' ")
            self.con.commit()
            res = worker.schedule_l1_windows(self.con, dates=['2026-12-07'], now_ms=clock[0])
            queued = self.con.execute(
                "SELECT COUNT(*) FROM job_queue WHERE status = 'queued' AND target_key = ?", (sid,),
            ).fetchone()[0]
            self.assertEqual((res['total_l2_queued'], queued, failed()), (1, 1, before))

    def _run_l2_job(self, *, now_ms: int, handler) -> sqlite3.Row:
        worker.run_worker_once(
            self.con, llm_client=_MockInkling(handler), pending_dir=self.pending_dir, now_ms=now_ms,
        )
        return self.con.execute("SELECT * FROM job_queue WHERE job_type = 'l2_extract'").fetchone()

    def test_a_job_interrupted_by_a_reboot_runs_again(self) -> None:
        self._solo_scene()
        worker.schedule_l1_windows(self.con, dates=['2026-12-07'], now_ms=BASE_UTC_MS + 3_600_000)

        def interrupt(attempts: int) -> None:
            self.con.execute("UPDATE job_queue SET status = 'running', attempts = ?", (attempts,))
            self.con.commit()

        interrupt(0)
        job = self._run_l2_job(now_ms=BASE_UTC_MS + 3_700_000, handler=lambda *_a: {'title': '报价方案'})
        self.assertEqual((job['status'], job['attempts']), ('done', 1))

        # One that takes the process down every time is given up like any other failure
        interrupt(worker.MAX_ATTEMPTS - 1)
        job = self._run_l2_job(now_ms=BASE_UTC_MS + 3_800_000, handler=lambda *_a: {'title': '报价方案'})
        self.assertEqual((job['status'], job['last_error']), ('failed', 'interrupted'))

    def test_waiting_for_the_asr_does_not_use_up_the_attempts(self) -> None:
        def boom(*_a):
            raise RuntimeError('timed out')

        self._solo_scene()
        now = BASE_UTC_MS + 3_600_000
        worker.schedule_l1_windows(self.con, dates=['2026-12-07'], now_ms=now)
        for i in range(4):
            open(os.path.join(self.pending_dir, f'{i}.wav'), 'w').close()
        for _ in range(worker.MAX_ATTEMPTS):
            now += 600_000
            job = self._run_l2_job(now_ms=now, handler=boom)
        self.assertEqual((job['status'], job['attempts']), ('deferred', 0))
        self.assertIn('asr_busy', job['last_error'])

        for i in range(4):
            os.remove(os.path.join(self.pending_dir, f'{i}.wav'))
        states = []
        for _ in range(worker.MAX_ATTEMPTS):
            now += 600_000
            states.append(self._run_l2_job(now_ms=now, handler=boom)['status'])
        self.assertEqual(states, ['deferred'] * (worker.MAX_ATTEMPTS - 1) + ['failed'])

    def test_llm_http_error_keeps_the_server_reason(self) -> None:
        import io
        import urllib.error
        from unittest import mock

        from semantic import llm_client as lc

        body = json.dumps({'error': {'code': 400, 'message': 'request (29158 tokens) exceeds the available context'}})
        for raw, want in ((body, 'request (29158 tokens) exceeds'), ('plain text', 'plain text'), ('', '400')):
            err = urllib.error.HTTPError('http://x', 400, 'Bad Request', {}, io.BytesIO(raw.encode()))
            client = lc.InklingClient(url='http://127.0.0.1:8080/v1/chat/completions', api_key='test')
            with mock.patch('urllib.request.urlopen', side_effect=err), self.assertRaises(lc.LLMRequestError) as ctx:
                client.extract_json(system_prompt='s', user_prompt='u', schema_name='x', json_schema={'type': 'object'})
            self.assertIn(want, str(ctx.exception))

    def _l2_row(self, sid: str, mode: str, title: str, at_ms: int, **items) -> dict:
        status = 'ok' if mode == 'default' else mode
        return {
            'schema_version': 'l2.v1', 'scene_id': sid, 'l2_cache_key': f'sha256:{mode}-{at_ms}',
            'extraction_mode': mode, 'extraction_status': status, 'title': title, 'topics': [title],
            'provenance': {'model_id': 'm', 'prompt_version': 'p'}, 'generated_at_ms': at_ms,
            'l3_handoff': {'exportable': False}, **items,
        }

    def _active_modes(self, sid: str) -> list[str]:
        return [r[0] for r in self.con.execute(
            'SELECT extraction_mode FROM l2_extractions WHERE scene_id = ? AND is_active = 1 ORDER BY 1', (sid,),
        )]

    def test_scene_type_change_leaves_one_active_extraction(self) -> None:
        sid = self._solo_scene()
        bundle = sdb.load_scene_bundle(self.con, sid)
        t = BASE_UTC_MS + 3_600_000
        sdb.persist_l2_extraction(self.con, bundle, self._l2_row(sid, 'default', '会议版本', t))
        sdb.persist_l2_extraction(self.con, bundle, self._l2_row(sid, 'media_notes_on_demand', '笔记', t + 1))
        sdb.persist_l2_extraction(self.con, bundle, self._l2_row(sid, 'commentary_only', '批注版本', t + 2))
        self.assertEqual(self._active_modes(sid), ['commentary_only', 'media_notes_on_demand'])
        fts = [r[0] for r in self.con.execute('SELECT extraction_mode FROM l2_extractions_fts ORDER BY 1')]
        self.assertEqual(fts, ['commentary_only', 'media_notes_on_demand'])

        # A job queued while the scene was media extracts what the scene is now (a solo memo)
        sdb.enqueue_job(self.con, job_type='l2_extract', target_key=sid, payload={'extraction_mode': 'commentary_only'})
        self.con.commit()
        llm = _MockInkling(lambda *_a: {'title': '备忘', 'topics': [], 'summary_bullets': [], 'action_items': []})
        worker.run_worker_once(self.con, llm_client=llm, pending_dir=self.pending_dir, now_ms=t + 3)
        self.assertEqual([c['schema_name'] for c in llm.calls], ['l2_solo_memo'])
        self.assertEqual(self._active_modes(sid), ['default', 'media_notes_on_demand'])

    def test_repair_active_l2_lists_first_then_redistills(self) -> None:
        from semantic import l3_engine as l3

        sid = self._solo_scene()
        bundle = sdb.load_scene_bundle(self.con, sid)
        t = BASE_UTC_MS + 3_600_000
        question = {
            'item_id': 'qst_01', 'question': '旧会议里的问题', 'raised_by': 'spk:self', 'status': 'open',
            'scope': None, 'confidence': 0.9, 'display_tier': 'auto', 'evidence': [], 'review_state': 'unreviewed',
        }
        meeting = self._l2_row(sid, 'default', '会议版本', t, open_questions=[question])
        sdb.persist_l2_extraction(self.con, bundle, meeting)
        sdb.persist_l2_extraction(self.con, bundle, self._l2_row(sid, 'commentary_only', '批注版本', t + 1))
        # The state older versions left behind: both active, facts distilled from the meeting extraction
        self.con.execute('UPDATE l2_extractions SET is_active = 1')
        self.con.execute("UPDATE l1_scenes SET scene_type = 'media_consumption', has_user_commentary = 1")
        self.con.commit()
        l3.distill_l3_memory(self.con, scene_ids=[sid], now_ms=t + 2)

        def facts() -> int:
            return self.con.execute("SELECT COUNT(*) FROM memory_facts WHERE status = 'active'").fetchone()[0]

        self.assertEqual(facts(), 1)
        dry = sdb.repair_active_l2(self.con)
        self.assertEqual([(s['scene_id'], s['keep']['title'], s['drop'][0]['title']) for s in dry['scenes']],
                         [(sid, '批注版本', '会议版本')])
        self.assertEqual(dry['scenes'][0]['active_facts'], {'open_question': 1})
        self.assertEqual((self._active_modes(sid), facts()), (['commentary_only', 'default'], 1))

        self.assertEqual(sdb.repair_active_l2(self.con, dry_run=False, scene_ids=['other'])['scenes'], [])
        sdb.repair_active_l2(self.con, dry_run=False, now_ms=t + 3)
        self.assertEqual((self._active_modes(sid), facts()), (['commentary_only'], 0))
        self.assertEqual(sdb.repair_active_l2(self.con)['scenes'], [])

    def test_plan_a_priority_fastpath_tombstone_guard_and_time_budget(self) -> None:
        # 1. Seed 10 ambient_noise scenes, 1 trivial <15 char solo fragment, 1 substantive solo_memo,
        #    and 1 recent call (meeting-priority). Verify layered priorities and Plan A two-channel draining!
        base_s = 1000
        for idx in range(10):
            self._add_utt(f'n{idx}', base_s + idx * 400, 1.5, '嗯', ch='mic', spk_id='win:1', spk_ref='spk:self')
        # Trivial short fragment (<15 chars, no memo/action trigger) -> fastpath priority 5
        self._add_utt('triv1', base_s + 5000, 3, '哎呀等一下哦', ch='mic', spk_id='win:1', spk_ref='spk:self')
        # Substantive solo memo (>15 chars) -> lower LLM priority (42)
        self._add_utt(
            'memo1', base_s + 6000, 10, '记一下明天下午整理一下客户方案和季度复盘材料发给团队评审', ch='mic',
            spk_id='win:1', spk_ref='spk:self',
        )
        # Recent two-way call (later in time, so FIFO would run it LAST, but Plan A runs it FIRST!)
        self._add_utt(
            'c1', base_s + 7000, 6, '我们现在评审一下下周上线方案的详细排期', ch='mic', spk_id='win:1',
            spk_ref='spk:self',
        )
        self._add_utt(
            'c2', base_s + 7010, 6, '好的我周三前提交接口压测报告', ch='sys', spk_id='win:2', spk_ref='spk:win:2'
        )
        self.con.commit()

        now_ms = BASE_UTC_MS + 10 * 3600 * 1000
        worker.schedule_l1_windows(self.con, dates=['2026-12-07'], now_ms=now_ms, enqueue_l2=True)

        # Also insert a manually tombstoned scene with a queued job to test worker tombstone guard
        dead_sid = 'scn_dead_tombstone_test'
        self.con.execute(
            "INSERT INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, speech_ms, spans_midnight, "
            "lifecycle, tx_state, scene_type, scene_type_confidence, primary_device_id, tracks_json, "
            "sub_windows_json, meta_json, governance_json, l1_cache_key, l1_content_hash, l1_rule_ver, updated_at_ms) "
            "VALUES (?, '2026-12-07', ?, ?, 1000, 0, 'tombstoned', 'complete', 'meeting', 0.9, 'win', '[]', '[]', "
            "'{}', '{}', 'k', 'h', 'v', ?)",
            (dead_sid, BASE_UTC_MS, BASE_UTC_MS + 1000, now_ms),
        )
        sdb.enqueue_job(self.con, job_type='l2_extract', target_key=dead_sid, priority=1)
        self.con.commit()

        # Check layered priorities: call < solo_memo, ambient_noise == 5
        prio_by_type = {
            r['scene_type']: r['priority']
            for r in self.con.execute(
                "SELECT s.scene_type, MIN(j.priority) AS priority "
                "FROM job_queue j JOIN l1_scenes s ON s.scene_id = j.target_key "
                "WHERE j.job_type = 'l2_extract' AND s.lifecycle != 'tombstoned' GROUP BY s.scene_type"
            ).fetchall()
        }
        self.assertEqual(prio_by_type.get('ambient_noise'), 5)
        self.assertLess(prio_by_type['call'], prio_by_type['solo_memo'])

        call_order = []

        def _handler(sname, prompt, n):
            call_order.append(sname)
            if sname == 'l2_solo_memo':
                return {
                    'title': '季度复盘备忘',
                    'topics': ['复盘'],
                    'summary_bullets': [{'text': '整理客户方案和复盘材料', 'evidence_indices': [1]}],
                    'action_items': [],
                    'entities': [],
                }
            return {
                'title': '上线排期评审',
                'topics': ['上线排期'],
                'summary_bullets': [{'text': '评审下周上线排期', 'evidence_indices': [1]}],
                'participants': [],
                'decisions': [],
                'commitments': [],
                'action_items': [],
                'open_questions': [],
                'entities': [],
            }

        mock_llm = _MockInkling(_handler)
        # Plan A time-budget mode with max_jobs=1 (1 LLM job cap) must STILL drain ALL 10+ zero-LLM fastpath
        # jobs AND skip the tombstoned job AND pick the high-priority call BEFORE the solo_memo!
        res = worker.run_worker_once(
            self.con,
            llm_client=mock_llm,
            max_jobs=1,
            time_budget_sec=60.0,
            max_fast_jobs=100,
            now_ms=now_ms,
            enqueue_l3=False,
        )
        self.assertEqual(res['skipped_tombstoned'], 1)
        self.assertGreaterEqual(res['fast_done'], 10)
        self.assertEqual(res['llm_done'], 1)
        self.assertTrue(res['budget_exhausted'])
        self.assertEqual(call_order, ['l2_work_scene'])

        # Next tick finishes the remaining solo_memo
        res2 = worker.run_worker_once(
            self.con,
            llm_client=mock_llm,
            max_jobs=5,
            time_budget_sec=60.0,
            max_fast_jobs=100,
            now_ms=now_ms,
            enqueue_l3=False,
        )
        self.assertEqual(res2['llm_done'], 1)
        self.assertEqual(call_order, ['l2_work_scene', 'l2_solo_memo'])

    def test_long_meeting_dedup_overlap_bullet_fallback_local_index_and_half_split(self) -> None:
        # Build 120 utterances across two heavily overlapping sub_windows ([1..80] and [40..120])
        utts = [
            {
                'local_idx': i,
                'utterance_id': f'u_m_{i}',
                'start_ms': BASE_UTC_MS + i * 5000,
                'end_ms': BASE_UTC_MS + i * 5000 + 3000,
                'ts_precision': 'exact',
                'channel': 'mic',
                'effective_speaker_ref': 'spk:self' if i % 2 == 1 else 'spk:win:2',
                'text_clean': f'第{i}句关于通用产品与AI拆分KPI考核指标的详细讨论内容。',
                'track_role': 'primary',
                'probable_echo': False,
            }
            for i in range(1, 121)
        ]
        bundle = {
            'scene_id': 'scn_long_gap_fix', 'scene_type': 'meeting', 'lifecycle': 'sealed', 'start_ms': BASE_UTC_MS,
            'end_ms': BASE_UTC_MS + 700_000,
            'speech_ms': 400_000,
            'sub_windows': [
                {'win_idx': 0, 'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 400_000, 'utt_idx_range': [1, 80]},
                {
                    'win_idx': 1, 'start_ms': BASE_UTC_MS + 200_000, 'end_ms': BASE_UTC_MS + 700_000,
                    'utt_idx_range': [40, 120],
                },
            ],
            'speaker_directory': {'spk:self': {'display_name': '机主', 'is_self': True}},
            'utterances': utts,
        }

        import re as _re
        seen_ranges: list[tuple[int, int]] = []
        failed_once = {'done': False}

        def _handler(_sname: str, prompt: str, _n: int) -> dict:
            nums = [int(x) for x in _re.findall(r'^\[(\d+)\]', prompt, _re.M)]
            lo, hi = min(nums), max(nums)
            seen_ranges.append((lo, hi))
            # Chunk starting at 1: normal summary bullet
            if lo == 1:
                return {
                    'title': '通用产品与KPI讨论',
                    'topics': ['KPI'],
                    'summary_bullets': [{'text': '开场讨论绩效系统定位', 'evidence_indices': [lo, lo + 1]}],
                    'participants': [], 'decisions': [], 'commitments': [],
                    'action_items': [], 'open_questions': [], 'entities': [],
                }
            # Simulate timeout on full chunk starting in middle -> must automatically half-split and recover!
            if len(nums) >= 24 and not failed_once['done']:
                failed_once['done'] = True
                raise l2.LLMRequestError('simulated chunk timeout')
            # Second-half chunk: omit summary_bullets AND mistakenly return 1-based local index [1, 2]!
            if lo >= 81:
                return {
                    'title': '',
                    'topics': [],
                    'summary_bullets': [],  # omitted by LLM!
                    'participants': [],
                    'decisions': [{
                        'statement': '采用自上而下年度目标AI拆解方案',
                        'rationale': None, 'decided_by': ['spk:self'], 'scope': None,
                        'confidence_grade': 'high',
                        'evidence_indices': [1, 2],  # local 1-based slip -> must remap to [lo, lo+1]!
                    }],
                    'commitments': [], 'action_items': [], 'open_questions': [], 'entities': [],
                }
            return {
                'title': '',
                'topics': [],
                'summary_bullets': [{'text': f'中段讨论覆盖 {lo}-{hi}', 'evidence_indices': [lo]}],
                'participants': [], 'decisions': [], 'commitments': [],
                'action_items': [], 'open_questions': [], 'entities': [],
            }

        mock_llm = _MockInkling(_handler)
        ext = l2.extract_scene_l2(bundle, llm_client=mock_llm, tz_offset_min=480)
        self.assertEqual(ext['extraction_status'], 'ok')
        self.assertTrue(failed_once['done'])
        # Overlap [40..80] between sub_window 0 and sub_window 1 must NOT be re-sent as duplicate chunk
        self.assertFalse(any(lo == 40 for lo, _ in seen_ranges), f'redundant overlap chunk found: {seen_ranges}')
        # Verify final segment [81..120] produced a grounded fallback summary_bullet with remapped u_m_81+ (NOT u_m_1!)
        late_bullets = [
            b for b in ext['summary_bullets']
            if any(int(r['utterance_id'].split('_')[-1]) >= 81 for r in b.get('evidence_refs') or [])
        ]
        self.assertGreaterEqual(len(late_bullets), 1, f'expected late chunk bullet coverage: {ext["summary_bullets"]}')
        self.assertTrue(any('年度目标AI拆解' in b['text'] for b in late_bullets))

    def test_llm_reasoning_effort_title_filter_and_mega_meeting_priority(self) -> None:
        from unittest import mock

        from semantic import llm_client as lc

        # 1. Default InklingClient injects reasoning_effort='low' + chat_template_kwargs
        captured: list[dict] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({
                    'model': 'inkling-2-mini',
                    'choices': [{'message': {'content': '{"ok": true}'}, 'finish_reason': 'stop'}],
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5},
                }).encode('utf-8')

        def _fake_urlopen(req, timeout=30):
            captured.append(json.loads(req.data.decode('utf-8')))
            return _FakeResp()

        with mock.patch('urllib.request.urlopen', side_effect=_fake_urlopen):
            client = lc.InklingClient(url='http://127.0.0.1:8080/v1/chat/completions', api_key='test')
            client.extract_json(system_prompt='s', user_prompt='u', schema_name='x', json_schema={'type': 'object'})
            qwen_client = lc.InklingClient(
                url='http://127.0.0.1:8080/v1/chat/completions',
                model='qwen3.5-9b',
                api_key='test',
                cfg={'llm_reasoning_effort': 'default', 'llm_chat_template_kwargs': {'enable_thinking': False}},
            )
            qwen_client.extract_json(
                system_prompt='s', user_prompt='u', schema_name='x', json_schema={'type': 'object'}
            )

        self.assertEqual(captured[0]['reasoning_effort'], 'low')
        self.assertEqual(captured[0]['chat_template_kwargs'], {'reasoning_effort': 'low'})
        self.assertNotIn('reasoning_effort', captured[1])
        self.assertEqual(captured[1]['chat_template_kwargs'], {'enable_thinking': False})

        # 2. _pick_merged_title skips generic '子窗 #1/18 会议摘要' placeholder
        self.assertEqual(
            l2._pick_merged_title([
                {'title': '子窗 #1/18 会议摘要'},
                {'title': '相机博物馆与海外独立站运营讨论'},
            ]),
            '相机博物馆与海外独立站运营讨论',
        )

        # 3. compute_l2_priority ranks normal recent meeting (15) ahead of mega meeting >=600 utts (20)
        now_ms = BASE_UTC_MS + 3_600_000
        short_mtg = {'scene_type': 'meeting', 'end_ms': now_ms - 60_000, 'utterances': [{'text_clean': 'x'}] * 50}
        mega_mtg = {'scene_type': 'meeting', 'end_ms': now_ms - 60_000, 'utterances': [{'text_clean': 'x'}] * 650}
        chat = {
            'scene_type': 'in_person_chat', 'end_ms': now_ms - 60_000,
            'utterances': [{'text_clean': '讨论内容较长'}] * 15,
        }
        self.assertEqual(sdb.compute_l2_priority(short_mtg, now_ms=now_ms), 15)
        self.assertEqual(sdb.compute_l2_priority(mega_mtg, now_ms=now_ms), 20)
        self.assertEqual(sdb.compute_l2_priority(chat, now_ms=now_ms), 22)

    def _work_bundle(self, utts: list[dict], *, sub_windows: list[dict] | None = None) -> dict:
        return {
            'scene_id': 'scn_p2', 'scene_type': 'meeting', 'lifecycle': 'sealed',
            'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 3_600_000,
            'speaker_directory': {
                'spk:self': {'display_name': '我', 'is_self': True, 'confidence': 0.9},
                'spk:person:yg': {'display_name': '杨过', 'is_self': False, 'confidence': 0.9},
                'spk:unknown': {'display_name': '说话人待定', 'is_self': False, 'confidence': 0.0},
            },
            'sub_windows': sub_windows or [],
            'utterances': utts,
        }

    @staticmethod
    def _line(idx: int, off_s: float, text: str, spk: str = 'spk:person:yg', chunk: int | None = None) -> dict:
        u = {
            'local_idx': idx, 'utterance_id': f'u{idx}', 'start_ms': BASE_UTC_MS + int(off_s * 1000),
            'end_ms': BASE_UTC_MS + int(off_s * 1000) + 2000, 'channel': 'mic', 'device_id': 'win',
            'effective_speaker_ref': spk, 'speaker_interpolated': False, 'text_clean': text,
        }
        if chunk is not None:
            u['audio_chunk_id'] = chunk
        return u

    @staticmethod
    def _empty(**over) -> dict:
        base = {
            'title': '绩效考核会', 'topics': ['绩效考核'], 'summary_bullets': [], 'participants': [], 'decisions': [],
            'commitments': [], 'action_items': [], 'open_questions': [], 'entities': [],
        }
        base.update(over)
        return base

    def test_spoken_deadlines_become_the_day_and_hour_they_name(self) -> None:
        wed_2pm = BASE_UTC_MS + 2 * 86_400_000 + 6 * 3_600_000  # Wednesday 2026-12-09 14:00 +08:00
        cases = {
            '今晚8点': '2026-12-09T20:00:00+08:00',
            '今晚八点半': '2026-12-09T20:30:00+08:00',
            '明晚': '2026-12-10',
            '明早9点': '2026-12-10T09:00:00+08:00',
            '大后天': '2026-12-12',
            '下星期三': '2026-12-16',
            '下礼拜三': '2026-12-16',
            '下个星期三': '2026-12-16',
            '下下周一': '2026-12-21',
            '上周五': '2026-12-04',
            '这周五': '2026-12-11',
            '周二': '2026-12-15',
            '周五下午3点': '2026-12-11T15:00:00+08:00',
            '中午': '2026-12-09',
            '晚上12点': '2026-12-10T00:00:00+08:00',
            '两天之内': '2026-12-11',
            '5点前': '2026-12-09T17:00:00+08:00',
            '下午4点多': '2026-12-09T16:00:00+08:00',
            '25号': '2026-12-25',
            '8号': '2027-01-08',
            '月底之前': '2026-12-31',
            '下个月底': '2027-01-31',
            '12月25号之': '2026-12-25',
            '明天晚一点': '2026-12-10',
            '下周': '2026-12-14',
        }
        got = {raw: l2.normalize_due_date(raw, wed_2pm)[0] for raw in cases}
        self.assertEqual(got, cases)
        for vague in ('未明确', '明确', '到时候', '一两天', '晚一点', '每天', '每天晚上', '这一周', '11月份', '尽快'):
            self.assertEqual(l2.normalize_due_date(vague, wed_2pm), (None, 'fuzzy'), vague)

    def test_p2_modality_filters_examples_opinions_and_third_party_stories(self) -> None:
        utts = [
            self._line(1, 0, '比如说你这个月只干了8天，那18天的标准怎么算'),
            self._line(2, 5, '我觉得考核太复杂了'),
            self._line(3, 10, '人家阿里就是按周考核的'),
            self._line(4, 15, '那就定了，考核表周五前发给大家'),
            self._line(5, 20, '剩下的人怎么排班还没想好？'),
        ]
        dec = {'rationale': None, 'decided_by': ['spk:person:yg'], 'scope': '考核', 'confidence_grade': 'high'}
        raw = self._empty(
            summary_bullets=[{'text': '讨论考核口径', 'evidence_indices': [1, 4]}],
            decisions=[
                {**dec, 'statement': '按8天工作量考核', 'modality': 'hypothetical_example', 'evidence_indices': [1]},
                # labelled binding, but its only evidence opens with an example cue: downgraded
                {**dec, 'statement': '18天标准按比例折算', 'modality': 'binding_decision', 'evidence_indices': [1]},
                {**dec, 'statement': '考核太复杂', 'modality': 'opinion', 'evidence_indices': [2]},
                {**dec, 'statement': '按周考核', 'modality': 'third_party_reference', 'evidence_indices': [3]},
                {**dec, 'statement': '考核表周五前发给大家', 'modality': 'binding_decision', 'evidence_indices': [4]},
            ],
            action_items=[
                {'title': '按8天表考核每个人', 'owner_ref': 'spk:person:yg', 'owner_name': None, 'due_raw': None,
                 'priority_hint': 'normal', 'modality': 'hypothetical_example', 'confidence_grade': 'high',
                     'evidence_indices': [1]},
                {'title': '发考核表', 'owner_ref': 'spk:person:yg', 'owner_name': None, 'due_raw': '周五前',
                 'priority_hint': 'normal', 'modality': 'binding_decision', 'confidence_grade': 'high',
                     'evidence_indices': [4]},
            ],
            open_questions=[
                {'question': '为什么不按周考核', 'owner_ref': None, 'modality': 'third_party_reference',
                    'confidence_grade': 'high', 'evidence_indices': [3]},
                {'question': '剩下的人如何排班', 'owner_ref': None, 'modality': 'exploratory_question',
                    'confidence_grade': 'high', 'evidence_indices': [5]},
            ],
            entities=[
                {'kind': 'project', 'canonical_name': '阿里周考核', 'surface_forms': [], 'suspected_asr_variants': [],
                 'modality': 'third_party_reference', 'confidence_grade': 'high', 'evidence_indices': [3]},
            ],
        )
        ext = l2.extract_scene_l2(self._work_bundle(utts), llm_client=_MockInkling(lambda *_: raw))
        self.assertEqual([d['statement'] for d in ext['decisions']], ['考核表周五前发给大家'])
        self.assertEqual(ext['decisions'][0]['modality'], 'binding_decision')
        self.assertEqual([a['title'] for a in ext['action_items']], ['发考核表'])
        self.assertEqual([q['question'] for q in ext['open_questions']], ['剩下的人如何排班'])
        self.assertEqual(ext['provenance']['modality_filtered'], 6)
        ent = ext['entities'][0]
        self.assertEqual((ent['kind'], ent['vocab_eligible']), ('term', False))
        self.assertEqual(l2.extract_vocab_candidates(self._work_bundle(utts), ext), [])
        self.assertTrue(ext['provenance']['prompt_version'].endswith('v1.1'))

    def test_p2_unknown_speaker_decisions_and_questions_are_suppressed(self) -> None:
        utts = [self._line(1, 0, '那就这么定了，下周一上线', spk='spk:unknown'), self._line(2, 5, '下周一上线没问题')]
        mk = {'rationale': None, 'decided_by': [], 'scope': None, 'modality': 'binding_decision',
            'confidence_grade': 'medium'}
        raw = self._empty(
            decisions=[{**mk, 'statement': '下周一上线', 'evidence_indices': [1]},
                       {**mk, 'statement': '确认下周一上线', 'evidence_indices': [2]}],
            open_questions=[{'question': '上线后谁值班', 'owner_ref': None, 'modality': 'exploratory_question',
                             'confidence_grade': 'medium', 'evidence_indices': [1]}],
        )
        ext = l2.extract_scene_l2(self._work_bundle(utts), llm_client=_MockInkling(lambda *_: raw))
        unknown, known = ext['decisions']
        self.assertEqual(unknown['display_tier'], 'suppressed')
        self.assertLess(unknown['confidence'], 0.45)
        self.assertEqual((known['display_tier'], known['confidence']), ('confirm', 0.68))
        self.assertEqual(ext['open_questions'][0]['display_tier'], 'suppressed')

    def test_p2_long_meeting_chunks_see_previous_context_and_keep_hard_cuts_together(self) -> None:
        utts = [self._line(i, i * 3, f'第{i}句') for i in range(1, 301)]
        utts[134] = self._line(135, 135 * 3, '比如说你这个月只干了8天，那18天的标准怎么算')
        # hard cut straddling the 140-line chunk limit: same chunk, 0 ms gap, dangling "是"
        utts[139] = {**self._line(140, 420, '我考核的维度依然是。', chunk=7), 'end_ms': BASE_UTC_MS + 422_000}
        utts[140] = {**self._line(141, 422, '8天的表就是你完没完成。', spk='spk:unknown', chunk=7),
            'start_ms': BASE_UTC_MS + 422_000}
        mock = _MockInkling(lambda *_: self._empty(summary_bullets=[]))
        l2.extract_scene_l2(self._work_bundle(utts), llm_client=mock)
        self.assertGreaterEqual(len(mock.calls), 3)
        first, second = mock.calls[0]['user_prompt'], mock.calls[1]['user_prompt']
        self.assertNotIn('前文·仅参考', first)
        self.assertIn('[141]', first)  # both halves of the hard cut stay in chunk 1
        self.assertIn('(接上句) 8天的表就是你完没完成', first)
        self.assertNotIn('[141]', second)
        # chunk 2 gets read-only lines from chunk 1, a topic note and the open example from line 135
        self.assertEqual(second.count('[前文·仅参考，禁止引用与抽取]'), l2.CONTEXT_OVERLAP_UTTS)
        self.assertIn('8天的表就是你完没完成', second.split('[142]')[0])
        self.assertIn('上一子窗议题：绩效考核会', second)
        self.assertIn('比如说你这个月只干了8天', second.split('[142]')[0])

    def test_titles_name_the_subject_instead_of_the_prompt_window(self) -> None:
        topics = ['碎片化讨论', '请假申请与日期', '进货发票/贸易', '成交与价格', '平台退出与报销/进项']
        from_topics = '请假申请与日期、进货发票/贸易、成交与价格'
        for title, want in (
            ('子窗#1/1 发货/镜头/公司现成物品讨论', '发货/镜头/公司现成物品讨论'),
            ('子窗 #2/3a：预算评审', '预算评审'),
            ('会议室改造讨论', '会议室改造讨论'),
            ('子窗#1/1', from_topics),
            ('子窗 #1/1 会议摘要', from_topics),
            ('会议/通话结构化抽取', from_topics),
            ('solo_memo', from_topics),
        ):
            with self.subTest(title=title):
                self.assertEqual(l2.scene_title({'title': title, 'topics': topics}), want)
        self.assertEqual(l2.scene_title({'title': '子窗#1/1会议摘要', 'topics': []}), '会议摘要')
        self.assertEqual(l2.scene_title({'title': '会议摘要', 'topics': ['长' * 40, '短']}), '长' * 40)

        utts = [self._line(1, 0, '明天的假条我来改'), self._line(2, 5, '好的你改完发我')]
        mock = _MockInkling(lambda *_: self._empty(title='子窗#1/1会议摘要', topics=topics))
        ext = l2.extract_scene_l2(self._work_bundle(utts), llm_client=mock)
        self.assertEqual(ext['title'], from_topics)
        self.assertNotIn('子窗', mock.calls[0]['user_prompt'])  # one window needs no label

        # Rows stored before this are renamed when they are read
        stored = {'extraction_mode': 'default', 'payload_json': json.dumps({**ext, 'title': '子窗#1/1会议摘要'})}
        self.assertEqual(sdb._project_scene_payload([stored], {}, [])['title'], from_topics)

    def test_p2_subwindow_merge_folds_reworded_duplicates_but_not_different_values(self) -> None:
        mk = {'rationale': None, 'decided_by': [], 'scope': None, 'modality': 'binding_decision'}
        merged = l2._merge_subwindow_raw([
            self._empty(decisions=[
                {**mk, 'statement': '考核维度依然是8天的表，看是否完成',
                 'confidence_grade': 'medium', 'evidence_indices': [3]},
                {**mk, 'statement': 'ReEng项目下周三发布', 'confidence_grade': 'high', 'evidence_indices': [4]},
            ]),
            self._empty(decisions=[
                {**mk, 'statement': '考核维度依然是8天的表，即完没完成',
                 'confidence_grade': 'high', 'evidence_indices': [150]},
                {**mk, 'statement': 'ReEng项目下周五发布', 'confidence_grade': 'high', 'evidence_indices': [151]},
                {**mk, 'statement': '考核维度依然是18天的表，看是否完成',
                 'confidence_grade': 'high', 'evidence_indices': [152]},
            ]),
        ])
        stmts = [d['statement'] for d in merged['decisions']]
        self.assertEqual(stmts, [
            '考核维度依然是8天的表，看是否完成', 'ReEng项目下周三发布',
            'ReEng项目下周五发布', '考核维度依然是18天的表，看是否完成',
        ])
        self.assertEqual(merged['decisions'][0]['evidence_indices'], [3, 150])
        self.assertEqual(merged['decisions'][0]['confidence_grade'], 'high')

    def test_p2_vocab_gate_rejects_spoken_quantities_and_single_low_confidence_terms(self) -> None:
        for bad in ('18天整体工作标准', '8天表', '两个人', '3次'):
            self.assertFalse(l2.is_valid_vocab_term(bad), bad)
        for good in ('ReEng项目', '千人千面', 'Inkling-2-Mini', '杨过'):
            self.assertTrue(l2.is_valid_vocab_term(good), good)
        ext = {'extraction_status': 'ok', 'entities': [
            {'kind': 'term', 'canonical_name': '考核口径', 'occurrence_count': 1, 'confidence': 0.68,
                'vocab_eligible': True},
            {'kind': 'term', 'canonical_name': '绩效系统', 'occurrence_count': 2, 'confidence': 0.68,
                'vocab_eligible': True},
            {'kind': 'project', 'canonical_name': 'ReEng项目', 'occurrence_count': 1, 'confidence': 0.9,
                'vocab_eligible': True},
            {'kind': 'term', 'canonical_name': '18天整体工作标准', 'occurrence_count': 3, 'confidence': 0.9,
                'vocab_eligible': True},
        ]}
        self.assertEqual([c['canonical_term'] for c in l2.extract_vocab_candidates({}, ext)], ['绩效系统', 'ReEng项目'])


if __name__ == '__main__':
    unittest.main()
