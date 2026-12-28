"""test_l1_engine.py — T01-T15 + 12 media adversarial tests + multi-device/override/isolation tests."""
from __future__ import annotations

import os
import random
import sys
import unittest

_CORE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)

from semantic import l1_engine as l1

BASE_UTC_MS = 1796601600_000  # 2026-12-07T00:00:00Z


def _u(
    uid: str,
    offset_s: float,
    dur_s: float,
    text: str,
    *,
    channel: str = 'mic',
    device_id: str = 'win',
    raw_speaker_id: str | None = None,
    speaker_ref: str | None = None,
    speaker_confidence: float | None = 0.85,
    lang: str | None = 'zh',
    audio_events: list[str] | None = None,
    tag_win: tuple[int, int] | None = None,
) -> dict:
    s = BASE_UTC_MS + int(offset_s * 1000)
    e = s + int(dur_s * 1000)
    d = {
        'utterance_id': uid,
        'source_adapter': 'desktop_win' if device_id == 'win' else 'cf_inbox',
        'device_id': device_id,
        'channel': channel,
        'start_ms': s,
        'end_ms': e,
        'ts_precision': 'exact',
        'text_raw': text,
        'text_clean': text,
        'raw_speaker_id': raw_speaker_id,
        'speaker_confidence': speaker_confidence,
        'lang': lang,
        'audio_events': audio_events if audio_events is not None else ['Speech'],
    }
    if speaker_ref is not None:
        d['speaker_ref'] = speaker_ref
    if tag_win is not None:
        d['tag_window_start_ms'] = BASE_UTC_MS + tag_win[0] * 1000
        d['tag_window_end_ms'] = BASE_UTC_MS + tag_win[1] * 1000
    return d


def _scr_span(
    span_id: str,
    s_off_s: float,
    e_off_s: float,
    app: str,
    title: str,
    *,
    category: str = 'other',
    domain: str | None = None,
    kind: str = 'alive_special',
) -> dict:
    return {
        'span_id': span_id,
        'span_kind': kind,
        'start_ms': BASE_UTC_MS + int(s_off_s * 1000),
        'end_ms': BASE_UTC_MS + int(e_off_s * 1000),
        'app_name': app,
        'window_title': title,
        'domain': domain,
        'category': category,
    }


class _MockStage1B:
    model_tag = 'mock-1b'

    def __init__(self, *, boundary_resp=None, long_resp=None, type_resp=None, fail_all=False):
        self.boundary_resp = boundary_resp
        self.long_resp = long_resp
        self.type_resp = type_resp
        self.fail_all = fail_all
        self.calls = 0

    def judge_boundary(self, req: dict) -> dict:
        self.calls += 1
        if self.fail_all:
            raise TimeoutError('mock timeout')
        return self.boundary_resp or {
            'schema_version': 'l1_1b.v1', 'task': 'boundary_judge', 'decision': 'keep', 'confidence_grade': 'low',
            'reason_code': 'none', 'brief_note': '',
        }

    def scan_long_scene(self, req: dict) -> dict:
        self.calls += 1
        if self.fail_all:
            raise TimeoutError('mock timeout')
        return self.long_resp or {
            'schema_version': 'l1_1b.v1', 'task': 'long_scene_scan', 'decision': 'keep', 'split_after_idx': None,
            'confidence_grade': 'low', 'brief_note': '',
        }

    def disambiguate_type(self, req: dict) -> dict:
        self.calls += 1
        if self.fail_all:
            raise TimeoutError('mock timeout')
        return self.type_resp or {
            'schema_version': 'l1_1b.v1', 'task': 'type_disambiguate', 'scene_type': req.get('rule_guess', 'solo_memo'),
            'confidence_grade': 'medium', 'brief_note': '',
        }


class L1EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.spk_reg = {
            'aliases': {'win:1': 'spk:self', 'sp:1': 'spk:self'},
            'directory': {'spk:self': {'display_name': '我', 'is_self': True}},
        }
        self.win_bounds = {'start_ms': BASE_UTC_MS, 'end_ms': BASE_UTC_MS + 86_400_000, 'target_date': '2026-12-07'}

    def test_t01_midnight_spanning_call(self) -> None:
        # 23:45 to 00:20 in UTC+8 (15:45Z to 16:20Z -> 23:45 CST to 00:20 CST next day)
        utts = [
            _u('u1', 15 * 3600 + 45 * 60, 4, '喂你好，我们核对一下合同', channel='mic', raw_speaker_id='win:1'),
            _u('u2', 15 * 3600 + 46 * 60, 5, '好的，今天之内发到你邮箱', channel='sys', raw_speaker_id='win:2'),
            _u('u3', 16 * 3600 + 18 * 60, 4, '收到，那就先这样', channel='mic', raw_speaker_id='win:1'),
        ]
        # Gap inside is 32min? Wait: keep internal gaps < 5min so it stays 1 call across midnight!
        utts = [
            _u('u1', 15 * 3600 + 56 * 60, 5, '喂你好，我们核对一下报价', channel='mic', raw_speaker_id='win:1'),
            _u('u2', 15 * 3600 + 58 * 60, 5, '好的，没问题，按二档来', channel='sys', raw_speaker_id='win:2'),
            _u('u3', 16 * 3600 + 2 * 60, 5, '那我明早发正式邮件', channel='mic', raw_speaker_id='win:1'),
            _u('u4', 16 * 3600 + 5 * 60, 5, '行，明天见', channel='sys', raw_speaker_id='win:2'),
        ]
        res = l1.run_l1_window(self.win_bounds, utts, speaker_reg=self.spk_reg, tz_offset_min=480)
        self.assertEqual(len(res['scenes']), 1)
        scn = res['scenes'][0]
        self.assertTrue(scn['spans_midnight'])
        self.assertEqual(scn['primary_date'], '2026-12-07')
        self.assertEqual(scn['scene_type'], 'call')

    def test_t02_t03_alive_meeting_4min_silence_vs_closed_90s(self) -> None:
        # T02: alive meeting window persists during 4min (240s) silence & focus away to VSCode
        utts = [
            _u('u1', 100, 5, '大家看一下接口文档', channel='mic', raw_speaker_id='win:1'),
            _u('u2', 110, 5, '我正在看', channel='sys', raw_speaker_id='win:2'),
            _u('u3', 360, 5, '看完了，继续过下一条', channel='mic', raw_speaker_id='win:1'),
            _u('u4', 370, 5, '好的同意', channel='sys', raw_speaker_id='win:2'),
        ]
        scr_alive = {
            'focused_spans': [_scr_span('f1', 150, 350, 'Code.exe', 'reeng.py', category='editor', kind='focused')],
            'alive_special_spans': [
                _scr_span('a1', 90, 400, 'DingTalk.exe', '钉钉会议 - 接口评审', category='meeting_active')
            ],
        }
        res_t02 = l1.run_l1_window(self.win_bounds, utts, screen_spans=scr_alive, speaker_reg=self.spk_reg)
        self.assertEqual(len(res_t02['scenes']), 1)
        self.assertEqual(res_t02['scenes'][0]['scene_type'], 'meeting')

        # T03: meeting window closed at 120s, 240s silence -> splits cleanly!
        scr_closed = {
            'focused_spans': [],
            'alive_special_spans': [
                _scr_span('a1', 90, 120, 'DingTalk.exe', '钉钉会议 - 接口评审', category='meeting_active'),
                _scr_span('a2', 355, 400, 'DingTalk.exe', '钉钉会议 - 下一场', category='meeting_active'),
            ],
        }
        res_t03 = l1.run_l1_window(self.win_bounds, utts, screen_spans=scr_closed, speaker_reg=self.spk_reg)
        self.assertEqual(len(res_t03['scenes']), 2)

    def test_t04_back_to_back_dingtalk_30s_gap(self) -> None:
        utts = [
            _u('u1', 100, 5, '评审会第一场结束', channel='mic', raw_speaker_id='win:1'),
            _u('u2', 110, 5, '好的收到', channel='sys', raw_speaker_id='win:2'),
            _u('u3', 145, 5, '第二场联调同步开始', channel='mic', raw_speaker_id='win:1'),
            _u('u4', 155, 5, '我共享下屏幕', channel='sys', raw_speaker_id='win:3'),
        ]
        scr = {
            'alive_special_spans': [
                _scr_span('a1', 90, 120, 'DingTalk.exe', '钉钉会议 - Q4评审', category='meeting_active'),
                _scr_span('a2', 140, 180, 'DingTalk.exe', '钉钉会议 - 接口联调', category='meeting_active'),
            ],
        }
        res = l1.run_l1_window(self.win_bounds, utts, screen_spans=scr, speaker_reg=self.spk_reg)
        self.assertEqual(len(res['scenes']), 2)
        self.assertEqual(res['diagnostics']['stage1b_calls'], 0)

    def test_t05_back_to_back_same_room_ritual_plus_stage1b(self) -> None:
        utts = [
            _u('u1', 100, 5, '接口文档按这个方案推进', channel='sys', raw_speaker_id='win:3'),
            _u('u2', 110, 5, '好的没问题，今天就到这，辛苦各位', channel='mic', raw_speaker_id='win:1'),
            _u('u3', 118, 3, '好，拜拜', channel='sys', raw_speaker_id='win:3'),
            _u('u4', 160, 5, '哈喽能听到吗？大家好，我们开始过下客户演示', channel='sys', raw_speaker_id='win:7'),
            _u('u5', 170, 5, '能听到，我共享屏幕', channel='mic', raw_speaker_id='win:1'),
        ]
        scr = {
            'alive_special_spans': [
                _scr_span('a1', 90, 200, 'wemeetapp.exe', '腾讯会议 - 会议中', category='meeting_active')
            ],
        }
        mock_1b = _MockStage1B(boundary_resp={
            'schema_version': 'l1_1b.v1', 'task': 'boundary_judge', 'decision': 'split',
            'confidence_grade': 'high', 'reason_code': 'new_meeting_same_room', 'brief_note': 'split',
        })
        res = l1.run_l1_window(self.win_bounds, utts, screen_spans=scr, speaker_reg=self.spk_reg, llm_client=mock_1b)
        self.assertEqual(len(res['scenes']), 2)
        self.assertGreaterEqual(mock_1b.calls, 1)

    def test_t06_path2_media_echo_and_commentary(self) -> None:
        utts = [
            _u('m1', 10, 6, '这一节讲锚点布局，不要在子项写死像素宽', channel='sys', raw_speaker_id='win:4'),
            _u('m2', 20, 4, '最后留一个小练习，周五前做完', channel='sys', raw_speaker_id='win:4'),
            _u('e1', 21, 3, '周五前做完', channel='mic', raw_speaker_id='win:4'),  # half-echo
            _u('e2', 11, 5, '这一节讲锚点布局不要在子项写死像素宽', channel='mic', raw_speaker_id='win:4'),  # full-echo
            _u(
                'c1', 26, 6, '记一下，回听窄窗口那个筛选抽屉也可以改成按父容器约束', channel='mic',
                raw_speaker_id='win:1',
            ),
        ]
        scr = {
            'alive_special_spans': [
                _scr_span('med1', 0, 60, 'chrome.exe', 'Qt Quick 布局详解', domain='bilibili.com', category='media_edu')
            ]
        }
        res = l1.run_l1_window(self.win_bounds, utts, screen_spans=scr, speaker_reg=self.spk_reg)
        self.assertEqual(len(res['scenes']), 1)
        scn = res['scenes'][0]
        self.assertEqual(scn['scene_type'], 'media_consumption')
        self.assertEqual(scn['media_subtype'], 'educational')
        self.assertEqual(scn['media_ingest_path'], 'sys_with_mic_echo')
        self.assertTrue(scn['has_user_commentary'])
        roles = {u['utterance_id']: u['track_role'] for u in scn['utterances']}
        self.assertEqual(roles['e1'], 'probable_echo')
        self.assertEqual(roles['e2'], 'probable_echo')
        self.assertEqual(roles['c1'], 'user_commentary')
        self.assertEqual(roles['m1'], 'media')

    def test_t07_call_preempts_background_media(self) -> None:
        utts = [
            _u('m1', 10, 20, '欢迎来到本期技术播客节目', channel='sys', raw_speaker_id='win:4'),
            _u('m2', 32, 20, '今天我们聊一下分布式架构', channel='sys', raw_speaker_id='win:4'),
            # Call preempts at 60s for >= 20s
            _u('c1', 60, 4, '喂赵总您好', channel='mic', raw_speaker_id='win:1'),
            _u('c2', 66, 5, '你好，报价单收到没', channel='sys', raw_speaker_id='win:9'),
            _u('c3', 75, 5, '收到了，明天确认', channel='mic', raw_speaker_id='win:1'),
            _u('c4', 84, 5, '行，明天联系', channel='sys', raw_speaker_id='win:9'),
            # Resumes sys-only media after call
            _u('m3', 105, 20, '下面我们继续看第二部分的内容', channel='sys', raw_speaker_id='win:4'),
        ]
        res = l1.run_l1_window(self.win_bounds, utts, speaker_reg=self.spk_reg)
        self.assertEqual(len(res['scenes']), 3)
        self.assertEqual([s['scene_type'] for s in res['scenes']], ['media_consumption', 'call', 'media_consumption'])

    def test_t08_in_person_chat_55pct_speaker_null(self) -> None:
        utts = [
            _u('u1', 10, 4, '图标的回绕箭头再收一点，竖条三根够吗？', raw_speaker_id='win:1'),
            _u('u2', 15, 0.8, '行。', raw_speaker_id=None),  # <1s Q&A response: must NOT interpolate!
            _u('u3', 18, 4, '深色主题下线条要再细一点吗？', raw_speaker_id='win:9'),
            _u('u4', 23, 0.9, '嗯。', raw_speaker_id=None),
            _u('u5', 26, 4, '暗色下对比度我下午一起调一下', raw_speaker_id='win:1'),
            _u('u6', 31, 0.8, '好，改完发我看一眼', raw_speaker_id=None),
            _u('u7', 34, 4, '没问题，三点前发你', raw_speaker_id='win:1'),
        ]
        res = l1.run_l1_window(self.win_bounds, utts, speaker_reg=self.spk_reg)
        self.assertEqual(len(res['scenes']), 1)
        scn = res['scenes'][0]
        self.assertEqual(scn['scene_type'], 'in_person_chat')
        u2 = next(u for u in scn['utterances'] if u['utterance_id'] == 'u2')
        self.assertFalse(u2['speaker_interpolated'])  # Q&A guard prevented wrong interpolation!

    def test_interpolation_fills_short_weak_runs_between_same_speaker_only(self) -> None:
        reg = {
            'aliases': {},
            'directory': {
                'spk:self': {'display_name': '我', 'is_self': True},
                'spk:person:duanyu': {'display_name': '段誉', 'name_source': 'claimed'},
                'spk:win:889': {'display_name': '薛宝钗', 'name_source': 'claimed'},
            },
        }
        utts = [
            _u('a1', 10, 4, '这个镜头的成色我看一下', speaker_ref='spk:person:duanyu'),
            _u('f1', 14.5, 1.4, '就是这个', raw_speaker_id='sp:242'),       # unnamed screen-source bucket
            _u('f2', 16.2, 2.0, '边上有点磨损', raw_speaker_id=None),         # fixed 2.000s slice
            _u('a2', 18.5, 4, '整体还是九五新左右吧', speaker_ref='spk:person:duanyu'),
            _u('n1', 23, 4, '那我们按九五新标价', speaker_ref='spk:self'),
            _u('g1', 27.5, 1.5, '好的好的', raw_speaker_id='sp:889'),       # user-named screen-source id: strong
            _u('n2', 29.5, 4, '回头把照片发群里', speaker_ref='spk:self'),
            _u('x1', 34, 1.2, '嗯', raw_speaker_id='sp:242'),
            _u('x2', 35.5, 1.2, '对', raw_speaker_id='sp:242'),
            _u('x3', 37, 1.2, '是', raw_speaker_id='sp:242'),
            _u('x4', 38.5, 1.2, '行', raw_speaker_id='sp:242'),               # run of 4 > max_run 3
            _u('n3', 40, 4, '先这样定了', speaker_ref='spk:self'),
        ]
        res = l1.run_l1_window(self.win_bounds, utts, speaker_reg=reg)
        by_id = {u['utterance_id']: u for s in res['scenes'] for u in s['utterances']}
        for uid in ('f1', 'f2'):
            self.assertTrue(by_id[uid]['speaker_interpolated'], uid)
            self.assertEqual(by_id[uid]['effective_speaker_ref'], 'spk:person:duanyu')
        self.assertFalse(by_id['g1']['speaker_interpolated'])  # named screen-source id is never overwritten
        self.assertEqual(by_id['g1']['effective_speaker_ref'], 'spk:win:889')
        for uid in ('x1', 'x2', 'x3', 'x4'):
            self.assertFalse(by_id[uid]['speaker_interpolated'], uid)

    def test_interpolation_guards_qa_tail_provisional_anchor_and_span(self) -> None:
        reg = {
            'aliases': {}, 'directory': {'spk:person:duanyu': {'display_name': '段誉', 'name_source': 'claimed'}},
        }
        W = 'spk:person:duanyu'
        utts = [
            # question in the run's LAST utterance answered by the anchor with a short ack -> different speaker
            _u('a1', 10, 4, '按九五新标价吧', speaker_ref=W),
            _u('q1', 14.5, 1.5, '这个价格能便宜点吗？', raw_speaker_id='sp:242'),
            _u('a2', 16.5, 1.0, '可以。', speaker_ref=W),
            # provisional (1-2s low-confidence) anchor must not seed interpolation
            _u('b1', 40, 4, '镜头我再看一下', speaker_ref=W),
            _u('f1', 44.5, 1.5, '就是这个', raw_speaker_id='sp:242'),
            _u('b2', 46.5, 1.5, '有点磨损', speaker_ref=W),
            # whole run spans > 12s between anchors -> too loose to assume one speaker
            _u('c1', 70, 4, '这个我们回头再说', speaker_ref=W),
            _u('g1', 78.5, 1.5, '行吧那就这样', raw_speaker_id='sp:242'),
            _u('g2', 84.5, 1.5, '回头发群里', raw_speaker_id='sp:242'),
            _u('c2', 90.5, 4, '对就这么定了', speaker_ref=W),
        ]
        utts[5]['speaker_provisional'] = True  # b2
        res = l1.run_l1_window(self.win_bounds, utts, speaker_reg=reg)
        by_id = {u['utterance_id']: u for sc in res['scenes'] for u in sc['utterances']}
        for uid in ('q1', 'f1', 'g1', 'g2'):
            self.assertFalse(by_id[uid]['speaker_interpolated'], uid)

    def test_anonymous_win_clusters_do_not_change_segmentation(self) -> None:
        W, L = 'spk:person:duanyu', 'spk:person:lisi'
        reg = {'aliases': {}, 'directory': {
            W: {'display_name': '段誉', 'name_source': 'claimed'},
            L: {'display_name': '李四', 'name_source': 'claimed'},
            'spk:wincl:7': {'display_name': '电脑说话人 7', 'name_source': 'diarization_label'},
        }}

        def build(cl: str | None) -> list[dict]:
            out = []
            for k in range(12):
                out.append(_u(f'a{k}', 10 + k * 12, 6, '我们先过一下这个需求的排期', speaker_ref=W if k % 2 else L))
            # 3.5-min pause, then the same meeting continues with several (anonymous) voices
            for k in range(12):
                ref = (cl if k % 3 == 0 and cl else ('spk:unknown' if k % 3 == 0 else (W if k % 2 else L)))
                out.append(_u(f'b{k}', 360 + k * 12, 6, '然后接着讨论预算的分配问题', speaker_ref=ref))
            return out

        base = l1.run_l1_window(self.win_bounds, build(None), speaker_reg=reg)
        clus = l1.run_l1_window(self.win_bounds, build('spk:wincl:7'), speaker_reg=reg)

        def shape(r: dict) -> list[tuple]:
            return [(sc['start_ms'], sc['end_ms'], sc['scene_type']) for sc in r['scenes']]

        self.assertEqual(shape(base), shape(clus))
        refs = {u['utterance_id']: u['effective_speaker_ref'] for sc in clus['scenes'] for u in sc['utterances']}
        self.assertIn('spk:wincl:7', set(refs.values()))  # label survives on output
        # once the cluster is named it is a real speaker again (and the input signature changes)
        reg['directory']['spk:wincl:7'] = {'display_name': '老张', 'name_source': 'claimed'}
        named = l1.run_l1_window(self.win_bounds, build('spk:wincl:7'), speaker_reg=reg)
        self.assertIn('spk:wincl:7', {u['effective_speaker_ref'] for sc in named['scenes'] for u in sc['utterances']})

    def test_anonymous_cluster_ignores_bucket_alias_and_keeps_confidence(self) -> None:
        reg = {'aliases': {'win:242': 'spk:person:wrong', 'win:5': 'spk:mobile:iphone:15',
                           'mobile:iphone:15': 'spk:person:liangshanbo'},
               'directory': {'spk:wincl:7': {'display_name': '电脑说话人 7', 'name_source': 'diarization_label'}}}
        u1 = _u('a1', 10, 4, '这个方案先这么定', speaker_ref='spk:wincl:7', raw_speaker_id='sp:242')
        u1['speaker_confidence'] = 0.88
        res = l1.run_l1_window(self.win_bounds, [u1], speaker_reg=reg)
        out = res['scenes'][0]['utterances'][0]
        self.assertEqual(out['effective_speaker_ref'], 'spk:wincl:7')
        # the bucket alias must not make the anonymous utterance a strong anchor that drags a neighbour along
        chain = [u1, _u('a2', 14.5, 1.2, '对的', speaker_ref='spk:unknown'),
                 _u('a3', 16.2, 4, '那我们下周再对一次', speaker_ref='spk:person:wrong')]
        by_id = {u['utterance_id']: u for sc in l1.run_l1_window(self.win_bounds, chain, speaker_reg=reg)['scenes']
                 for u in sc['utterances']}
        self.assertFalse(by_id['a2']['speaker_interpolated'])
        # same when the bucket itself was NAMED directly (no alias): still no anchor, no borrowed name
        reg_named = {'aliases': {}, 'directory': {
            'spk:wincl:7': {'display_name': '电脑说话人 7', 'name_source': 'diarization_label'},
            'spk:win:242': {'display_name': '老王', 'name_source': 'claimed'}}}
        chain2 = [u1, _u('b2', 14.5, 1.2, '对的', speaker_ref='spk:unknown'),
                  _u('b3', 16.2, 4, '那我们下周再对一次', speaker_ref='spk:unknown', raw_speaker_id='sp:242')]
        by_id2 = {
            u['utterance_id']: u
            for sc in l1.run_l1_window(self.win_bounds, chain2, speaker_reg=reg_named)['scenes']
            for u in sc['utterances']
        }
        self.assertFalse(by_id2['b2']['speaker_interpolated'])
        self.assertEqual(by_id2['a1']['effective_speaker_ref'], 'spk:wincl:7')
        self.assertAlmostEqual(res['scenes'][0]['speaker_directory']['spk:wincl:7']['confidence'], 0.88, places=2)
        # raw-id alias chains resolve fully (2 hops), like voiceprint aliases
        self.assertEqual(
            l1._normalize_speaker_ref({'raw_speaker_id': 'sp:5', 'speaker_ref': None}, reg)[0], 'spk:person:liangshanbo'
        )
        # naming the cluster changes the L1 cache key (anonymous vs named are different inputs)
        reg2 = {**reg, 'directory': {'spk:wincl:7': {'display_name': '老张', 'name_source': 'claimed'}}}
        res2 = l1.run_l1_window(self.win_bounds, [u1], speaker_reg=reg2)
        self.assertNotEqual(res['scenes'][0]['l1_cache_key'], res2['scenes'][0]['l1_cache_key'])

    def test_t09_short_memo_rescue_vs_debug_mutter(self) -> None:
        u_rescue = [_u('r1', 100, 8, '记一下周五前把报价表发给赵总', raw_speaker_id='win:1')]
        res_r = l1.run_l1_window(self.win_bounds, u_rescue, speaker_reg=self.spk_reg)
        self.assertEqual(res_r['scenes'][0]['scene_type'], 'solo_memo')

        u_mutter = [_u('n1', 100, 6, '怎么又报错了，奇怪', raw_speaker_id='win:1')]
        res_m = l1.run_l1_window(self.win_bounds, u_mutter, speaker_reg=self.spk_reg)
        self.assertEqual(res_m['scenes'][0]['scene_type'], 'ambient_noise')

    def test_t10_merge_solo_memos_within_120s(self) -> None:
        utts = [
            _u('s1', 100, 8, '记一下上午把报价对比表整理出来', raw_speaker_id='win:1'),
            _u('s2', 190, 8, '提醒我下午三点约设计对一下深色图标', raw_speaker_id='win:1'),
            _u('s3', 280, 8, '别忘了下周把测试数据清掉', raw_speaker_id='win:1'),
        ]
        res = l1.run_l1_window(self.win_bounds, utts, speaker_reg=self.spk_reg)
        self.assertEqual(len(res['scenes']), 1)
        self.assertEqual(res['scenes'][0]['scene_type'], 'solo_memo')

    def test_t11_long_95min_meeting_pause_aligned_subwindows(self) -> None:
        utts = []
        t = 0
        idx = 1
        while t < 95 * 60:
            utts.append(
                _u(
                    f'u{idx}', t, 8, f'第{idx}句讨论项目排期。', channel='mic' if idx % 2 else 'sys',
                    raw_speaker_id='win:1' if idx % 2 else 'win:2',
                )
            )
            # Insert clean 3s pause every ~5 min
            t += 15 if idx % 20 != 0 else 18
            idx += 1
        scr = {
            'alive_special_spans': [
                _scr_span('a1', 0, 96 * 60, 'DingTalk.exe', '钉钉会议 - 长评审', category='meeting_active')
            ]
        }
        res = l1.run_l1_window(self.win_bounds, utts, screen_spans=scr, speaker_reg=self.spk_reg)
        self.assertEqual(len(res['scenes']), 1)
        sw = res['scenes'][0]['sub_windows']
        self.assertGreaterEqual(len(sw), 5)
        for w in sw:
            self.assertLessEqual(w['utt_idx_range'][0], w['utt_idx_range'][1])

    def test_t12_t13_t14_inheritance_split_merge_and_override_retention(self) -> None:
        utts = [
            _u('u1', 100, 5, '先看需求一', channel='mic', raw_speaker_id='win:1'),
            _u('u2', 110, 5, '好的明白', channel='sys', raw_speaker_id='win:2'),
            _u('u3', 120, 5, '需求二怎么排', channel='mic', raw_speaker_id='win:1'),
            _u('u4', 130, 5, '下周三上线', channel='sys', raw_speaker_id='win:2'),
        ]
        # T12: 1-to-1 inheritance when 1 late utterance added
        r1 = l1.run_l1_window(self.win_bounds, utts, speaker_reg=self.spk_reg)
        orig_id = r1['scenes'][0]['scene_id']
        utts_plus = utts + [_u('u5', 140, 4, '收到没问题', channel='mic', raw_speaker_id='win:1')]
        r2 = l1.run_l1_window(self.win_bounds, utts_plus, prev_scenes=r1['scenes'], speaker_reg=self.spk_reg)
        self.assertEqual(r2['scenes'][0]['scene_id'], orig_id)

        # T13: 1-to-N manual split retains orig_id on longer/winner half & sets split_from_scene_id on other
        ov_split = [{
            'override_id': 'ovr_s1', 'target_scene_id': orig_id, 'op_type': 'split_scene', 'created_at_ms': 1,
            'payload': {'split_before_utterance_id': 'u3'},
        }]
        r3 = l1.run_l1_window(
            self.win_bounds, utts_plus, prev_scenes=r2['scenes'], user_overrides=ov_split, speaker_reg=self.spk_reg
        )
        self.assertEqual(len(r3['scenes']), 2)
        ids = [s['scene_id'] for s in r3['scenes']]
        self.assertIn(orig_id, ids)
        other = [s for s in r3['scenes'] if s['scene_id'] != orig_id][0]
        self.assertEqual(other['split_from_scene_id'], orig_id)

        # Verify override retention under bumped l1_rule_ver
        bumped_cfg = l1.L1Config(rule_schema_ver='l1_rules_v2.0')
        r3_bumped = l1.run_l1_window(
            self.win_bounds, utts_plus, prev_scenes=r2['scenes'], user_overrides=ov_split, cfg=bumped_cfg,
            speaker_reg=self.spk_reg,
        )
        self.assertEqual(len(r3_bumped['scenes']), 2)

        # T14: N-to-1 manual merge emits SceneRedirect
        ov_merge = [{
            'override_id': 'ovr_m1', 'target_scene_id': orig_id, 'op_type': 'merge_scenes', 'created_at_ms': 2,
            'payload': {'scene_ids': ids},
        }]
        r4 = l1.run_l1_window(
            self.win_bounds, utts_plus, prev_scenes=r3['scenes'], user_overrides=ov_merge, speaker_reg=self.spk_reg
        )
        self.assertEqual(len(r4['scenes']), 1)
        self.assertEqual(r4['scenes'][0]['scene_id'], orig_id)
        self.assertEqual(len(r4['redirects']), 1)
        self.assertEqual(r4['redirects'][0]['to_scene_id'], orig_id)

    def test_t15_stage1b_breaker_degrades_gracefully(self) -> None:
        # 4 separate uncertain segments causing >= 3 consecutive Stage 1B timeouts -> breaker trips
        utts = []
        for k in range(4):
            base = k * 400
            utts.append(_u(f'a{k}', base, 20, '这段不确定是什么场景内容啊，随便聊聊', raw_speaker_id=None))
        mock_fail = _MockStage1B(fail_all=True)
        res = l1.run_l1_window(self.win_bounds, utts, speaker_reg=self.spk_reg, llm_client=mock_fail)
        self.assertTrue(res['degraded_no_llm'])
        self.assertEqual(len(res['scenes']), 4)
        self.assertEqual(mock_fail.calls, 3)  # stopped calling after 3 consecutive failures!

    def test_media_adversarial_suite_and_main_chat_exclusion(self) -> None:
        # Main IM chat windows (DingTalk/WeChat) must NEVER trigger meeting_active!
        utts_chat = [
            _u('u1', 10, 8, '记一下今天下午发版本', raw_speaker_id='win:1'),
            _u('u2', 22, 8, '确认好测试清单', raw_speaker_id='win:1'),
        ]
        scr_main = {'alive_special_spans': [_scr_span('m1', 0, 60, 'DingTalk.exe', '钉钉', category='im_chat_main')]}
        res_main = l1.run_l1_window(self.win_bounds, utts_chat, screen_spans=scr_main, speaker_reg=self.spk_reg)
        self.assertEqual(res_main['scenes'][0]['scene_type'], 'solo_memo')

        # Path-4 high BGM + office chat veto (BGM playing while 2 coworkers talk work -> in_person_chat!)
        utts_office_bgm = [
            _u('o1', 10, 4, '赵总报价单这周确认吗？', raw_speaker_id='win:1', audio_events=['BGM']),
            _u('o2', 15, 4, '对，周三前把报价和排期发客户', raw_speaker_id='win:2', audio_events=['BGM']),
            _u('o3', 20, 4, '接口联调那边呢？', raw_speaker_id='win:1', audio_events=['BGM']),
            _u('o4', 25, 4, '明天上午联调', raw_speaker_id='win:2', audio_events=['BGM']),
        ]
        res_veto = l1.run_l1_window(self.win_bounds, utts_office_bgm, speaker_reg=self.spk_reg)
        self.assertEqual(res_veto['scenes'][0]['scene_type'], 'in_person_chat')

        # Path-3: mic + Bilibili edu window
        utts_p3 = [
            _u('p1', 10, 15, '今天我们看下响应式架构布局的源码实现', raw_speaker_id='win:5'),
            _u('p2', 26, 15, '父容器会把约束条件传递给子组件', raw_speaker_id='win:5'),
        ]
        scr_p3 = {
            'alive_special_spans': [
                _scr_span(
                    'b1', 0, 60, 'chrome.exe', 'Qt Quick 架构实战 - bilibili', domain='bilibili.com',
                    category='media_edu',
                )
            ]
        }
        res_p3 = l1.run_l1_window(self.win_bounds, utts_p3, screen_spans=scr_p3, speaker_reg=self.spk_reg)
        self.assertEqual(res_p3['scenes'][0]['scene_type'], 'media_consumption')
        self.assertEqual(res_p3['scenes'][0]['media_ingest_path'], 'mic_with_win_ctx')

        # Path-1: English YouTube tech talk + Chinese commentary -> single scene, not split by lang shift
        utts_en_cn = [
            _u(
                'y1', 10, 15, 'Welcome to this architecture deep dive on memory systems', channel='sys', lang='en',
                raw_speaker_id='win:4',
            ),
            _u(
                'y2', 26, 5, '这个分层记忆设计很不错，下周用到 ReEng 里', channel='mic', lang='zh',
                raw_speaker_id='win:1',
            ),
            _u(
                'y3', 32, 15, 'Next we examine bitemporal knowledge graphs', channel='sys', lang='en',
                raw_speaker_id='win:4',
            ),
        ]
        scr_yt = {
            'alive_special_spans': [
                _scr_span(
                    'yt1', 0, 60, 'chrome.exe', 'Memory Architecture Tutorial', domain='youtube.com',
                    category='media_edu',
                )
            ]
        }
        res_yt = l1.run_l1_window(self.win_bounds, utts_en_cn, screen_spans=scr_yt, speaker_reg=self.spk_reg)
        self.assertEqual(len(res_yt['scenes']), 1)
        self.assertTrue(res_yt['scenes'][0]['has_user_commentary'])

        # A chunk of three 28 s SenseVoice slices, one of them music, must not turn a meeting into entertainment
        utts_3slice = [
            _u(
                'm1', 10, 5, '大家早上好，先听一段开场音乐', channel='mic', raw_speaker_id='win:1',
                audio_events=['BGM'], tag_win=(0, 28),
            ),
            _u(
                'm2', 35, 6, '现在进入接口联调报价评审', channel='sys', raw_speaker_id='win:2', audio_events=['Speech'],
                tag_win=(28, 56),
            ),
            _u(
                'm3', 65, 6, '我这边确认下周三交付', channel='mic', raw_speaker_id='win:1', audio_events=['Speech'],
                tag_win=(56, 84),
            ),
        ]
        res_3s = l1.run_l1_window(self.win_bounds, utts_3slice, speaker_reg=self.spk_reg)
        self.assertEqual(res_3s['scenes'][0]['scene_type'], 'call')

    def test_cross_device_win_iphone_12s_clock_drift_dedup(self) -> None:
        # WIN dual-track + iPhone single-track shifted by +12s -> merged into 1 Scene, iPhone marked secondary
        win_utts = [
            _u('w1', 100, 4, '我们今天确认报价单二档方案', channel='mic', device_id='win', raw_speaker_id='win:1'),
            _u('w2', 108, 4, '含税运输费大概两百元左右', channel='sys', device_id='win', raw_speaker_id='win:2'),
            _u('w3', 116, 4, '好那就按二档周五前发邮箱', channel='mic', device_id='win', raw_speaker_id='win:1'),
            _u('w4', 124, 4, '下午四点前发出修改版报价单', channel='sys', device_id='win', raw_speaker_id='win:2'),
        ]
        iphone_utts = [
            _u('i1', 112, 4, '我们今天确认报价单二档方案', channel='mic', device_id='iphone'),
            _u('i2', 120, 4, '含税运输费大概两百元左右', channel='mic', device_id='iphone'),
            _u('i3', 128, 4, '好那就按二档周五前发邮箱', channel='mic', device_id='iphone'),
            _u('i4', 136, 4, '下午四点前发出修改版报价单', channel='mic', device_id='iphone'),
        ]
        res = l1.run_l1_window(self.win_bounds, win_utts + iphone_utts, speaker_reg=self.spk_reg)
        self.assertEqual(len(res['scenes']), 1)
        scn = res['scenes'][0]
        self.assertEqual(scn['primary_device_id'], 'win')
        sec_utts = [u for u in scn['utterances'] if u['track_role'] == 'secondary']
        self.assertEqual(len(sec_utts), 4)
        self.assertEqual(res['diagnostics']['cross_device_merges'], 1)

    def test_ongoing_meeting_superset_growth_inherits_id_without_duplicate(self) -> None:
        # Simulate a live meeting growing from 10 utts to 30 utts (symmetric sim drops well below 0.70,
        # while cov_old == 1.0). Must inherit the exact same scene_id instead of minting a duplicate!
        utts_1 = [
            _u(
                f'g{k}', 100 + k * 10, 5, f'第{k}轮讨论绩效与排期方案', channel='mic' if k % 2 == 0 else 'sys',
                raw_speaker_id='win:1' if k % 2 == 0 else 'win:2',
            )
            for k in range(10)
        ]
        r1 = l1.run_l1_window(self.win_bounds, utts_1, speaker_reg=self.spk_reg)
        self.assertEqual(len(r1['scenes']), 1)
        orig_id = r1['scenes'][0]['scene_id']

        utts_2 = utts_1 + [
            _u(
                f'g{k}', 100 + k * 10, 5, f'继续深入讨论第{k}项交付细则', channel='mic' if k % 2 == 0 else 'sys',
                raw_speaker_id='win:1' if k % 2 == 0 else 'win:2',
            )
            for k in range(10, 30)
        ]
        r2 = l1.run_l1_window(self.win_bounds, utts_2, prev_scenes=r1['scenes'], speaker_reg=self.spk_reg)
        self.assertEqual(len(r2['scenes']), 1)
        self.assertEqual(r2['scenes'][0]['scene_id'], orig_id)
        self.assertEqual(r2['redirects'], [])
        self.assertEqual(r2['orphaned_scene_ids'], [])

    def test_media_overlaps_prevents_device_switch_shattering_and_keeps_tail(self) -> None:
        # WIN & iPhone capture the same meeting with dissimilar ASR wording (text xcorr < 0.65),
        # verified by audio media_overlaps on [100s..180s], and iPhone continues alone on [230s..270s].
        win_utts = [
            _u('w1', 100, 6, '这里主要确认监控台上线节点', channel='mic', device_id='win', raw_speaker_id='win:1'),
            _u('w2', 120, 6, '后台数据需要按小时聚合汇总', channel='mic', device_id='win', raw_speaker_id='win:2'),
            _u('w3', 140, 6, '前端页面展示异常节点告警', channel='mic', device_id='win', raw_speaker_id='win:1'),
            _u('w4', 160, 6, '周五下午发给研发团队联调', channel='mic', device_id='win', raw_speaker_id='win:2'),
        ]
        iphone_utts = [
            _u(
                'i1', 108, 6, '咱们核对一下轨迹台发布时间', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:1',
            ),
            _u(
                'i2', 128, 6, '服务端每小时统计一次轨迹', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:2',
            ),
            _u(
                'i3', 148, 6, '客户端标红风险位置提示', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:1',
            ),
            _u(
                'i4', 168, 6, '本周五前同步技术侧测试', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:2',
            ),
            # Non-overlapping tail where only iPhone kept recording
            _u(
                'i5', 235, 6, '最后补充一句客户验收标准', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:1',
            ),
            _u(
                'i6', 250, 6, '下周一上午现场演示确认', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:2',
            ),
        ]
        media_overlaps = [{
            'media_id': 'med_ip_1',
            'device_id': 'iphone',
            'other_source': 'desktop_win:mic',
            'other_device_id': 'win',
            'overlap_start_ms': BASE_UTC_MS + 100_000,
            'overlap_end_ms': BASE_UTC_MS + 180_000,
            'lag_ms': 0,
            'score': 0.92,
        }]
        res = l1.run_l1_window(
            self.win_bounds,
            win_utts + iphone_utts,
            speaker_reg=self.spk_reg,
            media_overlaps=media_overlaps,
        )
        # Must NOT shatter into alternating win/iphone fragments!
        self.assertEqual(len(res['scenes']), 1)
        scn = res['scenes'][0]
        by_uid = {u['utterance_id']: u for u in scn['utterances']}
        for ov_uid in ('i1', 'i2', 'i3', 'i4'):
            self.assertEqual(by_uid[ov_uid]['track_role'], 'secondary')
        # Non-overlapping iPhone tail preserved as primary!
        for tail_uid in ('i5', 'i6'):
            self.assertEqual(by_uid[tail_uid]['track_role'], 'primary')

    def test_recompute_retires_orphaned_prev_scenes_inside_window_only(self) -> None:
        utts = [
            _u('u1', 100, 5, '我们确认一下下周二上线排期方案', channel='mic', raw_speaker_id='win:1'),
            _u('u2', 110, 5, '没问题我负责整理接口文档', channel='sys', raw_speaker_id='win:2'),
        ]
        prev_scenes = [
            # Stale ghost inside target_date whose utterances no longer exist
            {
                'scene_id': 'scn_ghost_inside',
                'primary_date': '2026-12-07',
                'start_ms': BASE_UTC_MS + 500_000,
                'end_ms': BASE_UTC_MS + 520_000,
                'speech_ms': 10_000,
                'lifecycle': 'sealed',
                'utterance_ids': ['u_deleted_1', 'u_deleted_2'],
            },
            # Neighboring-day scene outside target_date padding -> must NOT be retired!
            {
                'scene_id': 'scn_other_day',
                'primary_date': '2026-12-06',
                'start_ms': BASE_UTC_MS - 1_000_000,
                'end_ms': BASE_UTC_MS - 900_000,
                'speech_ms': 50_000,
                'lifecycle': 'sealed',
                'utterance_ids': ['u_prev_day'],
            },
        ]
        res = l1.run_l1_window(self.win_bounds, utts, prev_scenes=prev_scenes, speaker_reg=self.spk_reg)
        self.assertIn('scn_ghost_inside', res['orphaned_scene_ids'])
        self.assertNotIn('scn_other_day', res['orphaned_scene_ids'])

    def test_concurrent_interleaving_devices_do_not_shatter_without_media_overlaps(self) -> None:
        # Even without media_overlaps (e.g., export_time_minus_duration while WIN desk picks up faint chatter),
        # interleaved win/iphone utterances must NOT shatter into fragments, whereas a clean handoff still splits.
        utts = [
            _u('w1', 100, 5, '我们核对一下季度绩效考核口径', channel='mic', device_id='win', raw_speaker_id='win:1'),
            _u(
                'i1', 108, 5, '关于核心岗位指标拆分逻辑需要明确', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:1',
            ),
            _u('w2', 116, 5, '按月度还是按季度做复盘跟踪', channel='mic', device_id='win', raw_speaker_id='win:2'),
            _u(
                'i2', 124, 5, '建议先按季度试运行再逐步细化', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:2',
            ),
        ]
        res_inter = l1.run_l1_window(self.win_bounds, utts, speaker_reg=self.spk_reg)
        self.assertEqual(len(res_inter['scenes']), 1)

        # Clean non-interleaving handoff (win finishes, then iphone starts) still splits on device_switch
        handoff = [
            _u('h1', 100, 5, '在电脑上结束这段评审讨论', channel='mic', device_id='win', raw_speaker_id='win:1'),
            _u('h2', 110, 5, '好的电脑这边就先到这里', channel='mic', device_id='win', raw_speaker_id='win:2'),
            _u(
                'h3', 130, 5, '手机上单独记一条出门后的备忘', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:1',
            ),
            _u(
                'h4', 140, 5, '明天上午发给客户最终版本', channel='mic', device_id='iphone',
                raw_speaker_id='mobile:iphone:1',
            ),
        ]
        res_handoff = l1.run_l1_window(self.win_bounds, handoff, speaker_reg=self.spk_reg)
        self.assertEqual(len(res_handoff['scenes']), 2)

    def test_hard_cut_carries_speaker_into_cut_off_half_sentence(self) -> None:
        # Real case sp:21711/21712: same audio chunk, 0 ms gap, ASR put a full stop after a dangling "是"
        peer = {'display_name': '杨过', 'name_source': 'claimed'}
        reg = {'aliases': {}, 'directory': {'spk:person:yangguo': peer}}

        def chunked(u: dict, chunk_id: int) -> dict:
            u['audio_ref_json'] = f'{{"kind": "desktop_chunk", "chunk_id": {chunk_id}}}'
            return u

        utts = [
            chunked(_u('a1', 10, 2, '我考核的维度依然是。', speaker_ref='spk:person:yangguo'), 7),
            chunked(_u('b1', 12, 2.151, '8天的表就是你完没完成。', raw_speaker_id='sp:240'), 7),
            # complete clause before the cut: not a hard cut
            chunked(_u('a2', 30, 2, '这个方案我们定了。', speaker_ref='spk:person:yangguo'), 8),
            chunked(_u('b2', 32, 2, '那我回头整理一下。', raw_speaker_id='sp:240'), 8),
            # dangling clause but the next line is in another chunk: not a hard cut
            chunked(_u('a3', 50, 2, '下一步的重点就是。', speaker_ref='spk:person:yangguo'), 9),
            chunked(_u('b3', 52, 2, '先把接口对齐。', raw_speaker_id='sp:240'), 10),
            # dangling clause with a 400 ms gap: not a hard cut
            chunked(_u('a4', 70, 2, '我们要看的是。', speaker_ref='spk:person:yangguo'), 11),
            chunked(_u('b4', 72.4, 2, '交付的节奏。', raw_speaker_id='sp:240'), 11),
        ]
        res = l1.run_l1_window(self.win_bounds, utts, speaker_reg=reg)
        by_id = {u['utterance_id']: u for s in res['scenes'] for u in s['utterances']}
        self.assertEqual(by_id['b1']['effective_speaker_ref'], 'spk:person:yangguo')
        self.assertTrue(by_id['b1']['speaker_interpolated'])
        for uid in ('b2', 'b3', 'b4'):
            self.assertEqual(by_id[uid]['effective_speaker_ref'], 'spk:win:240', uid)
        # A strong label on the second half is never overwritten
        strong = [
            chunked(_u('c1', 10, 2, '我考核的维度依然是。', speaker_ref='spk:person:yangguo'), 7),
            chunked(_u('c2', 12, 2, '8天的表就是你完没完成。', speaker_ref='spk:self'), 7),
        ]
        res2 = l1.run_l1_window(self.win_bounds, strong, speaker_reg=reg)
        by_id2 = {u['utterance_id']: u for s in res2['scenes'] for u in s['utterances']}
        self.assertEqual(by_id2['c2']['effective_speaker_ref'], 'spk:self')

    def test_time_index_finds_what_a_full_scan_finds(self) -> None:
        rnd = random.Random(5)
        for size in (1, 2, 40):
            items = []
            for _ in range(size):
                start = rnd.randrange(600)
                items.append({'start_ms': start, 'end_ms': start + rnd.choice((0, 5, 30, 300))})
            items.sort(key=lambda x: x['start_ms'])
            index = l1.TimeIndex(items)
            for _ in range(60):
                lo = rnd.randrange(-50, 700)
                hi = lo + rnd.randrange(80)
                self.assertEqual(index.overlapping(lo, hi),
                                 [x for x in items if x['end_ms'] >= lo and x['start_ms'] <= hi])
            for i in range(1, size):
                radius = rnd.randrange(100)
                lo, hi = items[i - 1]['end_ms'] - radius, items[i]['start_ms'] + radius
                self.assertEqual(index.around(i, radius), (
                    [x for x in items[:i] if x['end_ms'] >= lo], [x for x in items[i:] if x['start_ms'] <= hi],
                ))
        self.assertEqual(l1.TimeIndex([]).overlapping(0, 10), [])


if __name__ == '__main__':
    unittest.main()
