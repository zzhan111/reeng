"""speaker_claim.py — CPU-only audio-visual cross-modal speaker claiming & alias resolution.

Combines 4 strictly local, 0-VRAM signals to propose human identity bindings for
unclaimed WIN (`spk:win:<id>`) and mobile (`spk:mobile:<dev>:<local>`) speaker clusters:
  1. `self_bootstrap`: frequent solo-mic utterances outside meetings/media -> `spk:self`
  2. `meeting_title_1on1`: 1-on-1 call/meeting window title matched to dominant interlocutor
  3. `im_chat_cooccur` / `l2_participant_hint`: overlapping non-redacted IM/meeting screen spans + L2 person names
  4. `self_intro_utterance`: explicit Chinese self-introduction or vocative address in adjacent turn
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from typing import Any

import reeng_fts as rfts
import screen_source as ssrc

from . import claim_scoring as sem_score
from . import schema as sem_schema
from . import semantic_db as sdb
from .l1_engine import TimeIndex
from .ulid import new_ulid

_GENERIC_NAME_STOPWORDS = frozenset({
    '会议', '会议室', '视频会议', '语音通话', '视频通话', '群聊', '大家', '各位', '同事', '客户',
    '老板', '老师', '朋友', '工程师', '产品', '测试', '自己', '本人', '这边', '那边', '那个', '这个',
    '这里', '那里', '觉得', '需要', '一个', '一个人', '不是', '可以', '已经', '负责', '现在',
    '说话人', '手机说话人', '发言人', '参会人', '参与者', '未知', '登录', '用户', '成员', '主持', '主持人',
    '甲方', '乙方', '丙方', '我看', '知道', '一下', '以为', '意思', '希望', '准备', '打算', '主要',
    '直接', '可能', '应该', '肯定', '确实', '真的', '其实', '然后', '所以', '但是', '不过', '如果',
    '因为', '这样', '那样', '什么', '怎么', '哪里', '时候', '今天', '明天', '昨天', '刚才', '之前',
    '之后', '以后', '以前', '我们', '你们', '他们', '她们', '咱们', '别人', '公司', '团队', '部门',
    '项目', '系统', '工具', '方案', '问题', '东西', '事情', '没有', '还是', '就是', '只是', '都是',
    '也是', '一样', '一般', '一直', '开始', '结束', '完成', '继续', '说一下', '看一下', '听一下',
    '消息', '微信', '钉钉', '飞书', '腾讯会议', 'Zoom', 'Huddle', 'Slack', 'Alma',
})

_PLACEHOLDER_SPEAKER_RE = re.compile(
    r'^(?:'
    r'(?:手机|桌面|本地|远程|未知)?(?:说话人|发言人|参会人|参与者|成员|用户|嘉宾|访客)\s*[:：#\-_]?\s*[A-Za-z0-9_.-]*'
    r'|speaker\s*[:#\-_]?\s*[A-Za-z0-9_.-]*'
    r'|spk:[A-Za-z0-9_.:-]+'
    r'|(?:win|mobile|iphone|sp):[A-Za-z0-9_.:-]+'
    r')$',
    re.I,
)

_TITLE_1ON1_PATTERNS = (
    re.compile(r'(?:与|和)([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9._-]{1,15})的(?:语音|视频|线上|微信|钉钉|飞书)?(?:通话|会议|沟通)'),
    re.compile(r'(?:钉钉|微信|飞书|腾讯会议|Zoom|Teams|WeChat|DingTalk|Feishu)(?:\s*(?:会议|通话|语音|视频))?\s*[-–—:|]\s*([\u4e00-\u9fff]{2,4}|[A-Za-z][A-Za-z0-9._-]{2,15})(?:的?(?:语音|视频)?通话)?$'),
    re.compile(r'^([\u4e00-\u9fff]{2,4})\s*[-–—|]\s*(?:微信|钉钉|飞书|通话|语音通话|视频通话)'),
)

_SELF_INTRO_RE = re.compile(
    r'(?:大家好[，,\s]*)?(?:我叫|我是|我这边是|这边是)\s*([\u4e00-\u9fff]{2,4})(?=[，,。！？\s]|$)'
)
_VOCATIVE_RE = re.compile(
    r'^([\u4e00-\u9fff]{2,4})[，,、\s]+(?:你|您|这边|看下|觉得|来说|讲一下|同步一下|确认一下)'
)

_IM_OR_MTG_APPS = frozenset({
    'dingtalk.exe', 'weixin.exe', 'wechat.exe', 'feishu.exe', 'lark.exe',
    'wemeetapp.exe', 'qq.exe', 'wxwork.exe', 'slack.exe', 'zoom.exe',
})


def _now_ms() -> int:
    return int(time.time() * 1000)


def _valid_person_name(name: str | None) -> str | None:
    s = str(name or '').strip()
    if len(s) < 2 or len(s) > 20:
        return None
    if s in _GENERIC_NAME_STOPWORDS:
        return None
    if _PLACEHOLDER_SPEAKER_RE.match(s):
        return None
    if any(tok in s for tok in ('通话', '会议', '消息', '群(', '群（', '记录', '说话人', '发言人', '未知')):
        return None
    if re.fullmatch(r'[\d\s._-]+', s):
        return None
    return s


def prune_invalid_pending_claims(con: sqlite3.Connection) -> int:
    """Remove pending speaker claim candidates whose suggested_name is a placeholder/stopword."""
    if not rfts.has_table(con, 'speaker_claim_candidates'):
        return 0
    rows = con.execute(
        "SELECT candidate_id, suggested_name, suggested_ref FROM speaker_claim_candidates WHERE status = 'pending'"
    ).fetchall()
    registered: set[str] = set()
    if rfts.has_table(con, 'speaker_registry'):
        # a claim pointing at an already-registered person keeps that person's name, however short
        registered = {
            str(x[0]) for x in con.execute(
                "SELECT speaker_ref FROM speaker_registry WHERE is_self = 1 "
                "OR name_source IN ('claimed', 'context_inferred')"
            )
        }
    bad_ids: list[str] = []
    for r in rows:
        if str(r['suggested_ref'] or '') == 'spk:self' or str(r['suggested_ref'] or '') in registered:
            continue
        if _valid_person_name(r['suggested_name']) is None:
            bad_ids.append(str(r['candidate_id']))
    if not bad_ids:
        return 0
    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        con.executemany('DELETE FROM speaker_claim_candidates WHERE candidate_id = ?', [(cid,) for cid in bad_ids])
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise
    return len(bad_ids)


def _canonical_raw_key(raw_id: Any, speaker_ref: str) -> tuple[str, str]:
    """Return `(raw_speaker_key, canonical_speaker_ref)`."""
    rs = str(raw_id or '').strip()
    sref = str(speaker_ref or 'spk:unknown').strip()
    # A CAM++-assigned ReEng ref is the identity; the screen source's raw id is a mixed-voice bucket and must
    # never become the claim key (binding `win:<n>` would hand the whole bucket to one person).
    if sref.startswith(('spk:wincl:', 'spk:mobile:')):
        return sref[4:], sref
    if rs:
        if rs.startswith('sp:'):
            rk = 'win:' + rs[3:]
        elif rs.isdigit():
            rk = 'win:' + rs
        elif rs.startswith('spk:'):
            rk = rs[4:]
        else:
            rk = rs
        canon_ref = sref if sref != 'spk:unknown' else f'spk:{rk}'
        return rk, canon_ref
    if sref.startswith('spk:mobile:'):
        return sref[4:], sref
    if sref.startswith('spk:win:'):
        return sref[4:], sref
    return '', sref


def _is_unclaimed_ref(
    speaker_ref: str,
    raw_key: str,
    claimed_refs: set[str],
    user_aliases: set[str],
) -> bool:
    if not speaker_ref or speaker_ref in ('spk:unknown', 'spk:self'):
        return False
    if speaker_ref in claimed_refs or raw_key in user_aliases:
        return False
    if speaker_ref.startswith('spk:person:'):
        return False
    return bool(raw_key)


def _extract_name_from_title(title: str) -> str | None:
    t = str(title or '').strip()
    if not t:
        return None
    for pat in _TITLE_1ON1_PATTERNS:
        m = pat.search(t)
        if m:
            cand = _valid_person_name(m.group(1))
            if cand:
                return cand
    return None


def _registered_names(con: sqlite3.Connection) -> dict[str, str]:
    """Names the registry already gives real people (not diarization labels): name -> speaker_ref."""
    out: dict[str, str] = {}
    if rfts.has_table(con, 'speaker_registry'):
        for ref, name in con.execute(
            'SELECT speaker_ref, display_name FROM speaker_registry '
            "WHERE name_source IN ('claimed', 'context_inferred')"
        ):
            nm = _valid_person_name(name)
            if nm:
                out.setdefault(nm, str(ref))
    return out


def _self_refs(con: sqlite3.Connection) -> set[str]:
    """spk:self and every ref the registry marks as the user."""
    refs = {'spk:self'}
    if rfts.has_table(con, 'speaker_registry'):
        refs |= {str(r[0]) for r in con.execute('SELECT speaker_ref FROM speaker_registry WHERE is_self = 1')}
    return refs


def _resolve_name(
    directory: sem_score.Directory | None, registered: dict[str, str], name: str
) -> tuple[str, str | None] | None:
    """(real name, linked ref) when `name` is a known person: in the directory by name, nickname or pinyin
    (李思 → 李四, 夜莺 → 张无忌), or already registered. None otherwise."""
    if directory is not None:
        hit = directory.match(name)
        if hit is not None:
            return str(hit[0]['real_name']), hit[0].get('speaker_ref')
    if name in registered:
        return name, registered[name]
    return None


def _load_claimed_state(con: sqlite3.Connection) -> tuple[set[str], set[str]]:
    claimed_refs: set[str] = set()
    user_aliases: set[str] = set()
    if rfts.has_table(con, 'speaker_registry'):
        for r in con.execute(
            "SELECT speaker_ref, name_source FROM speaker_registry WHERE name_source = 'claimed' OR is_self = 1"
        ):
            claimed_refs.add(str(r['speaker_ref']))
    if rfts.has_table(con, 'speaker_aliases'):
        for r in con.execute(
            "SELECT raw_speaker_key, bound_by, speaker_ref FROM speaker_aliases WHERE bound_by = 'user'"
        ):
            user_aliases.add(str(r['raw_speaker_key']))
            claimed_refs.add(str(r['speaker_ref']))
    return claimed_refs, user_aliases


class _ChatWindows:
    """IM and meeting windows since `cutoff_ms`, looked up by time; their long text is read only on demand."""

    def __init__(self, con: sqlite3.Connection, cutoff_ms: int) -> None:
        self._con = con
        apps = ','.join('?' * len(_IM_OR_MTG_APPS))
        self._index = TimeIndex([
            dict(r)
            for r in con.execute(
                'SELECT rowid AS row_id, span_id, start_ms, end_ms, app_name, window_title, category '
                'FROM l0_screen_spans WHERE redacted = 0 AND end_ms >= ? '
                f"AND (lower(app_name) IN ({apps}) OR category IN ('meeting_active', 'im_chat_main', 'im_chat')) "
                'ORDER BY start_ms, rowid',
                (cutoff_ms, *_IM_OR_MTG_APPS),
            )
        ] if rfts.has_table(con, 'l0_screen_spans') else [])

    def around(self, start_ms: int, end_ms: int, pad_ms: int = 180_000) -> list[dict[str, Any]]:
        """The windows within `pad_ms` of a scene, by start."""
        return self._index.overlapping(start_ms - pad_ms, end_ms + pad_ms)

    def shows(self, window: dict[str, Any], name: str) -> bool:
        if 'text' not in window:
            row = self._con.execute(
                'SELECT text_clean FROM l0_screen_spans WHERE rowid = ?', (window['row_id'],)
            ).fetchone()  # None: another process removed the span since the index was read
            window['text'] = f"{window['window_title'] or ''} {row and row['text_clean'] or ''}"
        return name in window['text']


def discover_speaker_claims(
    con: sqlite3.Connection,
    *,
    days: int = 30,
    auto_apply: bool = False,
    auto_threshold: float = 0.85,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Discover audio-visual speaker identity claim candidates across L0/L1/L2 + screen spans."""
    t0 = _now_ms()
    sem_schema.ensure_semantic_schema(con)
    ts_now = t0 if now_ms is None else int(now_ms)
    cutoff_ms = ts_now - int(days) * 86_400_000

    claimed_refs, user_aliases = _load_claimed_state(con)
    # With a people directory, spoken names must belong to a real person: a vocative needs a directory or
    # registry hit; a self-introduction outside both stays, capped at review and marked out of directory.
    # Without one (people_sync has not run yet) the rules behave as before.
    directory = sem_score.load_directory(con)
    registered = _registered_names(con)
    self_refs = _self_refs(con)
    chats = _ChatWindows(con, cutoff_ms)

    scene_rows = [
        dict(r)
        for r in con.execute(
            "SELECT * FROM l1_scenes WHERE lifecycle != 'tombstoned' AND end_ms >= ? ORDER BY start_ms ASC",
            (cutoff_ms,),
        )
    ] if rfts.has_table(con, 'l1_scenes') else []

    # Bucket: (raw_key, suggested_name) -> observation list
    ObsKey = tuple[str, str]
    obs_map: dict[ObsKey, list[dict[str, Any]]] = defaultdict(list)
    meta_by_key: dict[str, str] = {}  # raw_key -> canonical speaker_ref

    # ---- Signal 1: self_bootstrap from solo mic utterances (>= 2.0s, outside meetings/media) ----
    if 'spk:self' not in claimed_refs:
        solo_counts: Counter[tuple[str, str]] = Counter()
        total_solo = 0
        utt_rows = con.execute(
            "SELECT utterance_id, raw_speaker_id, speaker_ref, start_ms, end_ms "
            "FROM l0_utterances WHERE channel = 'mic' AND start_ms >= ? AND (end_ms - start_ms) >= 2000 "
            "AND speaker_ref != 'spk:unknown'",
            (cutoff_ms,),
        ).fetchall()
        for ur in utt_rows:
            s_ms, e_ms = int(ur['start_ms']), int(ur['end_ms'])
            in_mtg_or_med = any(
                sc['start_ms'] <= e_ms and sc['end_ms'] >= s_ms
                and sc['scene_type'] in ('meeting', 'call', 'media_consumption')
                for sc in scene_rows
            )
            if in_mtg_or_med:
                continue
            rk, cref = _canonical_raw_key(ur['raw_speaker_id'], ur['speaker_ref'])
            if _is_unclaimed_ref(cref, rk, claimed_refs, user_aliases):
                solo_counts[(rk, cref)] += 1
                total_solo += 1
                meta_by_key[rk] = cref
        if total_solo >= 5 and solo_counts:
            (top_rk, _), top_cnt = solo_counts.most_common(1)[0]
            ratio = top_cnt / float(total_solo)
            if top_cnt >= 5 and ratio >= 0.60:
                conf = round(min(0.92, 0.65 + 0.27 * ratio), 3)
                obs_map[(top_rk, '我')].append({
                    'kind': 'self_bootstrap',
                    'suggested_ref': 'spk:self',
                    'confidence': conf,
                    'scene_id': None,
                    'detail': f'solo_mic_ratio={ratio:.2f} ({top_cnt}/{total_solo})',
                })

    # ---- Signals 2, 3, 4: per-scene cross-modal analysis ----
    for sc in scene_rows:
        sid = str(sc['scene_id'])
        s_ms, e_ms = int(sc['start_ms']), int(sc['end_ms'])
        sc_type = str(sc['scene_type'])

        sc_utts = [
            dict(r)
            for r in con.execute(
                'SELECT su.local_idx, su.track_role, su.effective_speaker_ref, u.utterance_id, u.channel, '
                'u.start_ms, u.end_ms, u.text_clean, u.raw_speaker_id, u.speaker_ref '
                'FROM l1_scene_utterances su JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
                'WHERE su.scene_id = ? ORDER BY su.local_idx ASC',
                (sid,),
            )
        ]
        if not sc_utts:
            continue

        non_self_counts: Counter[str] = Counter()
        rk_for_ref: dict[str, str] = {}
        for u in sc_utts:
            if u['track_role'] in ('media', 'probable_echo'):
                continue
            rk, cref = _canonical_raw_key(u['raw_speaker_id'], u['effective_speaker_ref'])
            if _is_unclaimed_ref(cref, rk, claimed_refs, user_aliases):
                non_self_counts[cref] += 1
                rk_for_ref[cref] = rk
                meta_by_key[rk] = cref

        windows = chats.around(s_ms, e_ms)

        # Signal 2: 1-on-1 call/meeting window title matched to dominant unknown interlocutor
        total_non_self = sum(non_self_counts.values())
        if sc_type in ('call', 'meeting') and non_self_counts and total_non_self > 0:
            dom_ref, dom_cnt = non_self_counts.most_common(1)[0]
            if len(non_self_counts) <= 2 and (dom_cnt / float(total_non_self)) >= 0.70:
                title_names: list[tuple[str, str]] = []
                for sp in windows:
                    app_low = str(sp.get('app_name') or '').lower()
                    if app_low in _IM_OR_MTG_APPS or sp.get('category') in ('meeting_active', 'im_chat_main'):
                        nm = _extract_name_from_title(sp.get('window_title') or '')
                        if nm:
                            title_names.append((nm, str(sp.get('span_id'))))
                for nm, spid in title_names:
                    rk = rk_for_ref[dom_ref]
                    obs_map[(rk, nm)].append({
                        'kind': 'meeting_title_1on1',
                        'suggested_ref': None,
                        'confidence': 0.80,
                        'scene_id': sid,
                        'span_id': spid,
                        'detail': f'1on1_title={nm}, dom_ratio={dom_cnt}/{total_non_self}',
                    })

        # Signal 3: IM OCR / screen span text co-occurrence + L2 participant/person hints
        l2_row = con.execute(
            "SELECT payload_json FROM l2_extractions WHERE scene_id = ? AND is_active = 1 "
            "AND extraction_status IN ('ok','commentary_only') LIMIT 1",
            (sid,),
        ).fetchone()
        if l2_row is not None:
            try:
                l2_data = json.loads(l2_row['payload_json'] or '{}')
            except ValueError:
                l2_data = {}
            l2_people: list[str] = []
            for ent in l2_data.get('entities') or []:
                if ent.get('kind') == 'person':
                    nm = _valid_person_name(ent.get('canonical_name'))
                    if nm and nm not in l2_people:
                        l2_people.append(nm)
            for part in l2_data.get('participants') or []:
                pref = str(part.get('speaker_ref') or '')
                pdisp = _valid_person_name(part.get('display_name'))
                if pdisp and not pdisp.startswith('spk:') and pref in non_self_counts:
                    rk = rk_for_ref[pref]
                    obs_map[(rk, pdisp)].append({
                        'kind': 'l2_participant_hint',
                        'suggested_ref': None,
                        'confidence': 0.68,
                        'scene_id': sid,
                        'detail': 'l2_participant_hint',
                    })

            if len(non_self_counts) == 1:
                # One unclaimed speaker, and a chat window of that time shows a person the scene mentions
                [only_ref] = non_self_counts
                for nm in l2_people:
                    if any(chats.shows(w, nm) for w in windows):
                        obs_map[(rk_for_ref[only_ref], nm)].append({
                            'kind': 'im_chat_cooccur',
                            'suggested_ref': None,
                            'confidence': 0.78,
                            'scene_id': sid,
                            'detail': 'im_screen_plus_l2_person',
                        })

        # Signal 4: Explicit self-intro ("我叫赵六") or vocative address ("张三，你觉得...")
        for idx, u in enumerate(sc_utts):
            if u['track_role'] in ('media', 'probable_echo'):
                continue
            rk, cref = _canonical_raw_key(u['raw_speaker_id'], u['effective_speaker_ref'])
            txt = str(u.get('text_clean') or '').strip()

            # 4a: Speaker introduces themselves
            m_self = _SELF_INTRO_RE.search(txt)
            if m_self and _is_unclaimed_ref(cref, rk, claimed_refs, user_aliases):
                nm = _valid_person_name(m_self.group(1))
                known = _resolve_name(directory, registered, nm) if nm else None
                if known and known[1] in self_refs:
                    pass  # the user's own name: another voice is never pointed at spk:self (self_bootstrap does that)
                elif nm and (known or directory is None):
                    obs_map[(rk, known[0] if known else nm)].append({
                        'kind': 'self_intro_utterance',
                        'suggested_ref': known[1] if known else None,
                        'confidence': 0.86,
                        'scene_id': sid,
                        'utterance_id': u['utterance_id'],
                        'detail': 'self_intro_utterance',
                        **({'heard_as': nm} if known and known[0] != nm else {}),
                    })
                elif nm:
                    obs_map[(rk, nm)].append({
                        'kind': 'self_intro_utterance',
                        'suggested_ref': None,
                        'confidence': 0.6,
                        'scene_id': sid,
                        'utterance_id': u['utterance_id'],
                        'detail': 'self_intro_out_of_directory',
                    })

            # 4b: Vocative in previous turn addressing next unclaimed speaker within <= 5s
            if idx + 1 < len(sc_utts):
                nxt = sc_utts[idx + 1]
                gap_ms = int(nxt['start_ms']) - int(u['end_ms'])
                nxt_rk, nxt_ref = _canonical_raw_key(nxt['raw_speaker_id'], nxt['effective_speaker_ref'])
                if (
                    0 <= gap_ms <= 5_000
                    and nxt_ref != cref
                    and _is_unclaimed_ref(nxt_ref, nxt_rk, claimed_refs, user_aliases)
                ):
                    m_voc = _VOCATIVE_RE.match(txt)
                    nm = _valid_person_name(m_voc.group(1)) if m_voc else None
                    known = _resolve_name(directory, registered, nm) if nm else None
                    # 「对呀，你…」 is not a name: without a directory hit a vocative is dropped;
                    # the user's own name addressed to another voice is dropped too
                    if nm and (known or directory is None) and not (known and known[1] in self_refs):
                        obs_map[(nxt_rk, known[0] if known else nm)].append({
                            'kind': 'self_intro_utterance',
                            'suggested_ref': known[1] if known else None,
                            'confidence': 0.76,
                            'scene_id': sid,
                            'utterance_id': nxt['utterance_id'],
                            'detail': 'adjacent_vocative_address',
                            **({'heard_as': nm} if known and known[0] != nm else {}),
                        })

    # Aggregate confidence per (raw_key, suggested_name) and persist cleanly
    by_raw_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (rk, name), ev_list in obs_map.items():
        distinct_kinds = sorted({e['kind'] for e in ev_list})
        distinct_scenes = {e['scene_id'] for e in ev_list if e.get('scene_id')}
        max_base = max(float(e['confidence']) for e in ev_list)
        multi_kind_bonus = 0.08 * max(0, len(distinct_kinds) - 1)
        multi_scene_bonus = 0.04 * max(0, len(distinct_scenes) - 1)
        agg_conf = round(min(0.98, max_base + multi_kind_bonus + multi_scene_bonus), 3)
        ekind = 'multi_signal' if len(distinct_kinds) > 1 else distinct_kinds[0]
        sugg_ref = next((e['suggested_ref'] for e in ev_list if e.get('suggested_ref')), None)
        by_raw_key[rk].append({
            'raw_speaker_key': rk,
            'speaker_ref': meta_by_key.get(rk, f'spk:{rk}'),
            'suggested_name': name,
            'suggested_ref': sugg_ref,
            'evidence_kind': ekind,
            'confidence': agg_conf,
            'supporting_scenes': max(1, len(distinct_scenes)),
            'evidence': ev_list[:10],
        })

    stats = {'ok': True, 'candidates_upserted': 0, 'auto_applied': 0, 'conflicts_guarded': 0, 'took_ms': 0}
    to_auto_apply: list[tuple[str, dict[str, Any]]] = []

    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        for rk, cands in by_raw_key.items():
            cands.sort(key=lambda c: c['confidence'], reverse=True)
            for c in cands:
                cid = new_ulid('spkc_', ts_ms=ts_now)
                prev = con.execute(
                    'SELECT evidence_json FROM speaker_claim_candidates '
                    'WHERE raw_speaker_key = ? AND suggested_name = ? '
                    "AND status = 'pending' AND evidence_json LIKE '%agent_proposal%'",
                    (c['raw_speaker_key'], c['suggested_name']),
                ).fetchone()
                if prev is not None:  # an agent's reasons survive rediscovery (the upsert replaces the evidence)
                    kept = [e for e in json.loads(prev[0] or '[]')
                            if isinstance(e, dict) and e.get('kind') == 'agent_proposal']
                    c['evidence'] = [*c['evidence'], *kept]
                con.execute(
                    'INSERT INTO speaker_claim_candidates '
                    '(candidate_id, raw_speaker_key, speaker_ref, suggested_name, suggested_ref, evidence_kind, '
                    'confidence, supporting_scenes, evidence_json, status, created_at_ms, updated_at_ms) '
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?) "
                    'ON CONFLICT(raw_speaker_key, suggested_name) DO UPDATE SET '
                    'speaker_ref=excluded.speaker_ref, '
                    'suggested_ref=COALESCE(excluded.suggested_ref, speaker_claim_candidates.suggested_ref), '
                    'evidence_kind=excluded.evidence_kind, confidence=MAX(speaker_claim_candidates.confidence, '
                    'excluded.confidence), '
                    'supporting_scenes=MAX(speaker_claim_candidates.supporting_scenes, excluded.supporting_scenes), '
                    "evidence_json=CASE WHEN speaker_claim_candidates.evidence_json LIKE '%win_voice_similarity%' "
                    'THEN speaker_claim_candidates.evidence_json ELSE excluded.evidence_json END, '
                    'updated_at_ms=excluded.updated_at_ms '
                    "WHERE speaker_claim_candidates.status = 'pending'",
                    (
                        cid, c['raw_speaker_key'], c['speaker_ref'], c['suggested_name'],
                        c['suggested_ref'], c['evidence_kind'], c['confidence'], c['supporting_scenes'],
                        json.dumps(c['evidence'], ensure_ascii=False), ts_now, ts_now,
                    ),
                )
                stats['candidates_upserted'] += 1

            # Check auto_apply eligibility with conflict-margin guard
            if auto_apply and cands:
                top = cands[0]
                runner_up_conf = cands[1]['confidence'] if len(cands) > 1 else 0.0
                margin = top['confidence'] - runner_up_conf
                if top['confidence'] >= auto_threshold and margin >= 0.15:
                    row = con.execute(
                        'SELECT candidate_id, status FROM speaker_claim_candidates WHERE raw_speaker_key = ? '
                        'AND suggested_name = ?',
                        (rk, top['suggested_name']),
                    ).fetchone()
                    if row and row['status'] == 'pending':
                        to_auto_apply.append((str(row['candidate_id']), top))
                elif top['confidence'] >= auto_threshold and len(cands) > 1:
                    stats['conflicts_guarded'] += 1

        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    for cand_id, top in to_auto_apply:
        if top['raw_speaker_key'] in user_aliases:
            continue
        # Only the self-bootstrap binds a voice to another ref unreviewed. A name heard in speech names the
        # voice's own ref: merging it into a directory person's voice on one (possibly homophone) match needs review.
        kinds = {e.get('kind') for e in top.get('evidence') or []}
        if top['suggested_ref'] == 'spk:self' and kinds == {'self_bootstrap'}:
            target_ref = 'spk:self'
        elif top['suggested_ref'] and top['suggested_ref'] in self_refs:
            continue
        else:
            target_ref = top['speaker_ref']
        is_self = (target_ref == 'spk:self')
        auto_tx = con.in_transaction
        if not auto_tx:
            con.execute('BEGIN IMMEDIATE')
        try:
            con.execute(
                'INSERT INTO speaker_registry (speaker_ref, display_name, name_source, is_self, calibration_state, '
                'updated_at_ms) '
                "VALUES (?, ?, 'context_inferred', ?, ?, ?) "
                'ON CONFLICT(speaker_ref) DO UPDATE SET '
                "display_name=CASE WHEN speaker_registry.name_source='claimed' THEN speaker_registry.display_name ELSE "
                "excluded.display_name END, "
                "name_source=CASE WHEN speaker_registry.name_source='claimed' THEN 'claimed' ELSE 'context_inferred' "
                "END, "
                'updated_at_ms=excluded.updated_at_ms',
                (
                    target_ref, top['suggested_name'], 1 if is_self else 0, 'confirmed' if is_self else 'uncalibrated',
                    ts_now,
                ),
            )
            sem_schema.reindex_speaker_facts(con, target_ref)
            con.execute(
                'INSERT INTO speaker_aliases (raw_speaker_key, speaker_ref, bound_at_ms, bound_by) '
                "VALUES (?, ?, ?, 'auto') ON CONFLICT(raw_speaker_key) DO UPDATE SET "
                "speaker_ref=CASE WHEN speaker_aliases.bound_by='user' THEN speaker_aliases.speaker_ref ELSE "
                "excluded.speaker_ref END, "
                "bound_at_ms=excluded.bound_at_ms WHERE speaker_aliases.bound_by != 'user'",
                (top['raw_speaker_key'], target_ref, ts_now),
            )
            con.execute(
                "UPDATE speaker_claim_candidates SET status='auto_applied', updated_at_ms=? WHERE candidate_id=?",
                (ts_now, cand_id),
            )
            if not auto_tx:
                con.commit()
            stats['auto_applied'] += 1
        except BaseException:
            if not auto_tx and con.in_transaction:
                con.rollback()
            raise

    stats['pruned_invalid'] = prune_invalid_pending_claims(con)
    stats['scoring'] = sem_score.score_pending_claims(con)
    stats['took_ms'] = _now_ms() - t0
    return stats


def query_speaker_claims(
    con: sqlite3.Connection,
    *,
    status: str = 'pending',
    limit: int = 50,
) -> dict[str, Any]:
    """Read-only query for speaker claim candidates."""
    if not rfts.has_table(con, 'speaker_claim_candidates'):
        return {'ok': True, 'count': 0, 'candidates': []}
    where = '' if status == 'all' else 'WHERE status = ?'
    params: list[Any] = [] if status == 'all' else [status]
    params.append(int(limit))
    rows = con.execute(
        f'SELECT * FROM speaker_claim_candidates {where} ORDER BY confidence DESC, supporting_scenes DESC LIMIT ?',
        params,
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            ev = json.loads(r['evidence_json'] or '[]')
        except ValueError:
            ev = []
        out.append({
            'candidate_id': r['candidate_id'],
            'raw_speaker_key': r['raw_speaker_key'],
            'speaker_ref': r['speaker_ref'],
            'suggested_name': r['suggested_name'],
            'suggested_ref': r['suggested_ref'],
            'evidence_kind': r['evidence_kind'],
            'confidence': float(r['confidence']),
            'supporting_scenes': int(r['supporting_scenes']),
            'status': r['status'],
            'score': next((e for e in ev if isinstance(e, dict) and e.get('kind') == 'score'), None),
            'evidence': ev,
        })
    return {'ok': True, 'status': status, 'count': len(out), 'candidates': out}


def _undo_claim_binding(con: sqlite3.Connection, row: sqlite3.Row, *, now_ms: int) -> dict[str, Any]:
    """Undo what approving / auto-applying `row` bound (caller owns the transaction).

    Removes its alias unless the raw key was re-bound elsewhere since, and takes back the name it gave the
    anonymous voice itself unless that name was changed again since. Re-runs the days either way touched.
    """
    raw_key = str(row['raw_speaker_key'])
    target = str(row['suggested_ref'] or row['speaker_ref'])
    cur = con.execute('SELECT speaker_ref FROM speaker_aliases WHERE raw_speaker_key = ?', (raw_key,)).fetchone()
    if cur is not None and str(cur[0]) == target:
        out = sdb.unbind_speaker_alias(con, raw_key, expected_ref=target)
    else:
        out = {'ok': True, 'raw_speaker_key': raw_key, 'removed': False,
               'bound_elsewhere': str(cur[0]) if cur is not None else None}
    own_ref = raw_key if raw_key.startswith('spk:') else f'spk:{raw_key}'
    label = sdb.default_speaker_label(own_ref)
    name_reset = False
    if target == own_ref and label:
        name_reset = con.execute(
            "UPDATE speaker_registry SET display_name = ?, name_source = 'diarization_label', "
            "calibration_state = CASE WHEN calibration_state = 'claimed' THEN 'uncalibrated' "
            'ELSE calibration_state END, '
            "updated_at_ms = ? WHERE speaker_ref = ? AND is_self = 0 AND display_name = ? "
            "AND name_source IN ('claimed', 'context_inferred')",
            (label, now_ms, own_ref, str(row['suggested_name'])),
        ).rowcount > 0
        if name_reset:
            sem_schema.reindex_speaker_facts(con, own_ref)
        if name_reset and not out['removed']:
            # L1 treats a named and an anonymous voice differently: its days re-run even with no alias to drop
            out.update(sdb.enqueue_speaker_recompute(con, raw_key, reason='speaker_unbind'))
    return {**out, 'target_ref': target, 'name_reset': name_reset}


def _misassigned_since_bind(
    con: sqlite3.Connection, raw_key: str, target: str, bound_at_ms: int,
) -> dict[str, Any] | None:
    """Count WIN utterances the gallery put straight onto `target` while the bound wincl centroid was its prototype.

    Those L0 rows never went through the alias, so unbinding cannot tell them apart from the person's real
    matches; they are only reported.
    """
    if not raw_key.startswith('wincl:') or not target or not rfts.has_table(con, 'speaker_voiceprints'):
        return None
    import reeng_diarize as rdi  # numpy; only needed on this path

    vp = con.execute(
        'SELECT sample_count FROM speaker_voiceprints WHERE speaker_ref = ?', (f'spk:{raw_key}',)
    ).fetchone()
    if vp is None or int(vp[0] or 0) < rdi.WIN_CLUSTER_GALLERY_MIN_SAMPLES:
        return None
    r = con.execute(
        'SELECT COUNT(*), MIN(start_ms), MAX(start_ms) FROM l0_utterances '
        'WHERE speaker_ref = ? AND source_adapter = ? AND updated_at_ms >= ?',
        (target, ssrc.active().utterance_adapter, int(bound_at_ms)),
    ).fetchone()
    return {'count': int(r[0] or 0), 'first_start_ms': r[1], 'last_start_ms': r[2], 'since_ms': int(bound_at_ms)}


def revert_speaker_claim(con: sqlite3.Connection, candidate_id: str) -> dict[str, Any]:
    """Undo an approved or auto-applied claim and put it back up for review (`pending`).

    Drops its binding (see `_undo_claim_binding`), re-runs the affected days, and re-opens the sibling claims that
    approving it rejected. Approval stamps those siblings with its own `updated_at_ms`; a sibling rejected at any
    other moment was the user's own decision and stays rejected.
    """
    sem_schema.ensure_semantic_schema(con)
    row = con.execute('SELECT * FROM speaker_claim_candidates WHERE candidate_id = ?', (candidate_id,)).fetchone()
    if row is None:
        raise KeyError(f'speaker claim candidate not found: {candidate_id}')
    status = str(row['status'] or '')
    if status not in ('approved', 'auto_applied'):
        raise ValueError(f'only approved or auto_applied claims can be reverted (status={status!r})')
    raw_key = str(row['raw_speaker_key'])
    target = str(row['suggested_ref'] or row['speaker_ref'])
    alias = con.execute(
        'SELECT speaker_ref, bound_at_ms FROM speaker_aliases WHERE raw_speaker_key = ?', (raw_key,)
    ).fetchone()
    # read-only and possibly slow (no index on speaker_ref): before taking the write lock
    misassigned = (
        _misassigned_since_bind(con, raw_key, target, int(alias[1] or 0))
        if alias is not None and str(alias[0]) == target and target != f'spk:{raw_key}' else None
    )
    t_now = _now_ms()
    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        undo = _undo_claim_binding(con, row, now_ms=t_now)
        reopened: list[str] = []
        if status == 'approved':
            reopened = [
                str(r[0]) for r in con.execute(
                    'SELECT candidate_id FROM speaker_claim_candidates WHERE raw_speaker_key = ? AND candidate_id != ? '
                    "AND status = 'rejected' AND updated_at_ms = ?",
                    (raw_key, candidate_id, int(row['updated_at_ms'])),
                )
            ]
        con.executemany(
            "UPDATE speaker_claim_candidates SET status = 'pending', updated_at_ms = ? WHERE candidate_id = ?",
            [(t_now, cid) for cid in [candidate_id, *reopened]],
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise
    out = {'ok': True, 'candidate_id': candidate_id, 'previous_status': status, 'status': 'pending',
           'reopened_siblings': reopened, 'unbound': undo}
    if misassigned is not None:
        out['possibly_misassigned_since_bind'] = misassigned
    return out


def resolve_speaker_claim(
    con: sqlite3.Connection,
    candidate_id: str,
    *,
    approve: bool,
    target_speaker_ref: str | None = None,
) -> dict[str, Any]:
    """Approve or reject a speaker claim candidate (1-click binding).

    An approved claim is final here: to change or reject it, `revert_speaker_claim` it first. Rejecting an
    auto-applied claim also undoes its binding.
    """
    sem_schema.ensure_semantic_schema(con)
    row = con.execute('SELECT * FROM speaker_claim_candidates WHERE candidate_id = ?', (candidate_id,)).fetchone()
    if row is None:
        raise KeyError(f'speaker claim candidate not found: {candidate_id}')
    status = str(row['status'] or '')
    if status == 'approved':
        raise ValueError(f'speaker claim {candidate_id} is already approved; revert it first (speaker-claims --revert)')
    t_now = _now_ms()

    if not approve:
        undo = None
        outer_tx = con.in_transaction
        if not outer_tx:
            con.execute('BEGIN IMMEDIATE')
        try:
            if status == 'auto_applied':
                undo = _undo_claim_binding(con, row, now_ms=t_now)
            con.execute(
                "UPDATE speaker_claim_candidates SET status='rejected', updated_at_ms=? WHERE candidate_id=?",
                (t_now, candidate_id),
            )
            if not outer_tx:
                con.commit()
        except BaseException:
            if not outer_tx and con.in_transaction:
                con.rollback()
            raise
        out = {'ok': True, 'candidate_id': candidate_id, 'status': 'rejected'}
        if undo is not None:
            out['unbound'] = undo
        return out

    eff_ref = target_speaker_ref or row['suggested_ref'] or row['speaker_ref']
    is_self = (eff_ref == 'spk:self')
    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        ren_res = sdb.rename_speaker(
            con,
            eff_ref,
            str(row['suggested_name']),
            bind_raw_keys=[str(row['raw_speaker_key'])],
            is_self=is_self,
        )
        con.execute(
            "UPDATE speaker_claim_candidates SET status='approved', suggested_ref=?, updated_at_ms=? "
            "WHERE candidate_id=?",
            (eff_ref, t_now, candidate_id),
        )
        con.execute(
            "UPDATE speaker_claim_candidates SET status='rejected', updated_at_ms=? "
            "WHERE raw_speaker_key=? AND candidate_id != ? AND status='pending'",
            (t_now, row['raw_speaker_key'], candidate_id),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    return {
        'ok': True,
        'candidate_id': candidate_id,
        'status': 'approved',
        'speaker_ref': eff_ref,
        'display_name': row['suggested_name'],
        'rename_result': ren_res,
    }
