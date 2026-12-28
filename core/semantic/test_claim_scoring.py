"""test_claim_scoring.py — directory-gated name rules, presence tiers, itemized claim scores, backtest."""
from __future__ import annotations

import json
import os
import shutil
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

from semantic import claim_scoring as cs
from semantic import people_sync as ps
from semantic import speaker_claim as sc

DAY0 = 1797523200000  # 2026-12-18 00:00 local (UTC+8)
H = 3600_000
MIN = 60_000


class ClaimScoringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_score_')
        self.con = sqlite3.connect(os.path.join(self.tmpdir, 'reeng.db'))
        self.con.row_factory = sqlite3.Row
        ri.ensure_schema(self.con)
        registry = (
            ('spk:self', '我', 'claimed'), ('spk:mobile:iphone:29', '贾宝玉', 'claimed'),
            ('spk:mobile:iphone:15', '樑山伯', 'claimed'), ('spk:wincl:5', '电脑说话人 5', 'diarization_label'),
            ('spk:wincl:6', '电脑说话人 6', 'diarization_label'),
        )
        for ref, name, src in registry:
            self.con.execute('INSERT INTO speaker_registry VALUES (?, ?, ?, ?, ?, ?)',
                             (ref, name, src, 1 if ref == 'spk:self' else 0, 'confirmed', DAY0))
        self.n = 0
        self.con.commit()

    def tearDown(self) -> None:
        self.con.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # ---------------------------------------------------------------- fixtures
    def span(self, text: str, at: int, *, title: str = '钉钉') -> None:
        self.n += 1
        self.con.execute(
            'INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, capture_kind, start_ms, end_ms, '
            'app_name, window_title, category, text_raw, text_clean, updated_at_ms) '
            "VALUES (?, 'desktop_win', 'win', 'frame', ?, ?, 'DingTalk.exe', ?, 'work', ?, ?, ?)",
            (f'scr:{self.n}', at, at + 1000, title, text, text, at),
        )

    def scene(self, sid: str, start: int, end: int, *, kind: str = 'meeting') -> None:
        self.con.execute(
            'INSERT INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, lifecycle, tx_state, scene_type, '
            'scene_type_confidence, primary_device_id, tracks_json, sub_windows_json, governance_json, '
            "l1_cache_key, l1_content_hash, l1_rule_ver, updated_at_ms) VALUES (?, ?, ?, ?, 'sealed', 'complete', "
            "?, 0.9, 'win', '[]', '[]', '{}', 'k', 'h', 'v', ?)",
            (sid, cs._day(start), start, end, kind, start),
        )

    def utt(self, uid: str, sid: str, at: int, ref: str, *, text: str = '嗯', channel: str = 'mic',
            eff: str | None = None, raw: str | None = None, dur: int = 3000) -> None:
        self.con.execute(
            'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, start_ms, end_ms, '
            "ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, updated_at_ms) "
            "VALUES (?, 'desktop_win', 'win', ?, ?, ?, 'exact', ?, ?, ?, ?, ?)",
            (uid, channel, at, at + dur, text, text, raw, ref, at),
        )
        idx = self.con.execute('SELECT count(*) FROM l1_scene_utterances WHERE scene_id = ?', (sid,)).fetchone()[0]
        self.con.execute('INSERT INTO l1_scene_utterances VALUES (?, ?, ?, ?, ?, 0)',
                         (sid, idx, uid, 'primary', eff or ref))

    def claim(self, cid: str, raw: str, name: str, ref: str | None, evidence: list[dict],
              status: str = 'pending') -> None:
        self.con.execute(
            'INSERT INTO speaker_claim_candidates (candidate_id, raw_speaker_key, speaker_ref, suggested_name, '
            "suggested_ref, evidence_kind, confidence, supporting_scenes, evidence_json, status, created_at_ms, "
            "updated_at_ms) VALUES (?, ?, ?, ?, ?, 'multi_signal', 0.6, 1, ?, ?, ?, ?)",
            (cid, raw, f'spk:{raw}', name, ref, json.dumps(evidence, ensure_ascii=False), status, DAY0, DAY0),
        )

    def directory(self) -> None:
        # 贾宝玉 (竹影) seen twice in the morning; 王五 (松涛) last seen 12-18 09:00, then left
        self.span('竹影（贾宝玉）', DAY0 + 9 * H)
        self.span('竹影（贾宝玉） 松涛（王五）', DAY0 + 9 * H + 20 * MIN)
        self.span('松涛（王五）', DAY0 + 8 * H)
        self.span('星河（李四）', DAY0 + 15 * H)
        self.span('星河（李四）', DAY0 + 15 * H + 20 * MIN)
        self.con.commit()
        ps.sync_people(self.con)
        ps.set_override(self.con, 'link', '贾宝玉', 'spk:mobile:iphone:29')
        ps.set_override(self.con, 'status', '王五', 'departed')

    @staticmethod
    def voice(score: float, margin: float) -> dict:
        return {'kind': 'win_voice_similarity', 'score': score, 'margin': margin}

    def score(self, cid: str) -> dict:
        ev = json.loads(self.con.execute('SELECT evidence_json FROM speaker_claim_candidates WHERE candidate_id = ?',
                                         (cid,)).fetchone()[0])
        return next(e for e in ev if e['kind'] == 'score')

    # ---------------------------------------------------------------- tests
    def test_directory_match(self) -> None:
        self.directory()
        d = cs.load_directory(self.con)
        self.assertEqual(d.match('贾宝玉')[0]['person_id'], 'per:贾宝玉')
        self.assertEqual(d.match('竹影'), (d.people['per:贾宝玉'], 'nickname'))
        self.assertIsNone(d.match('对呀'))
        if ps._lazy_pinyin is not None:
            self.assertEqual(d.match('李思'), (d.people['per:李四'], 'pinyin'))  # ASR homophone

    def test_presence_tiers_vetoes_and_verdicts(self) -> None:
        self.directory()
        # A: in-room meeting 10:00 where 贾宝玉's own phone voice also speaks -> +2
        self.scene('A', DAY0 + 10 * H, DAY0 + 11 * H)
        self.utt('a1', 'A', DAY0 + 10 * H + MIN, 'spk:wincl:5')
        self.utt('a2', 'A', DAY0 + 10 * H + 5 * MIN, 'spk:mobile:iphone:29')
        self.claim('c_strong', 'wincl:5', '贾宝玉', 'spk:mobile:iphone:29', [self.voice(0.70, 0.20)])
        # B: in-room meeting 09:30, only DingTalk sightings within 30 min -> +1, halved in the room
        self.scene('B', DAY0 + 9 * H + 30 * MIN, DAY0 + 9 * H + 45 * MIN)
        self.utt('b1', 'B', DAY0 + 9 * H + 31 * MIN, 'spk:wincl:6')
        self.claim('c_near', 'wincl:6', '竹影', None, [self.voice(0.60, 0.12)])
        # C: a call at 14:00 with system audio -> same-day DingTalk only, full weight
        self.scene('C', DAY0 + 14 * H, DAY0 + 14 * H + 20 * MIN, kind='call')
        self.utt('c1', 'C', DAY0 + 14 * H + MIN, 'spk:wincl:7', channel='sys')
        self.claim('c_day', 'wincl:7', '贾宝玉', None, [self.voice(0.70, 0.20)])
        # D: 王五 claimed for a voice speaking after his last sighting -> departed veto
        self.scene('D', DAY0 + 16 * H, DAY0 + 17 * H)
        self.utt('d1', 'D', DAY0 + 16 * H + MIN, 'spk:wincl:8')
        self.claim('c_left', 'wincl:8', '王五', None, [self.voice(0.70, 0.20)])
        # E: the claimed voice talks while 贾宝玉's phone voice talks in another scene -> veto
        self.scene('E', DAY0 + 12 * H, DAY0 + 12 * H + 10 * MIN)
        self.scene('E2', DAY0 + 12 * H, DAY0 + 12 * H + 10 * MIN)
        self.utt('e1', 'E', DAY0 + 12 * H + MIN, 'spk:wincl:9')
        self.utt('e2', 'E2', DAY0 + 12 * H + MIN + 500, 'spk:mobile:iphone:29')
        self.claim('c_clash', 'wincl:9', '贾宝玉', None, [self.voice(0.70, 0.20)])
        # F: voice only, nobody known -> weak; G: garbage vocative name from before the directory
        self.claim('c_voice', 'wincl:10', '武松', None, [self.voice(0.70, 0.20)])
        self.claim('c_junk', 'win:2', '对呀', None,
                   [{'kind': 'self_intro_utterance', 'detail': 'adjacent_vocative_address'}])
        self.con.commit()

        res = cs.score_pending_claims(self.con)
        self.assertEqual(res['scored'], 7)
        s = {c: self.score(c) for c in ('c_strong', 'c_near', 'c_day', 'c_left', 'c_clash', 'c_voice', 'c_junk')}
        self.assertEqual((s['c_strong']['verdict'], s['c_strong']['total']), ('suggest_approve', 4.0))
        self.assertEqual(s['c_strong']['presence']['tier'], 'voice_in_scene')
        self.assertEqual((s['c_near']['presence']['tier'], s['c_near']['total']), ('dingtalk_30min', 1.5))
        self.assertEqual(s['c_near']['person_id'], 'per:贾宝玉')  # the nickname found the person
        self.assertEqual((s['c_day']['presence']['tier'], s['c_day']['total']), ('dingtalk_same_day', 2.5))
        self.assertEqual(s['c_day']['verdict'], 'review')
        self.assertEqual((s['c_left']['verdict'], s['c_left']['presence']['tier']), ('veto', 'departed'))
        self.assertEqual((s['c_clash']['verdict'], s['c_clash']['presence']['tier']), ('veto', 'speaking_elsewhere'))
        self.assertEqual((s['c_voice']['verdict'], s['c_voice']['directory']), ('review', 'not_in_directory'))
        self.assertEqual((s['c_junk']['verdict'], s['c_junk']['total']), ('weak', 0))
        # scoring leaves updated_at_ms alone (a revert finds an approval's siblings by it)
        self.assertEqual({r[0] for r in self.con.execute('SELECT updated_at_ms FROM speaker_claim_candidates')}, {DAY0})

        # backtest: an approved claim's own sentences must not count as the person's voice
        self.con.execute("UPDATE speaker_claim_candidates SET status='approved' WHERE candidate_id='c_strong'")
        self.con.execute("UPDATE l1_scene_utterances SET effective_speaker_ref='spk:mobile:iphone:29' "
                         "WHERE utterance_id='a1'")
        self.con.execute("DELETE FROM l1_scene_utterances WHERE utterance_id='a2'")
        self.con.commit()
        bt = cs.backtest(self.con, statuses=('approved',))
        self.assertEqual(bt['by_status'], {'approved': {'review': 1}})

    def test_known_voice_outside_directory_still_gets_voice_checks(self) -> None:
        self.directory()  # 樑山伯 never appears in DingTalk
        self.scene('A', DAY0 + 10 * H, DAY0 + 11 * H)
        self.utt('a1', 'A', DAY0 + 10 * H + MIN, 'spk:wincl:5')
        self.utt('a2', 'A', DAY0 + 10 * H + 9 * MIN, 'spk:mobile:iphone:15')
        self.claim('c', 'wincl:5', '樑山伯', 'spk:mobile:iphone:15', [self.voice(0.68, 0.20)])
        self.con.commit()
        cs.score_pending_claims(self.con)
        got = self.score('c')
        self.assertEqual((got['verdict'], got['directory']), ('suggest_approve', 'not_in_directory'))

    def test_discover_gates_spoken_names_on_the_directory(self) -> None:
        self.directory()
        now = DAY0 + 20 * H
        self.scene('M', DAY0 + 18 * H, DAY0 + 19 * H)
        lines = [
            ('m1', 'spk:self', '对呀，你说的对'),       # vocative with no such person -> nothing
            ('m2', 'spk:win:300', '嗯嗯'),
            ('m3', 'spk:self', '竹影，你看下这个'),     # nickname -> claim for 贾宝玉, linked ref
            ('m4', 'spk:win:301', '好的'),
            ('m5', 'spk:win:302', '大家好，我是孙七。'),  # self-intro outside the directory -> kept, capped
        ]
        for i, (uid, ref, text) in enumerate(lines):
            raw = ref.split(':')[-1] if 'win' in ref else None
            self.utt(uid, 'M', DAY0 + 18 * H + i * 4000, ref, text=text, raw=raw)
        self.con.commit()
        sc.discover_speaker_claims(self.con, days=3, now_ms=now)
        rows = {r['suggested_name']: dict(r) for r in self.con.execute('SELECT * FROM speaker_claim_candidates')}
        self.assertNotIn('对呀', rows)
        self.assertEqual(rows['贾宝玉']['suggested_ref'], 'spk:mobile:iphone:29')
        self.assertEqual(json.loads(rows['贾宝玉']['evidence_json'])[0]['heard_as'], '竹影')
        ev = json.loads(rows['孙七']['evidence_json'])
        self.assertEqual((ev[0]['detail'], rows['孙七']['confidence']), ('self_intro_out_of_directory', 0.6))
        self.assertEqual(ev[-1]['kind'], 'score')

    def test_chat_window_removed_while_claims_are_searched(self) -> None:
        self.con.execute(
            'INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, capture_kind, start_ms, end_ms, '
            'app_name, window_title, category, text_source, text_clean, updated_at_ms) '
            "VALUES ('im1', 'desktop_ui', 'win', 'ui_event', ?, ?, 'DingTalk.exe', '群聊', 'im_chat', "
            "'accessibility', '贾宝玉：好的', ?)",
            (DAY0, DAY0 + MIN, DAY0),
        )
        kept, gone = sc._ChatWindows(self.con, DAY0), sc._ChatWindows(self.con, DAY0)
        [window] = kept.around(DAY0, DAY0 + MIN)
        self.assertTrue(kept.shows(window, '贾宝玉'))
        [window] = gone.around(DAY0, DAY0 + MIN)
        self.con.execute("DELETE FROM l0_screen_spans WHERE span_id = 'im1'")
        self.assertFalse(gone.shows(window, '贾宝玉'))
        self.assertTrue(gone.shows(window, '群聊'))

    def test_user_name_and_auto_apply_never_merge_voices(self) -> None:
        self.directory()
        self.span('夜莺（张无忌）', DAY0 + 8 * H)
        self.span('夜莺（张无忌）', DAY0 + 8 * H + 30 * MIN)
        self.con.commit()
        ps.sync_people(self.con, full=True)  # these spans are older than the watermark
        ps.set_override(self.con, 'link', '张无忌', 'spk:self')
        now = DAY0 + 20 * H
        self.scene('M', DAY0 + 18 * H, DAY0 + 19 * H)
        lines = [
            ('m1', 'spk:win:303', '大家好，我是张无忌。'),  # the user's name from another voice -> nothing
            ('m2', 'spk:self', '夜莺，你看下这个'),        # the user's nickname addressed to another voice -> nothing
            ('m3', 'spk:win:304', '好的'),
            ('m4', 'spk:win:305', '大家好，我是贾宝玉。'),  # 0.86 >= auto threshold, 贾宝玉 linked to a phone voice
        ]
        for i, (uid, ref, text) in enumerate(lines):
            raw = ref.split(':')[-1] if 'win' in ref else None
            self.utt(uid, 'M', DAY0 + 18 * H + i * 4000, ref, text=text, raw=raw)
        self.con.commit()
        res = sc.discover_speaker_claims(self.con, days=3, now_ms=now, auto_apply=True)
        rows = {r['suggested_name']: dict(r) for r in self.con.execute('SELECT * FROM speaker_claim_candidates')}
        self.assertNotIn('张无忌', rows)
        self.assertFalse(any(r['suggested_ref'] == 'spk:self' for r in rows.values()))
        # auto-applied, but only as a name for its own voice: never merged into 贾宝玉's phone voice unreviewed
        self.assertEqual((res['auto_applied'], rows['贾宝玉']['status']), (1, 'auto_applied'))
        alias = dict(self.con.execute('SELECT raw_speaker_key, speaker_ref FROM speaker_aliases').fetchall())
        self.assertNotIn('spk:mobile:iphone:29', alias.values())

    def test_rediscovery_keeps_agent_proposals(self) -> None:
        self.directory()
        self.claim('c_prop', 'win:301', '贾宝玉', None,
                   [{'kind': 'agent_proposal', 'reason': '会上被叫竹影并回应', 'scene_ids': ['M'], 'proposed_by': 'x'}])
        self.scene('M', DAY0 + 18 * H, DAY0 + 19 * H)
        self.utt('m1', 'M', DAY0 + 18 * H, 'spk:self', text='竹影，你看下这个')
        self.utt('m2', 'M', DAY0 + 18 * H + 4000, 'spk:win:301', text='好的', raw='301')
        self.con.commit()
        sc.discover_speaker_claims(self.con, days=3, now_ms=DAY0 + 20 * H)
        ev = json.loads(self.con.execute(
            "SELECT evidence_json FROM speaker_claim_candidates WHERE candidate_id = 'c_prop'").fetchone()[0])
        self.assertEqual({e['kind'] for e in ev}, {'agent_proposal', 'self_intro_utterance', 'score'})

    def test_redact_score_hides_locked_scenes(self) -> None:
        score = {'kind': 'score', 'verdict': 'veto', 'presence': {'tier': 'speaking_elsewhere', 'vetoes': [
            {'scene_id': 'A', 'date': '2026-12-18', 'tier': 'speaking_elsewhere', 'points': -3.0,
             'detail': 'same time in LOCKED'},
            {'scene_id': 'B', 'date': '2026-12-18', 'tier': 'departed', 'points': -3.0, 'detail': 'left after x'},
        ]}}
        out = cs.redact_score(score, frozenset({'LOCKED'}))
        self.assertNotIn('LOCKED', json.dumps(out))
        self.assertEqual([v['scene_id'] for v in out['presence']['vetoes']], [None, 'B'])
        self.assertEqual(out['presence']['vetoes'][0]['tier'], 'speaking_elsewhere')
        self.assertIs(cs.redact_score(score, frozenset()), score)


if __name__ == '__main__':
    unittest.main()
