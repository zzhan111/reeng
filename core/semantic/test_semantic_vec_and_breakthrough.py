"""Tests for semantic vectors, hybrid RRF, the chunking of long meetings, and the pruning of speaker claims."""
from __future__ import annotations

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

import reeng_fts as rfts
import reeng_ingest as ri
import reeng_query as rq
from gateway import context_block as ctx_bus

from semantic import l1_engine as l1
from semantic import l2_engine as l2
from semantic import l3_engine as l3
from semantic import semantic_db as sdb
from semantic import semantic_query as sq
from semantic import semantic_vec as svec
from semantic import speaker_claim as spk_claim

BASE_UTC_MS = 1796601600_000  # 2026-12-07T00:00:00Z


class _ConceptStubEmbedder:
    """Deterministic concept embedder where synonyms share direction without literal keyword overlap."""

    model_id = 'stub-bge-v1'
    dim = 4

    def _encode(self, text: str) -> list[float]:
        t = str(text or '').lower()
        v = [0.05, 0.05, 0.05, 0.05]
        if any(k in t for k in ('报价', '定价', '价格', '费用', '预算')):
            v[0] += 1.0
        if any(k in t for k in ('服务器', '部署', '显卡', '算力')):
            v[1] += 1.0
        if any(k in t for k in ('薪酬', '机密', '工资')):
            v[2] += 1.0
        return v

    def embed_documents(self, texts: list[str], *, batch_size: int = 32) -> list[list[float]]:
        _ = batch_size
        return [self._encode(t) for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return self._encode(query)


class _StubL2LLM:
    model_tag = 'inkling-2-mini'
    backend_tag = 'stub'

    def __init__(self) -> None:
        self.calls: list[str] = []

    def extract_json(self, **kwargs):
        up = str(kwargs.get('user_prompt') or '')
        self.calls.append(up)
        # Extract first [N] index from prompt to test global index mapping
        import re
        nums = [int(m) for m in re.findall(r'\[(\d+)\]', up)]
        ev_idx = nums[-1] if nums else 1
        return {
            'data': {
                'title': '季度报价同步会',
                'topics': ['报价单', '交付'],
                'summary_bullets': [{'text': f'确认二档报价方案（参考 #{ev_idx}）', 'evidence_indices': [ev_idx]}],
                'participants': [
                    {'speaker_ref': 'spk:self', 'display_name': '我', 'role_hint': None, 'confidence_grade': 'high'}
                ],
                'decisions': [{
                    'statement': '采用二档报价方案', 'rationale': None, 'decided_by': ['spk:self'], 'scope': '报价',
                    'confidence_grade': 'high', 'evidence_indices': [ev_idx],
                }],
                'commitments': [{
                    'promisor': 'spk:self', 'promisee': 'spk:win:2', 'direction': 'i_owe',
                    'what': '周五前发出报价单', 'due_raw': '周五前', 'confidence_grade': 'high',
                    'evidence_indices': [ev_idx],
                }],
                'action_items': [],
                'open_questions': [],
                'entities': [],
            },
            'usage': {'prompt_tokens': 50, 'completion_tokens': 40},
            'elapsed_ms': 30,
            'model_id': self.model_tag,
            'backend_tag': self.backend_tag,
        }


class SemanticVecAndBreakthroughTests(unittest.TestCase):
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
            "VALUES ('u2', 'desktop_win', 'win', 'b1', 'sys', ?, ?, 'exact', '好的服务器部署方案我也同步看一下', "
            "'好的服务器部署方案我也同步看一下', 'win:2', 'spk:win:2', 0.85, ?)",
            (BASE_UTC_MS + 108_000, BASE_UTC_MS + 114_000, BASE_UTC_MS + 114_000),
        )
        rfts.rebuild_fts(con)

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
        ext = l2.extract_scene_l2(bundle, llm_client=_StubL2LLM(), now_ms=BASE_UTC_MS + 901_000)
        sdb.persist_l2_extraction(con, bundle, ext)
        l3.distill_l3_memory(con, since_days=30, scene_ids=[self.scene_id], now_ms=BASE_UTC_MS + 905_000)
        con.commit()
        con.close()

    def tearDown(self) -> None:
        svec.clear_vec_cache()
        self.tmp.cleanup()

    def test_wordpiece_tokenizer_chinese_english_and_padding(self) -> None:
        vocab_path = os.path.join(self.tmp.name, 'vocab.txt')
        vocab = ['[PAD]', '[UNK]', '[CLS]', '[SEP]', '报', '价', '单', 'hello', 'play', '##ing', ',', '!']
        with open(vocab_path, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(vocab) + '\n')
        tok = svec.BertWordPieceTokenizer(vocab_path)
        ids = tok.encode('报价单 Hello, Playing!', max_len=16)
        # [CLS], 报, 价, 单, hello, ',', play, ##ing, '!', [SEP]
        self.assertEqual(ids, [2, 4, 5, 6, 7, 10, 8, 9, 11, 3])
        b_ids, b_mask, b_types = tok.encode_batch(['报价', '报价单 Hello'], max_len=8)
        self.assertEqual(len(b_ids[0]), len(b_ids[1]))
        self.assertEqual(b_mask[0].count(1), 4)
        self.assertEqual(b_types[0], [0] * len(b_ids[0]))

    def test_semantic_vec_sync_synonym_hybrid_rrf_and_privacy_filter(self) -> None:
        emb = _ConceptStubEmbedder()
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        r1 = svec.sync_embeddings(con, emb)
        self.assertTrue(r1['ok'])
        self.assertGreaterEqual(r1['types']['memory_fact']['embedded'], 1)
        self.assertEqual(r1['types']['l2_scene']['embedded'], 1)
        self.assertEqual(r1['types']['l0_utterance']['embedded'], 2)

        # Second run is 100% incremental no-op
        r2 = svec.sync_embeddings(con, emb)
        self.assertEqual(r2['embedded_total'], 0)

        # Re-segmentation moves u2 to another scene: its vector follows without being computed again
        cols = [r[1] for r in con.execute('PRAGMA table_info(l1_scenes)')]
        con.execute(
            f"INSERT INTO l1_scenes SELECT {', '.join(repr('scn_next') if c == 'scene_id' else c for c in cols)} "
            'FROM l1_scenes WHERE scene_id = ?', (self.scene_id,),
        )
        con.execute("UPDATE l1_scene_utterances SET scene_id = 'scn_next' WHERE utterance_id = 'u2'")
        con.commit()
        r3 = svec.sync_embeddings(con, emb)
        self.assertEqual((r3['embedded_total'], r3['types']['l0_utterance']['moved']), (0, 1))
        hits = svec.search_vectors(con, '服务器', entity_type='l0_utterance', only_scene_ids={'scn_next'}, embedder=emb)
        self.assertEqual([h['entity_id'] for h in hits], ['u2'])
        # A tombstoned scene no longer owns it
        con.execute("UPDATE l1_scenes SET lifecycle = 'tombstoned' WHERE scene_id = 'scn_next'")
        svec.sync_embeddings(con, emb)
        self.assertIsNone(con.execute("SELECT scene_id FROM semantic_embeddings WHERE entity_id = 'u2'").fetchone()[0])
        con.execute("UPDATE l1_scene_utterances SET scene_id = ? WHERE utterance_id = 'u2'", (self.scene_id,))
        con.execute("DELETE FROM l1_scenes WHERE scene_id = 'scn_next'")
        con.commit()
        con.close()

        ro = rq.open_ro(self.db_path)
        try:
            # Synonym query ("定价费用") has ZERO lexical overlap with "报价单", yet hits via vector search!
            srch = sq.query_search_l2(ro, '定价费用', limit=10, embedder=emb, min_vec_score=0.6)
            self.assertTrue(srch['vector_used'])
            self.assertEqual(srch['count'], 1)
            self.assertEqual(srch['items'][0]['scene_id'], self.scene_id)
            self.assertEqual(srch['items'][0]['match_via'], 'vector')
            self.assertEqual(srch['items'][0]['excerpt'], ['确认二档报价方案（参考 #2）', '采用二档报价方案'])
            by_word = sq.query_search_l2(ro, '报价单', embedder=emb)['items'][0]
            self.assertEqual(by_word['excerpt'], ['周五前发出报价单'])

            # A date window applies to keyword hits (报价单) and vector hits (定价费用) alike
            for text in ('报价单', '定价费用'):
                for day, hits in ((0, 1), (1, 0)):
                    lo = BASE_UTC_MS + day * 86_400_000
                    win = sq.query_search_l2(
                        ro, text, utc_from=lo, utc_to=lo + 86_400_000, embedder=emb, min_vec_score=0.6,
                    )
                    self.assertEqual(win['count'], hits, (text, day))

            # L3 memory_facts also recalls synonym fact via vector search
            mf = l3.query_memory_facts(ro, query='定价费用', status='active', embedder=emb, min_vec_score=0.6)
            self.assertGreaterEqual(mf['count'], 1)

            # Context block fuses vector hits even with 0 FTS hits
            cb = ctx_bus.build_context_block(ro, query='定价费用', budget_tokens=400, embedder=emb, min_vec_score=0.6)
            self.assertTrue(cb['ok'])
            self.assertGreaterEqual(cb['rrf_sources']['vec_memory_fact'], 1)
            self.assertGreaterEqual(cb['rrf_sources']['vec_l2_scene'], 1)
            self.assertGreaterEqual(cb['items_count'], 1)

            # Privacy exclude_scene_ids strictly blocks vector results too
            srch_blocked = sq.query_search_l2(
                ro, '定价费用', limit=10, exclude_scene_ids={self.scene_id}, embedder=emb, min_vec_score=0.6
            )
            self.assertEqual(srch_blocked['count'], 0)
            cb_blocked = ctx_bus.build_context_block(
                ro, query='定价费用', budget_tokens=400, exclude_scene_ids={self.scene_id}, include_l0=False,
                embedder=emb, min_vec_score=0.6,
            )
            self.assertEqual(cb_blocked['rrf_sources']['vec_l2_scene'], 0)
            self.assertEqual(cb_blocked['rrf_sources']['vec_memory_fact'], 0)
        finally:
            ro.close()

    def test_long_meeting_l2_subdivision_preserves_global_evidence_indices(self) -> None:
        utts = [
            {
                'local_idx': i,
                'utterance_id': f'u_long_{i}',
                'start_ms': BASE_UTC_MS + i * 2000,
                'end_ms': BASE_UTC_MS + i * 2000 + 1500,
                'speaker_ref': 'spk:self' if i % 2 == 1 else 'spk:win:2',
                'effective_speaker_ref': 'spk:self' if i % 2 == 1 else 'spk:win:2',
                'text_clean': f'第{i}句关于季度报价单与交付排期的详细讨论内容。',
                'track_role': 'primary',
                'probable_echo': False,
            }
            for i in range(1, 201)
        ]
        bundle = {
            'scene_id': 'scn_long_test',
            'scene_type': 'meeting',
            'lifecycle': 'sealed',
            'primary_date': '2026-12-07', 'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 420_000,
            'speech_ms': 300_000,
            'has_user_commentary': False,
            'utterances': utts,
            'sub_windows': [
                {'win_idx': 0, 'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 420_000, 'utt_idx_range': [1, 200]}
            ],
            'speaker_directory': {'spk:self': {'display_name': '我', 'is_self': True}},
            'governance': {'consent': {'notice_status': 'disclosed_verbal', 'capture_context': 'personal_local'}},
        }
        llm = _StubL2LLM()
        out = l2.extract_scene_l2(bundle, llm_client=llm, now_ms=BASE_UTC_MS + 500_000)
        self.assertEqual(out['extraction_status'], 'ok')
        # 200 utterances -> must be split into >= 3 chunks (max 80 utts / 2400 chars per chunk)
        self.assertGreaterEqual(len(llm.calls), 3)
        # Verify final chunk's [200] mapped cleanly to utterance u_long_200
        ev_uids = {ev['utterance_id'] for b in out['summary_bullets'] for ev in b.get('evidence_refs') or []}
        self.assertIn('u_long_200', ev_uids)

    def test_speaker_claim_placeholder_and_stopword_pruning(self) -> None:
        for bad in (
            '说话人 240', '手机说话人 17', '发言人 3', 'Speaker 12', 'spk:win:2', '甲方', '我看', '知道', '一下',
        ):
            self.assertIsNone(spk_claim._valid_person_name(bad), msg=f'expected reject for {bad!r}')
        for good in ('赵总', '吴九', 'Alice'):
            self.assertEqual(spk_claim._valid_person_name(good), good)

        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute(
            "INSERT INTO speaker_claim_candidates VALUES ('c_junk1', 'win:240', 'spk:win:240', '说话人 240', NULL, "
            "'l2_participant_hint', 0.98, 10, '[]', 'pending', ?, ?)",
            (BASE_UTC_MS, BASE_UTC_MS),
        )
        con.execute(
            "INSERT INTO speaker_claim_candidates VALUES ('c_junk2', 'win:2', 'spk:win:2', '甲方', NULL, "
            "'self_intro_utterance', 0.86, 1, '[]', 'pending', ?, ?)",
            (BASE_UTC_MS, BASE_UTC_MS),
        )
        con.execute(
            "INSERT INTO speaker_claim_candidates VALUES ('c_good', 'win:5', 'spk:win:5', '周总', NULL, "
            "'meeting_title_1on1', 0.88, 3, '[]', 'pending', ?, ?)",
            (BASE_UTC_MS, BASE_UTC_MS),
        )
        con.commit()
        pruned = spk_claim.prune_invalid_pending_claims(con)
        self.assertEqual(pruned, 2)
        rem = [
            r['candidate_id']
            for r in con.execute("SELECT candidate_id FROM speaker_claim_candidates WHERE status = 'pending'")
        ]
        self.assertEqual(rem, ['c_good'])
        con.close()


if __name__ == '__main__':
    unittest.main()
