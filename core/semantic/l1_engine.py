"""l1_engine.py — pure-function 5-stage L1 scene segmentation & classification engine.

Zero disk, SQLite, or network IO. All external dependencies (including Stage 1B
LLM client) are injected as plain data structures or Protocol objects.
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import hashlib
import itertools
import json
import re
from typing import Any, Protocol

from .ulid import new_ulid

# ---------------------------------------------------------------------------
# Versioned Configuration (L1Config)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class L1Config:
    rule_schema_ver: str = 'l1_rules_v1.0'
    midnight_pad_ms: int = 1_800_000
    echo_window_ms: int = 3_000
    echo_jaccard_min: float = 0.75
    hard_gap_default_ms: int = 300_000
    hard_gap_alive_mtg_ms: int = 480_000
    soft_gap_scan_min_ms: int = 20_000
    soft_split_low: float = 0.45
    soft_split_high: float = 0.75
    long_scene_scan_ms: int = 2_100_000
    spk_interp_max_dur_ms: int = 2_000
    spk_interp_max_gap_ms: int = 5_000
    spk_interp_max_run: int = 3
    spk_interp_max_span_ms: int = 12_000
    spk_known_ratio_full: float = 0.40
    spk_known_ratio_zero: float = 0.20
    call_preempt_min_ms: int = 20_000
    interruption_split_ms: int = 60_000
    short_memo_floor_ms: int = 15_000
    solo_memo_merge_gap_ms: int = 120_000
    media_mic_auto_min: float = 0.80
    subwin_trigger_ms: int = 1_200_000
    subwin_target_ms: int = 900_000
    subwin_overlap_ms: int = 120_000
    scene_id_inherit_min: float = 0.70
    stage1b_timeout_ms: int = 15_000
    stage1b_breaker_fails: int = 3
    hardcut_max_gap_ms: int = 100

    def config_hash(self) -> str:
        payload = json.dumps(dataclasses.asdict(self), sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()[:12]
        return f'{self.rule_schema_ver}@{digest}'


class Stage1BClient(Protocol):
    model_tag: str

    def judge_boundary(self, req: dict[str, Any]) -> dict[str, Any]: ...

    def scan_long_scene(self, req: dict[str, Any]) -> dict[str, Any]: ...

    def disambiguate_type(self, req: dict[str, Any]) -> dict[str, Any]: ...


# ---------------------------------------------------------------------------
# Declarative Chinese Office & Media Signal Tables
# ---------------------------------------------------------------------------

MEETING_APPS = frozenset({
    'dingtalk.exe', 'feishu.exe', 'lark.exe', 'wemeetapp.exe',
    'wechat.exe', 'weixin.exe', 'zoom.exe', 'ms-teams.exe', 'teams.exe', 'slack.exe',
})
MEETING_DOMAINS = (
    'meet.google.com', 'meeting.tencent.com', 'vc.feishu.cn',
    'meetings.feishu.cn', 'zoom.us', 'teams.microsoft.com',
)
MEETING_SUBWINDOW_RE = re.compile(
    r'(?i)(视频会议|语音通话|视频通话|钉钉会议|飞书会议|腾讯会议|正在通话|会议中|'
    r'Zoom Meeting|Zoom Workplace - 会议|Huddle|会议室)'
)
MAIN_CHAT_TITLE_RE = re.compile(
    r'^(?:钉钉|飞书|微信|WeChat|Weixin|Slack|Microsoft Teams|Feishu|Lark)(?:\s*[-|].*消息)?$'
)

MEDIA_ENT_APPS = frozenset({
    'potplayer.exe', 'potplayermini64.exe', 'vlc.exe', 'mpv.exe',
    'spotify.exe', 'cloudmusic.exe', 'qqmusic.exe', 'steam.exe',
})
MEDIA_EDU_DOMAINS = frozenset({'coursera.org', 'udemy.com', 'edx.org', 'khanacademy.org', 'geekbang.org', 'imooc.com'})
MEDIA_ENT_DOMAINS = frozenset({
    'netflix.com', 'iqiyi.com', 'youku.com', 'douyin.com', 'twitch.tv',
    'music.163.com', 'y.qq.com', 'huya.com', 'douyu.com',
})
MEDIA_NEUTRAL_DOMAINS = frozenset({'bilibili.com', 'youtube.com', 'youtu.be'})
MEDIA_EDU_TITLE_RE = re.compile(
    r'(?i)(教程|课程|网课|实战|详解|原理|架构|编程|代码|lecture|tutorial|course|'
    r'python|qt|rust|c\+\+|llm|sql|算法|面试|公开课|演讲|keynote|talk)'
)
MEDIA_EDITORIAL_TITLE_RE = re.compile(r'(?i)(播客|podcast|访谈|interview|新闻|有声书|xiaoyuzhou|小宇宙)')
MEDIA_ENT_TITLE_RE = re.compile(r'(?i)(电影|剧集|第\d+集|番剧|综艺|鬼畜|音乐|歌单|实况|直播|mv|ost)')

_CJK_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')
_STRIP_PUNCT_RE = re.compile(r'[\s\W_]+', re.UNICODE)
_CLOSING_RITUAL_RE = re.compile(r'(先这样|今天就到这|先到这|拜拜|再见|辛苦各位|辛苦了|散会|下周见|回头聊)')
_OPENING_RITUAL_RE = re.compile(
    r'(能听到吗|听得到吗|大家好|各位好|开始过一下|我们开始|哈喽|hello|喂[,，]?\s*你好)', re.I
)

_MEMO_TRIGGER_RE = re.compile(
    r'(?i)(记一下|备忘|提醒我|别忘了|待会儿要|回头要|明天要|下周要|待办|todo)'
)
_ACTION_VERB_RE = re.compile(
    r'(?i)(发|改|查|约|买|写|确认|提交|回复|联系|整理|准备|同步|安排|更新|修|测|send|fix|check)'
)
_TIME_OR_OBJ_RE = re.compile(
    r'(?i)(今天|明天|后天|周[一二三四五六日天]|下周|上午|下午|晚上|点前|\d+点|报价|合同|文档|接口|代码|邮件|表|方案|李|总)'
)
_DEBUG_MUTTER_RE = re.compile(r'(怎么又报错|又挂了|卡死了|啥玩意|等一下|奇怪了|再试一次|卧槽|哎呀|嗯+|喂喂)')
_WEAK_BACKCHANNEL_RE = re.compile(r'^(?:嗯+|哦+|啊+|哈哈+|哇+|好的?|行|对|是的?|对的?|明白|了解|ok|yeah|yes)$', re.I)
_QUESTION_END_RE = re.compile(r'(?:[？?]|(?:吗|呢|吧|行吗|对吗|可以吗|好不好|是不是|能不能)[。！!]?)$')
_SHORT_ACK_RE = re.compile(r'^(?:好|好的|行|对|对的|可以|没问题|是的|嗯|明白|ok|yes|sure)[。！!]?$', re.I)
# A clause that ends on one of these words is unfinished, whatever punctuation ASR appended after it
_DANGLING_TAIL_RE = re.compile(
    r'(?:是|的|就是|在于|在|把|被|对|和|跟|与|给|让|要|会|能|说|讲|因为|所以|但是|而且|如果|然后|还是|或者|'
    r'以及|并且|就|等于|叫|为|从|到|往|向|比|像|有|一个|这个|那个|这些|那些)[\s，,。.、…]*$'
)

_WORK_NEGOTIATION_RE = re.compile(
    r'(报价|排期|联调|接口|合同|需求|上线|工期|客户|评审|[张王李]总|下周[一二三四五六]|周[一二三四五六]前)'
)
_MEDIA_GENRE_CUE_RE = re.compile(
    r'(欢迎来到本期|点击关注|一键三连|订阅频道|下面我们来看这段|本台消息|感谢收听|本期节目|小练习|作业)'
)

_NON_SPEECH_EVENTS = frozenset({'Music', 'BGM', 'Applause', 'Laughter', 'Cough', 'Sneeze'})
_MEDIA_EVENTS = frozenset({'Music', 'BGM', 'Applause', 'Laughter'})
_DEVICE_PRIORITY = {
    'win_dual': 5,
    'laptop_dual': 4,
    'win_single': 3,
    'recorder': 2,
    'mobile_single': 1,
}


# ---------------------------------------------------------------------------
# Text & Similarity Helpers
# ---------------------------------------------------------------------------


def _strip_text(text: str) -> str:
    return _STRIP_PUNCT_RE.sub('', (text or '').lower())


def _bigrams(s: str) -> set[str]:
    if not s:
        return set()
    if len(s) == 1:
        return {s}
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def bigram_jaccard(a: str, b: str) -> float:
    return _jaccard(_bigrams(_strip_text(a)), _bigrams(_strip_text(b)))


def _cjk_count(text: str) -> int:
    return len(_CJK_RE.findall(text or ''))


def _effective_char_count(text: str) -> int:
    return len(_strip_text(text))


def _sha256_hex(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return 'sha256:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()


class TimeIndex:
    """Items with `start_ms` and `end_ms`, in start order: finds those near a time without walking all of them."""

    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self._starts = [x['start_ms'] for x in items]
        self._latest_end = list(itertools.accumulate((x['end_ms'] for x in items), max))

    def overlapping(self, lo_ms: int, hi_ms: int) -> list[dict]:
        """Items that end at `lo_ms` or later and start at `hi_ms` or earlier."""
        first = bisect.bisect_left(self._latest_end, lo_ms)  # every item before this one ended earlier
        last = bisect.bisect_right(self._starts, hi_ms)
        return [x for x in self.items[first:last] if x['end_ms'] >= lo_ms]

    def around(self, i: int, radius_ms: int) -> tuple[list[dict], list[dict]]:
        """Items within `radius_ms` of the gap before item `i`: those ahead of it, and those from it on."""
        lo_ms = self.items[i - 1]['end_ms'] - radius_ms
        first = bisect.bisect_left(self._latest_end, lo_ms, 0, i)
        last = bisect.bisect_right(self._starts, self.items[i]['start_ms'] + radius_ms, i)
        return [x for x in self.items[first:i] if x['end_ms'] >= lo_ms], self.items[i:last]


def _date_str(ms: int, tz_offset_min: int) -> str:
    tz = dt.timezone(dt.timedelta(minutes=tz_offset_min))
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=tz).strftime('%Y-%m-%d')


def _fmt_hms(ms: int, tz_offset_min: int) -> str:
    tz = dt.timezone(dt.timedelta(minutes=tz_offset_min))
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=tz).strftime('%H:%M:%S')


def _parse_audio_events(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            if isinstance(v, list):
                return [str(x) for x in v if x]
        except ValueError:
            return [raw.strip()]
    return []


# ---------------------------------------------------------------------------
# Screen Span Helpers (supports ScreenSpanBundle dict & normalized spans)
# ---------------------------------------------------------------------------


def _is_meeting_window(app_name: str, window_title: str, domain: str | None, category: str | None) -> bool:
    app = (app_name or '').lower()
    title = window_title or ''
    dom = (domain or '').lower()
    if category == 'meeting_active':
        return not MAIN_CHAT_TITLE_RE.match(title.strip())
    if any(dom == d or dom.endswith('.' + d) for d in MEETING_DOMAINS):
        return True
    if app in MEETING_APPS:
        if MAIN_CHAT_TITLE_RE.match(title.strip()):
            return False
        if MEETING_SUBWINDOW_RE.search(title):
            return True
    return False


def _classify_media_span(
    app_name: str,
    window_title: str,
    domain: str | None,
    category: str | None,
) -> tuple[bool, str, str | None]:
    """Return (is_media, media_subtype, platform)."""
    app = (app_name or '').lower()
    title = window_title or ''
    dom = (domain or '').lower()

    if category == 'media_edu':
        return True, 'educational', dom or app or None
    if category == 'media_ent':
        if MEDIA_EDU_TITLE_RE.search(title):
            return True, 'educational', dom or app or None
        if MEDIA_EDITORIAL_TITLE_RE.search(title):
            return True, 'editorial', dom or app or None
        return True, 'entertainment', dom or app or None

    if any(dom == d or dom.endswith('.' + d) for d in MEDIA_EDU_DOMAINS):
        return True, 'educational', dom
    if any(dom == d or dom.endswith('.' + d) for d in MEDIA_ENT_DOMAINS):
        return True, 'entertainment', dom
    if any(dom == d or dom.endswith('.' + d) for d in MEDIA_NEUTRAL_DOMAINS):
        platform = 'bilibili' if 'bilibili' in dom else 'youtube'
        if MEDIA_EDU_TITLE_RE.search(title):
            return True, 'educational', platform
        if MEDIA_EDITORIAL_TITLE_RE.search(title):
            return True, 'editorial', platform
        if MEDIA_ENT_TITLE_RE.search(title):
            return True, 'entertainment', platform
        return True, 'unknown_media', platform
    if app in MEDIA_ENT_APPS:
        if MEDIA_EDU_TITLE_RE.search(title):
            return True, 'educational', app
        return True, 'entertainment', app
    return False, 'unknown_media', None


def _normalize_screen_spans(screen_spans: dict[str, Any] | list[dict[str, Any]] | None) -> dict[str, list[dict]]:
    if not screen_spans:
        return {'focused_spans': [], 'alive_special_spans': [], 'media_spans': []}
    if isinstance(screen_spans, list):
        focused = list(screen_spans)
        alive = [s for s in screen_spans if s.get('span_kind') == 'alive_special']
    else:
        focused = list(screen_spans.get('focused_spans') or [])
        alive = list(screen_spans.get('alive_special_spans') or [])

    meeting_spans: list[dict] = []
    media_spans: list[dict] = []
    seen_ids: set[str] = set()
    for src in alive + focused:
        s_ms = int(src.get('start_ms') or 0)
        e_ms = max(s_ms, int(src.get('end_ms') or s_ms))
        app = str(src.get('app_name') or '')
        title = str(src.get('window_title') or '')
        dom = src.get('domain')
        cat = src.get('category') or ''
        sid = str(src.get('span_id') or f'{app}:{s_ms}:{e_ms}:{title}')
        if _is_meeting_window(app, title, dom, cat):
            key = f'mtg:{sid}'
            if key not in seen_ids:
                seen_ids.add(key)
                meeting_spans.append({
                    **src, 'start_ms': s_ms, 'end_ms': e_ms, 'category': 'meeting_active',
                })
        else:
            is_med, subtype, plat = _classify_media_span(app, title, dom, cat)
            if is_med:
                key = f'med:{sid}'
                if key not in seen_ids:
                    seen_ids.add(key)
                    media_spans.append({
                        **src,
                        'start_ms': s_ms,
                        'end_ms': e_ms,
                        'media_subtype': subtype,
                        'platform': src.get('platform') or plat,
                    })

    meeting_spans.sort(key=lambda x: (x['start_ms'], x['end_ms']))
    media_spans.sort(key=lambda x: (x['start_ms'], x['end_ms']))
    focused_norm = sorted(
        [
            {
                **s, 'start_ms': int(s.get('start_ms') or 0),
                'end_ms': max(int(s.get('start_ms') or 0), int(s.get('end_ms') or 0)),
            }
            for s in focused
        ],
        key=lambda x: (x['start_ms'], x['end_ms']),
    )
    return {
        'focused_spans': focused_norm,
        'alive_special_spans': meeting_spans,
        'media_spans': media_spans,
    }


def _meeting_spans_overlapping(scr: dict[str, list[dict]], a_ms: int, b_ms: int) -> list[dict]:
    lo, hi = min(a_ms, b_ms), max(a_ms, b_ms)
    return [
        s for s in scr['alive_special_spans']
        if s['end_ms'] >= lo and s['start_ms'] <= hi
    ]


def _meeting_key(span: dict) -> tuple[str, str]:
    app = str(span.get('app_name') or '').lower()
    title = str(span.get('window_title') or '').strip()
    return (app, title)


def has_same_alive_meeting(scr: dict[str, list[dict]], t_a: int, t_b: int) -> bool:
    """True when the same meeting window covers both t_a and t_b (or bridges [t_a, t_b])."""
    return any(s['start_ms'] <= t_a + 5_000 and s['end_ms'] >= t_b - 5_000 for s in scr['alive_special_spans'])


def _meeting_transition_between(scr: dict[str, list[dict]], t_a: int, t_b: int) -> str | None:
    """Detect deterministic back-to-back meeting window lifecycle transition between t_a and t_b."""
    if t_b < t_a:
        return None
    before = [s for s in scr['alive_special_spans'] if s['start_ms'] <= t_a <= s['end_ms'] + 15_000]
    after = [s for s in scr['alive_special_spans'] if s['start_ms'] - 15_000 <= t_b <= s['end_ms']]
    if not before or not after:
        return None
    b_keys = {_meeting_key(s) for s in before}
    a_keys = {_meeting_key(s) for s in after}
    if b_keys.isdisjoint(a_keys):
        # Verify old window actually ended before or during the gap and new one started
        max_b_end = max(s['end_ms'] for s in before)
        min_a_start = min(s['start_ms'] for s in after)
        if min_a_start >= t_a - 15_000 and max_b_end <= t_b + 15_000:
            return 'back_to_back_window_title_change'
    return None


def meeting_or_media_window_ended_or_started(
    scr: dict[str, list[dict]],
    t_a: int,
    t_b: int,
    min_sys_quiet_ms: int = 60_000,
) -> bool:
    """True when an alive meeting or media window started or closed near [t_a, t_b]."""
    gap = max(0, t_b - t_a)
    for s in scr['alive_special_spans'] + scr['media_spans']:
        # Window closed near t_a and quiet >= min_sys_quiet_ms
        if (
            t_a - 15_000 <= s['end_ms'] <= t_b
            and gap >= min_sys_quiet_ms
            and not has_same_alive_meeting(scr, t_a, t_b)
        ):
            return True
        # New window started near t_b
        if t_a <= s['start_ms'] <= t_b + 15_000 and s['start_ms'] > t_a:
            return True
    return False


# ---------------------------------------------------------------------------
# Stage 0: Preprocessing, Cross-Device Dedup, Echo Guard, Speaker Interp
# ---------------------------------------------------------------------------


_AUTO_NAME_SOURCES = frozenset({'', 'diarization_label', 'unregistered'})


def _is_user_named(entry: dict[str, Any] | None) -> bool:
    if not entry:
        return False
    if entry.get('is_self'):
        return True
    if not str(entry.get('display_name') or '').strip():
        return False
    return str(entry.get('name_source') or '') not in _AUTO_NAME_SOURCES or entry.get('name_source') is None


def _normalize_speaker_ref(utt: dict, speaker_reg: dict[str, Any] | None) -> tuple[str, str, float, bool]:
    """Return (orig_speaker_ref, display_name, confidence, provisional)."""
    reg = speaker_reg or {}
    aliases: dict[str, str] = {}
    for k, v in (reg.get('aliases') or {}).items():
        aliases[str(k)] = str(v)
    directory: dict[str, dict[str, Any]] = reg.get('directory') or {}

    raw_id = utt.get('raw_speaker_id')
    existing_ref = utt.get('speaker_ref')
    conf = utt.get('speaker_confidence')
    prov = bool(utt.get('speaker_provisional', False))

    candidates: list[str] = []
    resolved: str | None = None
    if existing_ref and existing_ref != 'spk:unknown':
        # A CAM++/cluster-assigned ref is the identity: follow ITS alias chain only (`wincl:<n>` -> person,
        # up to 4 hops like the voiceprint gallery) and never let a screen-source raw-id alias override it.
        cur = str(existing_ref)
        seen = {cur}
        for _ in range(4):
            nxt = aliases.get(cur) or (aliases.get(cur[4:]) if cur.startswith('spk:') else None)
            if not nxt or nxt in seen:
                break
            cur = nxt
            seen.add(cur)
        resolved = cur if cur != str(existing_ref) else None
    elif raw_id is not None and str(raw_id) != '':
        rs = str(raw_id)
        candidates.append(rs)
        if rs.startswith('sp:'):
            candidates.append('win:' + rs[3:])
            candidates.append('spk:win:' + rs[3:])
        elif rs.isdigit():
            candidates.append('win:' + rs)
            candidates.append('sp:' + rs)

    for c in candidates:
        if c in aliases:
            resolved = aliases[c]
            seen_r = {c, resolved}
            for _ in range(3):
                nxt = aliases.get(resolved) or (aliases.get(resolved[4:]) if resolved.startswith('spk:') else None)
                if not nxt or nxt in seen_r:
                    break
                resolved = nxt
                seen_r.add(nxt)
            break

    if resolved is None:
        if existing_ref and existing_ref != 'spk:unknown':
            resolved = str(existing_ref)
        elif raw_id is not None and str(raw_id) != '':
            rs = str(raw_id)
            if rs.startswith('spk:'):
                resolved = rs
            elif rs.startswith('sp:'):
                resolved = 'spk:win:' + rs[3:]
            else:
                resolved = f'spk:win:{rs}'
        else:
            resolved = 'spk:unknown'

    if resolved == 'spk:unknown':
        return 'spk:unknown', '说话人待定', 0.0, False

    d_entry = directory.get(resolved) or {}
    disp = str(d_entry.get('display_name') or utt.get('speaker_name') or '')
    if not disp:
        if resolved == 'spk:self':
            disp = '我'
        elif resolved.startswith('spk:win:'):
            disp = f"说话人 {resolved.split(':')[-1]}"
        else:
            disp = resolved
    eff_conf = float(conf) if conf is not None else float(d_entry.get('confidence') or 0.80)
    return resolved, disp, eff_conf, prov


def _device_rank(device_id: str, utts: list[dict]) -> tuple[int, int]:
    channels = {u['channel'] for u in utts}
    has_dual = 'mic' in channels and 'sys' in channels
    dev_low = device_id.lower()
    if 'win' in dev_low:
        base = _DEVICE_PRIORITY['win_dual' if has_dual else 'win_single']
    elif 'laptop' in dev_low or 'mac' in dev_low or 'linux' in dev_low:
        base = _DEVICE_PRIORITY['laptop_dual' if has_dual else 'win_single']
    elif 'recorder' in dev_low:
        base = _DEVICE_PRIORITY['recorder']
    else:
        base = _DEVICE_PRIORITY['mobile_single']
    return (base, len(utts))


def _dedup_cross_device_tracks(
    utts: list[dict],
    media_overlaps: list[dict[str, Any]] | None = None,
) -> tuple[list[dict], dict[tuple[str, str], dict]]:
    """Detect overlapping multi-device recordings via verified audio overlaps & sliding text-bigram xcorr.

    Returns (updated_utts, overlap_pairs_meta) where secondary device utterances get
    `track_role = 'secondary'` and `merged_with_device = primary_device`.
    """
    by_dev: dict[str, list[dict]] = {}
    for u in utts:
        by_dev.setdefault(u['device_id'], []).append(u)
    if len(by_dev) <= 1:
        return utts, {}

    dev_names = sorted(by_dev.keys(), key=lambda d: _device_rank(d, by_dev[d]), reverse=True)
    overlap_meta: dict[tuple[str, str], dict] = {}
    secondary_ids: dict[str, tuple[str, int]] = {}

    # 1. Audio-verified overlaps from ingest media_overlaps (e.g. xcorr:win_mic)
    for ov in media_overlaps or []:
        dev_b = str(ov.get('device_id') or '').strip()
        raw_other = str(ov.get('other_device_id') or ov.get('other_source') or '').strip()
        if raw_other in by_dev:
            dev_a = raw_other
        elif 'win' in raw_other.lower() and 'win' in by_dev:
            dev_a = 'win'
        else:
            dev_a = raw_other.split(':')[0] if raw_other else ''
        if not dev_a or not dev_b or dev_a == dev_b or dev_a not in by_dev or dev_b not in by_dev:
            continue
        ov_s = int(ov.get('overlap_start_ms') or 0)
        ov_e = int(ov.get('overlap_end_ms') or 0)
        if ov_e <= ov_s:
            continue
        ua_win = [u for u in by_dev[dev_a] if u['end_ms'] >= ov_s - 15_000 and u['start_ms'] <= ov_e + 15_000]
        ub_win = [u for u in by_dev[dev_b] if u['end_ms'] >= ov_s - 15_000 and u['start_ms'] <= ov_e + 15_000]
        if not ua_win or not ub_win:
            continue
        if _device_rank(dev_a, by_dev[dev_a]) >= _device_rank(dev_b, by_dev[dev_b]):
            dev_prim, prim_win, dev_sec, sec_win = dev_a, ua_win, dev_b, ub_win
        else:
            dev_prim, prim_win, dev_sec, sec_win = dev_b, ub_win, dev_a, ua_win
        marked = 0
        for su in sec_win:
            # Mark as secondary only where primary actually captured nearby speech, preserving non-overlapping tails
            if any(
                abs(pu['start_ms'] - su['start_ms']) <= 45_000
                or (pu['start_ms'] <= su['end_ms'] + 15_000 and pu['end_ms'] >= su['start_ms'] - 15_000)
                for pu in prim_win
            ):
                secondary_ids[su['utterance_id']] = (dev_prim, 0)
                marked += 1
        if marked > 0:
            overlap_meta[(dev_prim, dev_sec)] = {
                'primary': dev_prim,
                'secondary': dev_sec,
                'clock_offset_ms': 0,
                'score': round(float(ov.get('score') or 1.0), 3),
                'matched': marked,
                'source': 'media_overlaps',
            }

    # 2. Fallback sliding text-bigram xcorr for pairs/segments not covered by media_overlaps
    for idx_a, dev_a in enumerate(dev_names):
        ua = [
            u for u in by_dev[dev_a]
            if u['utterance_id'] not in secondary_ids and _effective_char_count(u['text_clean']) >= 2
        ]
        if not ua:
            continue
        a_min, a_max = min(u['start_ms'] for u in ua), max(u['end_ms'] for u in ua)
        for dev_b in dev_names[idx_a + 1 :]:
            ub = [
                u for u in by_dev[dev_b]
                if u['utterance_id'] not in secondary_ids and _effective_char_count(u['text_clean']) >= 2
            ]
            if not ub:
                continue
            b_min, b_max = min(u['start_ms'] for u in ub), max(u['end_ms'] for u in ub)
            if b_max < a_min - 60_000 or b_min > a_max + 60_000:
                continue
            # Restrict to overlapping time slice +-60s
            ua_win = [u for u in ua if b_min - 60_000 <= u['end_ms'] and u['start_ms'] <= b_max + 60_000]
            ub_win = [u for u in ub if a_min - 60_000 <= u['end_ms'] and u['start_ms'] <= a_max + 60_000]
            if not ua_win or not ub_win:
                continue

            # Compare each pair of lines once; the clock shifts below then only look at start times
            a_starts = [u['start_ms'] for u in ua_win]
            a_grams = [_bigrams(_strip_text(u['text_clean'])) for u in ua_win]
            similar: list[list[tuple[int, float]]] = []  # per B line: (A start - B start, similarity)
            for b_u in ub_win:
                b_t, b_grams = b_u['start_ms'], _bigrams(_strip_text(b_u['text_clean']))
                near = range(bisect.bisect_left(a_starts, b_t - 35_000), bisect.bisect_right(a_starts, b_t + 35_000))
                pairs = [(a_starts[k] - b_t, _jaccard(a_grams[k], b_grams)) for k in near]
                similar.append([p for p in pairs if p[1] >= 0.45])

            best_score = 0.0
            best_matches = 0
            best_shift_ms = 0
            for shift_s in range(-30, 31):
                shift_ms = shift_s * 1000
                matched = 0
                sim_sum = 0.0
                for pairs in similar:
                    best_sim = max((sim for lag, sim in pairs if abs(lag - shift_ms) <= 5_000), default=0.0)
                    if best_sim:
                        matched += 1
                        sim_sum += best_sim
                denom = max(1, min(len(ua_win), len(ub_win)))
                ratio = sim_sum / denom
                if ratio > best_score or (ratio == best_score and matched > best_matches):
                    best_score = ratio
                    best_matches = matched
                    best_shift_ms = shift_ms

            min_needed = 4 if min(len(ua_win), len(ub_win)) >= 4 else 2
            is_text_match = (
                (best_score >= 0.65 and best_matches >= min_needed)
                or (best_matches >= 6 and best_score >= 0.38)
            )
            if is_text_match:
                overlap_meta.setdefault((dev_a, dev_b), {
                    'primary': dev_a,
                    'secondary': dev_b,
                    'clock_offset_ms': best_shift_ms,
                    'score': round(best_score, 3),
                    'matched': best_matches,
                    'source': 'text_xcorr',
                })
                for b_u in ub_win:
                    b_t = b_u['start_ms'] + best_shift_ms
                    k = bisect.bisect_left(a_starts, b_t - 45_000)
                    if k < len(a_starts) and a_starts[k] <= b_t + 45_000:
                        secondary_ids[b_u['utterance_id']] = (dev_a, best_shift_ms)

    if secondary_ids:
        for u in utts:
            if u['utterance_id'] in secondary_ids:
                prim_dev, shift_ms = secondary_ids[u['utterance_id']]
                u['track_role'] = 'secondary'
                u['merged_with_device'] = prim_dev
                u['calibrated_shift_ms'] = shift_ms
    return utts, overlap_meta


def _apply_echo_guard(utts: list[dict], cfg: L1Config) -> None:
    """Mark probable speaker-leak echoes in mic against nearby sys utterances."""
    sys_utts = [u for u in utts if u['channel'] == 'sys' and u.get('track_role') != 'secondary']
    if not sys_utts:
        return
    sys_index = TimeIndex(sys_utts)
    for u in utts:
        if u['channel'] != 'mic' or u.get('track_role') == 'secondary':
            continue
        mic_s = _strip_text(u['text_clean'])
        if not mic_s:
            continue
        for su in sys_index.overlapping(u['start_ms'] - cfg.echo_window_ms, u['end_ms'] + cfg.echo_window_ms):
            sys_s = _strip_text(su['text_clean'])
            if not sys_s:
                continue
            if bigram_jaccard(mic_s, sys_s) >= cfg.echo_jaccard_min:
                u['probable_echo'] = True
                u['track_role'] = 'probable_echo'
                break
            if len(mic_s) <= 6 and mic_s in sys_s:
                u['probable_echo'] = True
                u['track_role'] = 'probable_echo'
                break


def _is_weak(u: dict) -> bool:
    return bool(u.get('weak_speaker', u['orig_speaker_ref'] == 'spk:unknown'))


def _apply_speaker_interpolation(effective: list[dict], cfg: L1Config) -> None:
    """Local continuity interpolation on non-echo effective utterances.

    Fills a run of up to `cfg.spk_interp_max_run` consecutive short weak-speaker utterances
    (`spk:unknown` or an unnamed screen-source `spk:win:<n>` bucket) that sit between two utterances of
    the SAME strong speaker on the same channel, with every gap within
    `spk_interp_max_gap_ms`, and never across a question -> short-ack turn change.
    """
    n = len(effective)
    i = 1
    while i < n - 1:
        if not _is_weak(effective[i]):
            i += 1
            continue
        j = i
        while j < n and _is_weak(effective[j]):
            j += 1
        run = effective[i:j]
        prev_u = effective[i - 1]
        next_u = effective[j] if j < n else None
        i = j
        if next_u is None or len(run) > cfg.spk_interp_max_run:
            continue
        spk = prev_u['orig_speaker_ref']
        if _is_weak(prev_u) or spk != next_u['orig_speaker_ref']:
            continue
        if prev_u.get('speaker_provisional') or next_u.get('speaker_provisional'):
            continue  # a 1-2s low-confidence match must not anchor a run
        chain = [prev_u, *run, next_u]
        if any(u['channel'] != prev_u['channel'] or u['device_id'] != prev_u['device_id'] for u in chain):
            continue
        if next_u['start_ms'] - prev_u['end_ms'] > cfg.spk_interp_max_span_ms:
            continue
        if any(b['start_ms'] - a['end_ms'] < -500 for a, b in itertools.pairwise(chain)):
            continue  # overlapping speech is cross-talk, not one speaker
        if any(max(0, u['end_ms'] - u['start_ms']) > cfg.spk_interp_max_dur_ms for u in run):
            continue
        if any(b['start_ms'] - a['end_ms'] > cfg.spk_interp_max_gap_ms for a, b in itertools.pairwise(chain)):
            continue
        # Do NOT interpolate across a Q&A turn conflict
        if any(
            _QUESTION_END_RE.search(a['text_clean'].strip()) and _SHORT_ACK_RE.match(b['text_clean'].strip())
            for a, b in itertools.pairwise(chain)
        ):
            continue
        for u in run:
            u['effective_speaker_ref'] = spk
            u['speaker_name'] = prev_u['speaker_name']
            u['speaker_interpolated'] = True


def audio_chunk_id(raw: dict[str, Any]) -> Any:
    """Screen-source audio chunk id of an L0 row (from `audio_ref_json`) or of an already-normalized utterance."""
    if raw.get('audio_chunk_id') is not None:
        return raw['audio_chunk_id']
    ref = raw.get('audio_ref_json')
    if not ref:
        return None
    try:
        return (json.loads(ref) or {}).get('chunk_id')
    except (ValueError, AttributeError):
        return None


def is_hard_cut_pair(a: dict[str, Any], b: dict[str, Any], max_gap_ms: int = 100) -> bool:
    """True when `b` continues the sentence ASR cut off at the end of `a`.

    The desktop recorder splits one audio chunk into lines and appends a full stop to each, even inside a sentence.
    A cut is a hard cut when both lines are adjacent in the same chunk (same device and channel, gap within
    `max_gap_ms`) and `a` ends on a word that cannot end a clause ("我考核的维度依然是。").
    """
    if a.get('device_id') != b.get('device_id') or a.get('channel') != b.get('channel'):
        return False
    ca, cb = audio_chunk_id(a), audio_chunk_id(b)
    if ca is not None and cb is not None and ca != cb:
        return False
    if abs(int(b['start_ms']) - int(a['end_ms'])) > max_gap_ms:
        return False
    a_txt = str(a.get('text_clean') or '').strip()
    if _effective_char_count(a_txt) < 4 or _SHORT_ACK_RE.match(a_txt) or not str(b.get('text_clean') or '').strip():
        return False
    return _DANGLING_TAIL_RE.search(a_txt) is not None


def _apply_hardcut_continuation(effective: list[dict], cfg: L1Config) -> None:
    """Carry the speaker over a hard cut: the cut-off half sentence belongs to whoever started it.

    Only a weak label (`spk:unknown`, an unnamed screen-source bucket or anonymous cluster) is overwritten, and only
    from a strong, non-provisional speaker; the L0 row keeps its own label.
    """
    for a, b in zip(effective, effective[1:], strict=False):
        if not is_hard_cut_pair(a, b, cfg.hardcut_max_gap_ms):
            continue
        b['hardcut_continuation'] = True
        if _is_weak(b) and not _is_weak(a) and not a.get('speaker_provisional'):
            b['effective_speaker_ref'] = a['effective_speaker_ref']
            b['speaker_name'] = a['speaker_name']
            b['speaker_interpolated'] = True


def _tag_slice_coverage(utts: list[dict]) -> dict[str, Any]:
    """Compute SenseVoice 28s tag-span coverage ratios without letting 1 noisy slice taint a whole scene."""
    if not utts:
        return {'total_slices': 0, 'media_event_ratio': 0.0, 'non_speech_ratio': 0.0}
    slices: dict[tuple[int, int], set[str]] = {}
    for u in utts:
        tw_s = u.get('tag_window_start_ms')
        tw_e = u.get('tag_window_end_ms')
        if tw_s is not None and tw_e is not None:
            key = (int(tw_s), int(tw_e))
        else:
            # Bucket into 28s windows as fallback
            b = (int(u['start_ms']) // 28_000) * 28_000
            key = (b, b + 28_000)
        evs = slices.setdefault(key, set())
        for ev in u.get('audio_events') or []:
            evs.add(ev)
    total = len(slices)
    if total == 0:
        return {'total_slices': 0, 'media_event_ratio': 0.0, 'non_speech_ratio': 0.0}
    media_cnt = sum(1 for evs in slices.values() if evs & _MEDIA_EVENTS)
    non_speech_cnt = sum(
        1 for evs in slices.values()
        if evs and evs.issubset(_NON_SPEECH_EVENTS)
    )
    return {
        'total_slices': total,
        'media_event_ratio': media_cnt / total,
        'non_speech_ratio': non_speech_cnt / total,
    }


def _prepare_utterances(
    utterances: list[dict[str, Any]],
    speaker_reg: dict[str, Any] | None,
    cfg: L1Config,
    media_overlaps: list[dict[str, Any]] | None = None,
) -> tuple[list[dict], dict[tuple[str, str], dict]]:
    channel_order = {'mic': 0, 'sys': 1, 'mixed': 2, 'imported': 3}
    spk_directory: dict[str, dict[str, Any]] = (speaker_reg or {}).get('directory') or {}
    normed: list[dict] = []
    for raw in utterances:
        s_ms = int(raw['start_ms'])
        e_ms = max(s_ms, int(raw.get('end_ms') if raw.get('end_ms') is not None else s_ms))
        ch = str(raw.get('channel') or 'mic')
        text_raw = str(raw.get('text_raw') or raw.get('text_clean') or '')
        text_clean = str(raw.get('text_clean') or text_raw).strip()
        orig_ref, spk_name, spk_conf, spk_prov = _normalize_speaker_ref(raw, speaker_reg)
        # Unnamed screen-source ids (`spk:win:<n>`) still separate turns for segmentation, but they are
        # mixed-voice buckets, so interpolation may overwrite them like `spk:unknown`.
        weak_spk = orig_ref == 'spk:unknown' or (
            orig_ref.startswith('spk:win:') and not _is_user_named(spk_directory.get(orig_ref))
        )
        # An anonymous ReEng WIN cluster (`spk:wincl:<n>`, not named / not aliased) is an identity hint for
        # claims, not segmentation evidence: segment + classify with the label the utterance would carry
        # WITHOUT the cluster (its screen-source bucket / unknown), i.e. exactly as before clustering, and
        # restore the cluster label on output.
        anon_ref = anon_name = None
        anon_conf, anon_prov = spk_conf, spk_prov
        if orig_ref.startswith('spk:wincl:') and not _is_user_named(spk_directory.get(orig_ref)):
            anon_ref, anon_name = orig_ref, spk_name
            # No registry at all: a screen-source bucket's alias or name must never turn this utterance into a
            # known person. The bucket ref still feeds segmentation; it can never anchor interpolation.
            pre = {**raw, 'speaker_ref': None, 'speaker_confidence': None, 'speaker_provisional': False}
            orig_ref, spk_name, spk_conf, spk_prov = _normalize_speaker_ref(pre, None)
            weak_spk = True
        normed.append({
            'utterance_id': str(raw['utterance_id']),
            'source_adapter': str(raw.get('source_adapter') or 'unknown'),
            'device_id': str(raw.get('device_id') or 'win'),
            'channel': ch,
            'start_ms': s_ms,
            'end_ms': e_ms,
            'ts_precision': str(raw.get('ts_precision') or 'exact'),
            'text_raw': text_raw,
            'text_clean': text_clean,
            'raw_speaker_id': raw.get('raw_speaker_id'),
            'orig_speaker_ref': orig_ref,
            'effective_speaker_ref': orig_ref,
            'speaker_name': spk_name,
            'speaker_confidence': spk_conf,
            'speaker_provisional': spk_prov,
            'speaker_interpolated': False,
            'weak_speaker': weak_spk,
            'anon_ref': anon_ref,
            'anon_name': anon_name,
            'anon_conf': anon_conf,
            'anon_prov': anon_prov,
            'lang': raw.get('lang'),
            'emotion': raw.get('emotion'),
            'audio_events': _parse_audio_events(raw.get('audio_events') or raw.get('audio_events_json')),
            'tag_window_start_ms': raw.get('tag_window_start_ms'),
            'tag_window_end_ms': raw.get('tag_window_end_ms'),
            'audio_available': bool(raw.get('audio_available', 1)),
            'audio_ref': raw.get('audio_ref'),
            'audio_chunk_id': audio_chunk_id(raw),
            'tx_state': str(raw.get('tx_state') or ('notext' if not text_clean else 'complete')),
            'probable_echo': False,
            'track_role': 'primary',
        })

    normed.sort(key=lambda u: (u['start_ms'], channel_order.get(u['channel'], 9), u['utterance_id']))
    normed, overlap_meta = _dedup_cross_device_tracks(normed, media_overlaps=media_overlaps)
    _apply_echo_guard(normed, cfg)
    effective = [u for u in normed if not u['probable_echo'] and u['track_role'] != 'secondary']
    _apply_speaker_interpolation(effective, cfg)
    _apply_hardcut_continuation(effective, cfg)
    return normed, overlap_meta


# ---------------------------------------------------------------------------
# Stage 1A: Overrides, Hard Boundaries, 6-Signal Soft Scoring, Rule Classifier
# ---------------------------------------------------------------------------


def _active_overrides(user_overrides: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not user_overrides:
        return []
    ordered = sorted(user_overrides, key=lambda x: (int(x.get('created_at_ms') or 0), str(x.get('override_id') or '')))
    reverted: set[str] = set()
    for ov in ordered:
        if ov.get('reverted_by'):
            reverted.add(str(ov.get('override_id')))
        if ov.get('op_type') == 'revert_override':
            payload = (
                ov.get('payload') if isinstance(ov.get('payload'), dict) else json.loads(ov.get('payload_json') or '{}')
            )
            tgt = payload.get('revert_override_id')
            if tgt:
                reverted.add(str(tgt))
            reverted.add(str(ov.get('override_id')))
    out = []
    for ov in ordered:
        oid = str(ov.get('override_id') or '')
        if oid in reverted:
            continue
        payload = (
            ov.get('payload') if isinstance(ov.get('payload'), dict) else json.loads(ov.get('payload_json') or '{}')
        )
        out.append({**ov, 'payload': payload})
    return out


def _resolve_split_merge_anchors(
    effective: list[dict],
    overrides: list[dict[str, Any]],
    prev_scenes: list[dict[str, Any]] | None,
) -> tuple[set[str], list[tuple[int, int]], set[str]]:
    """Return (split_before_utt_ids, merge_protected_ranges, applied_override_ids)."""
    split_uids: set[str] = set()
    merge_ranges: list[tuple[int, int]] = []
    applied_ids: set[str] = set()
    prev_by_id = {str(s['scene_id']): s for s in (prev_scenes or []) if s.get('scene_id')}
    utt_by_id = {u['utterance_id']: u for u in effective}

    for ov in overrides:
        op = ov.get('op_type')
        p = ov['payload']
        oid = str(ov.get('override_id') or '')
        if op == 'split_scene':
            uid = p.get('split_before_utterance_id')
            if uid and uid in utt_by_id:
                split_uids.add(uid)
                applied_ids.add(oid)
            elif p.get('fallback_start_ms') is not None and effective:
                target = int(p['fallback_start_ms'])
                best = min(effective, key=lambda u: abs(u['start_ms'] - target))
                if abs(best['start_ms'] - target) <= 3_000:
                    split_uids.add(best['utterance_id'])
                    applied_ids.add(oid)
        elif op == 'merge_scenes':
            sids = [str(x) for x in (p.get('scene_ids') or [])]
            bounds = []
            for sid in sids:
                sc = prev_by_id.get(sid)
                if sc:
                    bounds.append((int(sc['start_ms']), int(sc['end_ms'])))
            if p.get('start_ms') is not None and p.get('end_ms') is not None:
                bounds.append((int(p['start_ms']), int(p['end_ms'])))
            if bounds:
                merge_ranges.append((min(b[0] for b in bounds), max(b[1] for b in bounds)))
                applied_ids.add(oid)
    return split_uids, merge_ranges, applied_ids


def _in_merge_protection(t_a: int, t_b: int, merge_ranges: list[tuple[int, int]]) -> bool:
    return any(ra <= t_a and t_b <= rb for ra, rb in merge_ranges)


def _window_mode(chunk: list[dict]) -> str:
    mic = any(u['channel'] == 'mic' and _strip_text(u['text_clean']) for u in chunk)
    sys = any(u['channel'] == 'sys' and _strip_text(u['text_clean']) for u in chunk)
    if mic and sys:
        return 'two_way'
    if sys:
        return 'sys_only'
    return 'mic_only' if mic else 'empty'


def _stable_mode_transition(left: list[dict], right: list[dict], min_stable_ms: int) -> bool:
    left_span = max(u['end_ms'] for u in left) - min(u['start_ms'] for u in left)
    right_span = max(u['end_ms'] for u in right) - min(u['start_ms'] for u in right)
    if left_span < min_stable_ms * 0.5 or right_span < min_stable_ms * 0.5:
        return False
    m_l, m_r = _window_mode(left), _window_mode(right)
    return m_l != m_r and 'empty' not in (m_l, m_r)


def _speaker_window_jaccard(left: list[dict], right: list[dict]) -> tuple[float, float, float]:
    """(share of lines with a known speaker, their mean confidence, overlap of the other speakers)."""
    both = left + right
    # Use ORIGINAL speaker labels for known_ratio so interpolation never inflates confidence
    known_orig = [u for u in both if u['orig_speaker_ref'] != 'spk:unknown']
    known_ratio = len(known_orig) / len(both)
    avg_conf = (sum(u['speaker_confidence'] for u in known_orig) / len(known_orig)) if known_orig else 0.0

    def _spk_set(items: list[dict]) -> set[str]:
        return {u['effective_speaker_ref'] for u in items} - {'spk:unknown', 'spk:self'}

    sl, sr = _spk_set(left), _spk_set(right)
    return known_ratio, avg_conf, _jaccard(sl, sr) if sl and sr else 1.0


def _has_closing_then_opening_ritual(left: list[dict], right: list[dict]) -> bool:
    return (
        any(_CLOSING_RITUAL_RE.search(u['text_clean']) for u in left)
        and any(_OPENING_RITUAL_RE.search(u['text_clean']) for u in right)
    )


def _is_media_with_commentary_context(E: list[dict], i: int, scr: dict[str, list[dict]]) -> bool:
    t_a, t_b = E[i - 1]['end_ms'], E[i]['start_ms']
    if any(s['start_ms'] <= t_b and s['end_ms'] >= t_a for s in scr['media_spans']):
        return True
    left_sys = any(u['channel'] == 'sys' for u in E[max(0, i - 3) : i])
    right_sys = any(u['channel'] == 'sys' for u in E[i : min(len(E), i + 3)])
    return left_sys and right_sys and E[i]['channel'] == 'mic'


def _stable_lang_or_bgm_transition(left: list[dict], right: list[dict]) -> bool:
    langs_l = {u['lang'] for u in left if u.get('lang')}
    langs_r = {u['lang'] for u in right if u.get('lang')}
    if len(langs_l) == 1 and len(langs_r) == 1 and langs_l != langs_r:
        return True
    bgm_l = _tag_slice_coverage(left)['media_event_ratio'] >= 0.6
    bgm_r = _tag_slice_coverage(right)['media_event_ratio'] >= 0.6
    return bgm_l != bgm_r


def score_soft_boundary(
    timeline: TimeIndex,
    i: int,
    scr: dict[str, list[dict]],
    cfg: L1Config,
) -> tuple[float, list[str]]:
    """Compute candidate soft-boundary score S in [0, 1] between utterances i-1 and i."""
    E = timeline.items
    left, right = timeline.around(i, 60_000)
    gap_ms = max(0, E[i]['start_ms'] - E[i - 1]['end_ms'])
    alive_mtg = has_same_alive_meeting(scr, E[i - 1]['end_ms'], E[i]['start_ms'])
    score = 0.0
    reasons: list[str] = []

    if gap_ms >= cfg.soft_gap_scan_min_ms:
        g_w = 0.45 if gap_ms >= 210_000 else (0.30 if gap_ms >= 120_000 else (0.15 if gap_ms >= 60_000 else 0.0))
        if g_w > 0:
            score += g_w * (0.6 if alive_mtg else 1.0)
            reasons.append(f'gap:{gap_ms}ms')

    if _stable_mode_transition(left, right, min_stable_ms=60_000):
        score += 0.35
        reasons.append('mode_transition')

    if meeting_or_media_window_ended_or_started(scr, E[i - 1]['end_ms'], E[i]['start_ms'], min_sys_quiet_ms=60_000):
        score += 0.40
        reasons.append('window_lifecycle')

    known_ratio, avg_conf, jaccard = _speaker_window_jaccard(*timeline.around(i, 120_000))
    if known_ratio > cfg.spk_known_ratio_zero and avg_conf >= 0.60 and jaccard < 0.25:
        scale = min(
            1.0, (known_ratio - cfg.spk_known_ratio_zero) / (cfg.spk_known_ratio_full - cfg.spk_known_ratio_zero)
        )
        score += 0.30 * scale
        reasons.append(f'speaker_shift:j={jaccard:.2f},r={known_ratio:.2f}')

    if gap_ms <= 60_000 and _has_closing_then_opening_ritual(*timeline.around(i, 30_000)):
        score += 0.40
        reasons.append('ritual_boundary')

    if not _is_media_with_commentary_context(E, i, scr) and _stable_lang_or_bgm_transition(left, right):
        score += 0.20
        reasons.append('acoustic_or_lang_shift')

    return min(1.0, score), reasons


def _sustained_two_way_run(E: list[dict], start_idx: int, cfg: L1Config) -> int | None:
    """If a sustained bidirectional call (>= call_preempt_min_ms) starts at start_idx, return end_idx (inclusive)."""
    if start_idx >= len(E) or E[start_idx]['channel'] != 'mic':
        return None
    channels_seen: set[str] = {E[start_idx]['channel']}
    turns = 0
    last_ch = E[start_idx]['channel']
    t0 = E[start_idx]['start_ms']
    end_idx = None
    for j in range(start_idx + 1, len(E)):
        gap = E[j]['start_ms'] - E[j - 1]['end_ms']
        if gap >= 60_000:
            break
        ch = E[j]['channel']
        # Consecutive sys utterances with >=12s gap or no upcoming mic turn signal media resumption
        if ch == 'sys' and last_ch == 'sys':
            has_near_mic = any(
                E[k]['channel'] == 'mic' and E[k]['start_ms'] - E[j]['end_ms'] < 15_000
                for k in range(j + 1, min(len(E), j + 3))
            )
            if not has_near_mic:
                break
        channels_seen.add(ch)
        if ch != last_ch:
            turns += 1
            last_ch = ch
        if turns >= 2 and channels_seen >= {'mic', 'sys'} and E[j]['end_ms'] - t0 >= cfg.call_preempt_min_ms:
            end_idx = j
    return end_idx


def _compute_hard_splits(
    E: list[dict],
    scr: dict[str, list[dict]],
    split_uids: set[str],
    merge_ranges: list[tuple[int, int]],
    overlap_meta: dict[tuple[str, str], dict],
    cfg: L1Config,
) -> dict[int, str]:
    """Return mapping split_index -> hard split reason (splitting between E[i-1] and E[i])."""
    splits: dict[int, str] = {}
    merged_dev_pairs = set(overlap_meta.keys()) | {(b, a) for (a, b) in overlap_meta}

    # Pre-scan call preemption spans over unidirectional sys/media
    preempt_bounds: dict[int, str] = {}
    i = 1
    while i < len(E):
        prev_sys_only = all(u['channel'] == 'sys' for u in E[max(0, i - 3) : i])
        has_media_ctx = any(s['start_ms'] <= E[i - 1]['end_ms'] <= s['end_ms'] for s in scr['media_spans'])
        mtg_before = bool(_meeting_spans_overlapping(scr, E[i - 1]['start_ms'], E[i - 1]['end_ms']))
        if (prev_sys_only or has_media_ctx) and not mtg_before:
            mtg_at_i = bool(_meeting_spans_overlapping(scr, E[i]['start_ms'], E[i]['end_ms']))
            call_end = _sustained_two_way_run(E, i, cfg)
            protected = _in_merge_protection(E[i - 1]['end_ms'], E[i]['start_ms'], merge_ranges)
            if (call_end is not None or mtg_at_i) and not protected:
                preempt_bounds[i] = 'call_preempt_media'
                if call_end is not None and call_end + 1 < len(E):
                    tail_sys = all(u['channel'] == 'sys' for u in E[call_end + 1 : call_end + 4])
                    t_a, t_b = E[call_end]['end_ms'], E[call_end + 1]['start_ms']
                    if tail_sys and not _in_merge_protection(t_a, t_b, merge_ranges):
                        preempt_bounds[call_end + 1] = 'media_resume_after_call'
                i = (call_end + 1) if call_end is not None else i + 1
                continue
        i += 1

    for i in range(1, len(E)):
        prev_u, curr_u = E[i - 1], E[i]
        if curr_u['utterance_id'] in split_uids:
            splits[i] = 'user_manual_split'
            continue
        if _in_merge_protection(prev_u['end_ms'], curr_u['start_ms'], merge_ranges):
            continue
        if (
            prev_u['device_id'] != curr_u['device_id']
            and (prev_u['device_id'], curr_u['device_id']) not in merged_dev_pairs
        ):
            # Split on clean device handoff only; never shatter concurrently interleaving streams into confetti
            prev_dev, curr_dev = prev_u['device_id'], curr_u['device_id']
            prev_dev_continues = any(
                u['device_id'] == prev_dev and u['start_ms'] <= curr_u['end_ms'] + 180_000
                for u in E[i + 1 : min(len(E), i + 12)]
            )
            curr_dev_preceded = any(
                u['device_id'] == curr_dev and u['end_ms'] >= prev_u['start_ms'] - 180_000
                for u in E[max(0, i - 12) : max(0, i - 1)]
            )
            if not (prev_dev_continues or curr_dev_preceded):
                splits[i] = 'device_switch'
                continue
        tr = _meeting_transition_between(scr, prev_u['end_ms'], curr_u['start_ms'])
        if tr:
            splits[i] = tr
            continue
        if i in preempt_bounds:
            splits[i] = preempt_bounds[i]
            continue
        gap_ms = max(0, curr_u['start_ms'] - prev_u['end_ms'])
        thresh = (
            cfg.hard_gap_alive_mtg_ms
            if has_same_alive_meeting(scr, prev_u['end_ms'], curr_u['start_ms'])
            else cfg.hard_gap_default_ms
        )
        if gap_ms >= thresh:
            splits[i] = f'hard_gap:{gap_ms}ms'
    return splits


# ---------------------------------------------------------------------------
# Rule Classifier (7 scene_types + 4 media paths + commentary_spans)
# ---------------------------------------------------------------------------


def _turn_alternations(utts: list[dict], *, by_speaker: bool = False) -> int:
    if len(utts) < 2:
        return 0
    turns = 0
    prev_key = None
    for u in utts:
        if _effective_char_count(u['text_clean']) == 0:
            continue
        key = u['effective_speaker_ref'] if by_speaker else u['channel']
        if by_speaker and key == 'spk:unknown':
            continue
        if prev_key is not None and key != prev_key:
            turns += 1
        prev_key = key
    return turns


def _is_short_memo_rescue(utts: list[dict]) -> tuple[bool, str | None]:
    txt = ' '.join(u['text_clean'] for u in utts if u['text_clean'])
    if _MEMO_TRIGGER_RE.search(txt):
        return True, 'explicit_memo_trigger'
    if _DEBUG_MUTTER_RE.search(txt) and not _ACTION_VERB_RE.search(txt):
        return False, None
    cjk_len = _cjk_count(txt)
    en_words = len(re.findall(r'[A-Za-z]{2,}', txt))
    if (cjk_len >= 8 or en_words >= 6) and _ACTION_VERB_RE.search(txt) and _TIME_OR_OBJ_RE.search(txt):
        return True, 'action_verb_plus_object_and_time'
    return False, None


def _is_noise_mutter(utts: list[dict], slice_cov: dict[str, Any]) -> bool:
    txt = ' '.join(u['text_clean'] for u in utts if u['text_clean']).strip()
    if not txt:
        return True
    if slice_cov['non_speech_ratio'] >= 0.8 and _effective_char_count(txt) < 8:
        return True
    if _MEMO_TRIGGER_RE.search(txt):
        return False
    cjk_len = _cjk_count(txt)
    en_words = len(re.findall(r'[A-Za-z]{2,}', txt))
    if _DEBUG_MUTTER_RE.search(txt) and not (_ACTION_VERB_RE.search(txt) and _TIME_OR_OBJ_RE.search(txt)):
        return True
    return cjk_len < 5 and en_words < 3


def _detect_commentary_and_anchors(
    all_seg_utts: list[dict],
    ingest_path: str,
) -> tuple[bool, str, list[dict]]:
    """Steps B & C of media commentary pipeline (Echo Guard already ran in Stage 0)."""
    non_echo_mics = [
        u for u in all_seg_utts
        if u['channel'] == 'mic' and not u['probable_echo'] and u.get('track_role') != 'secondary'
    ]
    sys_media = [
        u for u in all_seg_utts
        if u['channel'] == 'sys' and u.get('track_role') != 'secondary' and _effective_char_count(u['text_clean']) > 0
    ]
    for u in all_seg_utts:
        if u.get('track_role') in ('secondary', 'probable_echo'):
            continue
        if u['channel'] == 'sys':
            u['track_role'] = 'media'

    if ingest_path in ('sys_only', 'sys_with_mic_echo'):
        valid_comm = [
            u for u in non_echo_mics
            if _effective_char_count(u['text_clean']) >= 4 and not _WEAK_BACKCHANNEL_RE.match(u['text_clean'].strip())
        ]
        sep_quality = 'high' if valid_comm else 'none'
    else:
        valid_comm = [
            u for u in non_echo_mics
            if (u['effective_speaker_ref'] == 'spk:self' or _MEMO_TRIGGER_RE.search(u['text_clean']))
            and _effective_char_count(u['text_clean']) >= 4
            and not _WEAK_BACKCHANNEL_RE.match(u['text_clean'].strip())
        ]
        sep_quality = 'medium' if valid_comm else 'none'

    comment_ids = {u['utterance_id'] for u in valid_comm}
    for u in all_seg_utts:
        if u.get('track_role') in ('secondary', 'probable_echo'):
            continue
        if u['channel'] == 'mic' and u['utterance_id'] in comment_ids:
            u['track_role'] = 'user_commentary'
        elif u['channel'] == 'mic' and ingest_path in ('mic_with_win_ctx', 'mic_ambient_inferred'):
            u['track_role'] = 'media'

    if not valid_comm:
        return False, 'none', []

    # Group commentary utterances within <=15s into commentary_spans with media anchors
    spans: list[dict] = []
    cur_group: list[dict] = [valid_comm[0]]
    for u in valid_comm[1:]:
        if u['start_ms'] - cur_group[-1]['end_ms'] <= 15_000:
            cur_group.append(u)
        else:
            spans.append(_build_commentary_span(len(spans) + 1, cur_group, sys_media))
            cur_group = [u]
    spans.append(_build_commentary_span(len(spans) + 1, cur_group, sys_media))
    return True, sep_quality, spans


def _build_commentary_span(idx: int, group: list[dict], media_utts: list[dict]) -> dict:
    s_ms = group[0]['start_ms']
    e_ms = group[-1]['end_ms']
    ctx = [
        mu for mu in media_utts
        if s_ms - 20_000 <= mu['end_ms'] and mu['start_ms'] <= s_ms + 3_000
    ][-3:]
    anchor_ms = ctx[0]['start_ms'] if ctx else max(0, s_ms - 12_000)
    return {
        'span_id': f'csp_{idx:02d}',
        'start_ms': s_ms,
        'end_ms': e_ms,
        'commentary_utterance_ids': [u['utterance_id'] for u in group],
        'media_anchor': {
            'anchor_ms': anchor_ms,
            'context_utterance_ids': [mu['utterance_id'] for mu in ctx],
        },
    }


def _classify_segment(
    eff_utts: list[dict],
    all_utts: list[dict],
    scr: dict[str, list[dict]],
    cfg: L1Config,
) -> dict[str, Any]:
    if not eff_utts:
        return {
            'scene_type': 'ambient_noise',
            'confidence': 0.95,
            'media_meta': None,
            'work_scene_meta': {},
            'commentary_spans': [],
        }

    s_ms = min(u['start_ms'] for u in all_utts)
    e_ms = max(u['end_ms'] for u in all_utts)
    speech_ms = sum(max(0, u['end_ms'] - u['start_ms']) for u in eff_utts)
    non_empty = [u for u in eff_utts if _effective_char_count(u['text_clean']) > 0]
    if not non_empty:
        return {
            'scene_type': 'ambient_noise',
            'confidence': 0.95,
            'media_meta': None,
            'work_scene_meta': {},
            'commentary_spans': [],
        }

    slice_cov = _tag_slice_coverage(eff_utts)
    meeting_wins = _meeting_spans_overlapping(scr, s_ms, e_ms)
    media_wins = [s for s in scr['media_spans'] if s['end_ms'] >= s_ms and s['start_ms'] <= e_ms]

    mic_utts = [u for u in non_empty if u['channel'] == 'mic']
    sys_utts = [u for u in non_empty if u['channel'] == 'sys']
    echo_utts = [u for u in all_utts if u.get('probable_echo')]

    known_spks = {u['effective_speaker_ref'] for u in non_empty if u['effective_speaker_ref'] != 'spk:unknown'}
    known_orig = [u for u in non_empty if u['orig_speaker_ref'] != 'spk:unknown']
    known_ratio = len(known_orig) / len(non_empty) if non_empty else 0.0
    ch_turns = _turn_alternations(non_empty, by_speaker=False)
    spk_turns = _turn_alternations(non_empty, by_speaker=True)

    # 1. Active meeting window OR real mic+sys alternating conversation
    if media_wins:
        has_two_way = len(mic_utts) >= 2 and len(sys_utts) >= 2 and ch_turns >= 3
    else:
        short_2turn_call = (
            bool(mic_utts) and bool(sys_utts)
            and non_empty[0]['channel'] == 'mic'
            and len(sys_utts) <= 2
            and slice_cov['media_event_ratio'] < 0.40
        )
        has_two_way = (bool(mic_utts) and bool(sys_utts) and ch_turns >= 2) or short_2turn_call
    if meeting_wins and (mic_utts or sys_utts):
        single_side = bool(mic_utts) and not sys_utts
        win_titles = [str(w.get('window_title') or '') for w in meeting_wins]
        is_1v1_call_win = any('语音通话' in t or '微信' in t for t in win_titles) or any(
            'WeChat' in str(w.get('app_name') or '') for w in meeting_wins
        )
        names_a_meeting = any('会议' in t or 'Zoom' in t for t in win_titles)
        is_call = (is_1v1_call_win or (len(known_spks) <= 2 and ch_turns >= 3)) and not names_a_meeting
        return {
            'scene_type': 'call' if is_call else 'meeting',
            'confidence': 0.88 if single_side else 0.94,
            'media_meta': None,
            'work_scene_meta': {
                'single_side_audio': single_side,
                'speaker_known_ratio': round(known_ratio, 3),
                'turn_alternation_count': max(ch_turns, spk_turns),
            },
            'commentary_spans': [],
        }

    if has_two_way:
        st = 'meeting' if len(known_spks) >= 3 else 'call'
        return {
            'scene_type': st,
            'confidence': 0.90,
            'media_meta': None,
            'work_scene_meta': {
                'single_side_audio': False,
                'speaker_known_ratio': round(known_ratio, 3),
                'turn_alternation_count': ch_turns,
            },
            'commentary_spans': [],
        }

    # 2. Media Path-1 / Path-2 (sys-dominant, no meeting window, no real two-way work turns)
    if sys_utts and not has_two_way:
        ingest_path = 'sys_with_mic_echo' if echo_utts else 'sys_only'
        has_comm, sep_q, comm_spans = _detect_commentary_and_anchors(all_utts, ingest_path)
        subtype = media_wins[0]['media_subtype'] if media_wins else (
            'entertainment' if slice_cov['media_event_ratio'] >= 0.50 else 'unknown_media'
        )
        src_hint = None
        if media_wins:
            mw = media_wins[0]
            src_hint = {
                'app_name': mw.get('app_name'),
                'window_title': mw.get('window_title'),
                'domain': mw.get('domain'),
                'platform': mw.get('platform'),
            }
        return {
            'scene_type': 'media_consumption',
            'confidence': 0.92,
            'media_meta': {
                'media_subtype': subtype,
                'media_ingest_path': ingest_path,
                'has_user_commentary': has_comm,
                'commentary_separation': sep_q,
                'source_hint': src_hint,
            },
            'work_scene_meta': {},
            'commentary_spans': comm_spans,
        }

    # 3. Pure mic branch: check real work chat / offline meeting first vs Path-3/4 media vs solo_memo
    non_self_spks = {s for s in known_spks if s != 'spk:self'}
    combined_text = ' '.join(u['text_clean'] for u in non_empty)
    has_work_cues = bool(_WORK_NEGOTIATION_RE.search(combined_text))
    # Anti-misclassification veto for Path-3/4 media: real multi-speaker Q&A or work negotiation
    if len(known_spks) >= 3 and (spk_turns >= 3 or len(non_empty) >= 5):
        return {
            'scene_type': 'meeting',
            'confidence': 0.84,
            'media_meta': None,
            'work_scene_meta': {
                'single_side_audio': False,
                'speaker_known_ratio': round(known_ratio, 3),
                'turn_alternation_count': spk_turns,
            },
            'commentary_spans': [],
        }

    # Path-3: mic + active WIN media window (verify not overridden by office conversation)
    if media_wins and not (spk_turns >= 4 or (non_self_spks and 'spk:self' in known_spks and has_work_cues)):
        mw = media_wins[0]
        has_comm, sep_q, comm_spans = _detect_commentary_and_anchors(all_utts, 'mic_with_win_ctx')
        return {
            'scene_type': 'media_consumption',
            'confidence': 0.85,
            'media_meta': {
                'media_subtype': mw['media_subtype'],
                'media_ingest_path': 'mic_with_win_ctx',
                'has_user_commentary': has_comm,
                'commentary_separation': sep_q,
                'source_hint': {
                    'app_name': mw.get('app_name'),
                    'window_title': mw.get('window_title'),
                    'domain': mw.get('domain'),
                    'platform': mw.get('platform'),
                },
            },
            'work_scene_meta': {},
            'commentary_spans': comm_spans,
        }

    # Multi-speaker in-person chat (when >=2 speakers OR high Q&A alternations with non-self speech)
    if len(known_spks) >= 2 or (spk_turns >= 2 and non_self_spks):
        return {
            'scene_type': 'in_person_chat',
            'confidence': 0.85 if len(known_spks) >= 2 else 0.72,
            'media_meta': None,
            'work_scene_meta': {
                'single_side_audio': False,
                'speaker_known_ratio': round(known_ratio, 3),
                'turn_alternation_count': spk_turns,
            },
            'commentary_spans': [],
        }

    # Check Q&A dialogue structure even when 55%+ short utterances are speaker=null
    qa_pairs = sum(
        1
        for idx in range(1, len(non_empty))
        if _QUESTION_END_RE.search(non_empty[idx - 1]['text_clean'])
        and (
            _SHORT_ACK_RE.match(non_empty[idx]['text_clean'])
            or non_empty[idx]['orig_speaker_ref'] != non_empty[idx - 1]['orig_speaker_ref']
        )
    )
    if qa_pairs >= 2 and non_self_spks:
        return {
            'scene_type': 'in_person_chat',
            'confidence': 0.81,
            'media_meta': None,
            'work_scene_meta': {
                'single_side_audio': False,
                'speaker_known_ratio': round(known_ratio, 3),
                'turn_alternation_count': max(spk_turns, qa_pairs),
            },
            'commentary_spans': [],
        }

    # Path-4: Pure mic without WIN media window -> Precision-First M_score
    m_score = 0.0
    if not (spk_turns >= 4 or ('spk:self' in known_spks and has_work_cues)):
        if slice_cov['media_event_ratio'] >= 0.40:
            m_score += 0.50 if slice_cov['media_event_ratio'] >= 0.60 else 0.35
        self_utts = [u for u in non_empty if u['effective_speaker_ref'] == 'spk:self']
        self_ratio = len(self_utts) / len(non_empty) if non_empty else 0.0
        avg_dur = speech_ms / len(non_empty) if non_empty else 0.0
        if self_ratio < 0.15 and spk_turns <= 1 and (avg_dur >= 10_000 or len(non_empty) >= 2):
            m_score += 0.25
        if _MEDIA_GENRE_CUE_RE.search(combined_text):
            m_score += 0.35

    if m_score >= cfg.media_mic_auto_min:
        subtype = (
            'entertainment'
            if slice_cov['media_event_ratio'] >= 0.60 and _effective_char_count(combined_text) < 40
            else ('editorial' if _MEDIA_GENRE_CUE_RE.search(combined_text) else 'unknown_media')
        )
        has_comm, sep_q, comm_spans = _detect_commentary_and_anchors(all_utts, 'mic_ambient_inferred')
        return {
            'scene_type': 'media_consumption',
            'confidence': round(min(0.95, m_score), 3),
            'media_meta': {
                'media_subtype': subtype,
                'media_ingest_path': 'mic_ambient_inferred',
                'has_user_commentary': has_comm,
                'commentary_separation': sep_q,
                'source_hint': None,
            },
            'work_scene_meta': {},
            'commentary_spans': comm_spans,
        }
    if 0.50 <= m_score < cfg.media_mic_auto_min:
        return {
            'scene_type': 'mixed_uncertain',
            'confidence': 0.65,
            'media_meta': None,
            'work_scene_meta': {'suspected_media_score': round(m_score, 3)},
            'commentary_spans': [],
        }

    # 4. Solo memo vs ambient noise (including short-memo rescue)
    if speech_ms < cfg.short_memo_floor_ms or len(non_empty) < 2:
        rescued, trigger = _is_short_memo_rescue(non_empty)
        if rescued:
            return {
                'scene_type': 'solo_memo',
                'confidence': 0.90,
                'media_meta': None,
                'work_scene_meta': {'rescued_short_memo': True, 'rescue_trigger': trigger},
                'commentary_spans': [],
            }
        if _is_noise_mutter(non_empty, slice_cov):
            return {
                'scene_type': 'ambient_noise',
                'confidence': 0.88,
                'media_meta': None,
                'work_scene_meta': {},
                'commentary_spans': [],
            }
        return {
            'scene_type': 'solo_memo',
            'confidence': 0.72,
            'media_meta': None,
            'work_scene_meta': {'low_priority': True},
            'commentary_spans': [],
        }

    if _is_noise_mutter(non_empty, slice_cov):
        return {
            'scene_type': 'ambient_noise',
            'confidence': 0.86,
            'media_meta': None,
            'work_scene_meta': {},
            'commentary_spans': [],
        }

    return {
        'scene_type': 'solo_memo',
        'confidence': 0.86,
        'media_meta': None,
        'work_scene_meta': {},
        'commentary_spans': [],
    }


# ---------------------------------------------------------------------------
# Stage 1B: Conditional LLM Refinement + Circuit Breaker
# ---------------------------------------------------------------------------


def _make_1b_lines(items: list[dict], start_idx: int, tz_offset_min: int) -> list[dict]:
    return [
        {
            'idx': start_idx + k,
            't': _fmt_hms(u['start_ms'], tz_offset_min),
            'ch': u['channel'],
            'sp': u['speaker_name'],
            'text': u['text_clean'][:120],
        }
        for k, u in enumerate(items)
    ]


def _call_stage1b_safe(
    llm_client: Stage1BClient | None,
    method_name: str,
    req: dict[str, Any],
    breaker: dict[str, Any],
    cfg: L1Config,
) -> dict[str, Any] | None:
    if llm_client is None or breaker['tripped']:
        return None
    try:
        fn = getattr(llm_client, method_name)
        resp = fn(req)
        if not isinstance(resp, dict):
            raise ValueError('Stage 1B response is not a dict')
        breaker['consecutive_failures'] = 0
        breaker['calls'] += 1
        return resp
    except Exception:  # noqa: BLE001
        breaker['consecutive_failures'] += 1
        breaker['failures'] += 1
        if breaker['consecutive_failures'] >= cfg.stage1b_breaker_fails:
            breaker['tripped'] = True
        return None


# ---------------------------------------------------------------------------
# Stage 1C: Post-Processing, Solo-Memo Merge, Pause-Aligned Sub-Windows
# ---------------------------------------------------------------------------


def _build_sub_windows(eff_utts: list[dict], start_ms: int, end_ms: int, cfg: L1Config) -> list[dict]:
    if not eff_utts:
        return [{'win_idx': 0, 'start_ms': start_ms, 'end_ms': end_ms, 'utt_idx_range': [1, 0]}]
    total_chars = sum(_effective_char_count(u['text_clean']) for u in eff_utts)
    if (end_ms - start_ms) <= cfg.subwin_trigger_ms and total_chars <= 3_500:
        return [{'win_idx': 0, 'start_ms': start_ms, 'end_ms': end_ms, 'utt_idx_range': [1, len(eff_utts)]}]

    windows: list[dict] = []
    cur_idx = 0
    n = len(eff_utts)
    win_idx = 0
    while cur_idx < n:
        cur_start = eff_utts[cur_idx]['start_ms'] if win_idx > 0 else start_ms
        if (end_ms - cur_start) <= cfg.subwin_target_ms + 240_000:
            windows.append({
                'win_idx': win_idx,
                'start_ms': cur_start,
                'end_ms': end_ms,
                'utt_idx_range': [cur_idx + 1, n],
            })
            break

        target_end = cur_start + cfg.subwin_target_ms
        # Search [target_end - 60s, target_end + 60s] for best pause / speaker switch / sentence end
        best_split = None
        best_score = -1.0
        for j in range(cur_idx + 1, n):
            u_prev, u_next = eff_utts[j - 1], eff_utts[j]
            if u_prev['end_ms'] < target_end - 60_000:
                continue
            if u_prev['end_ms'] > target_end + 60_000:
                break
            gap = u_next['start_ms'] - u_prev['end_ms']
            sc = 0.0
            if gap >= 2_000:
                sc += 100.0 + min(gap, 30_000) / 1000.0
            if (
                u_prev['effective_speaker_ref'] != u_next['effective_speaker_ref']
                or u_prev['channel'] != u_next['channel']
            ):
                sc += 30.0
            if u_prev['text_clean'].rstrip().endswith(('。', '！', '？', '.', '!', '?')):
                sc += 10.0
            # Tie-break closest to target_end
            sc -= abs(u_prev['end_ms'] - target_end) / 100_000.0
            if sc > best_score:
                best_score = sc
                best_split = j

        if best_split is None:
            # Fallback: first utterance boundary crossing target_end
            best_split = next((j for j in range(cur_idx + 1, n) if eff_utts[j - 1]['end_ms'] >= target_end), n)

        actual_end = eff_utts[best_split - 1]['end_ms']
        # Absorb short tail < 4 min into current window
        if best_split >= n or (end_ms - actual_end) < 240_000:
            windows.append({
                'win_idx': win_idx,
                'start_ms': cur_start,
                'end_ms': end_ms,
                'utt_idx_range': [cur_idx + 1, n],
            })
            break

        windows.append({
            'win_idx': win_idx,
            'start_ms': cur_start,
            'end_ms': actual_end,
            'utt_idx_range': [cur_idx + 1, best_split],
        })
        win_idx += 1

        # Next window starts ~overlap_ms earlier, aligned to complete utterance start
        overlap_target = actual_end - cfg.subwin_overlap_ms
        next_idx = best_split
        for k in range(best_split - 1, cur_idx, -1):
            if eff_utts[k]['start_ms'] >= overlap_target:
                next_idx = k
            else:
                break
        if next_idx <= cur_idx:
            next_idx = best_split
        cur_idx = next_idx

    return windows


# ---------------------------------------------------------------------------
# Stage 1D: Debounce, scene_id Inheritance & Override Replay
# ---------------------------------------------------------------------------


def _time_iou(a_s: int, a_e: int, b_s: int, b_e: int) -> float:
    inter = max(0, min(a_e, b_e) - max(a_s, b_s))
    union = max(a_e, b_e) - min(a_s, b_s)
    if union <= 0:
        return 1.0 if a_s == b_s and a_e == b_e else 0.0
    return inter / union


def _scene_sim(new_scn: dict, old_scn: dict) -> float:
    un = {u['utterance_id'] for u in new_scn.get('utterances', [])}
    uo = set(old_scn.get('utterance_ids') or [u['utterance_id'] for u in old_scn.get('utterances', [])])
    tiou = _time_iou(int(new_scn['start_ms']), int(new_scn['end_ms']), int(old_scn['start_ms']), int(old_scn['end_ms']))
    if un or uo:
        union = un | uo
        jac = len(un & uo) / len(union) if union else 0.0
        return 0.6 * jac + 0.4 * tiou
    return tiou


def _cov_ratio(
    u_sub: set[str],
    u_sup: set[str],
    s_sub: int,
    e_sub: int,
    s_sup: int,
    e_sup: int,
) -> float:
    if u_sub and u_sup:
        return len(u_sub & u_sup) / len(u_sub)
    inter = max(0, min(e_sub, e_sup) - max(s_sub, s_sup))
    dur = max(1, e_sub - s_sub)
    return inter / dur


def _inherit_scene_ids(
    candidates: list[dict],
    prev_scenes: list[dict[str, Any]] | None,
    overrides: list[dict[str, Any]],
    cfg: L1Config,
    now_ms: int,
    window_bounds: dict[str, Any] | None = None,
) -> tuple[list[dict], list[dict], list[str]]:
    if not prev_scenes:
        for scn in candidates:
            scn['scene_id'] = new_ulid('scn_', ts_ms=scn['start_ms'])
            scn['split_from_scene_id'] = None
        return candidates, [], []

    override_scene_ids = {str(ov.get('target_scene_id')) for ov in overrides if ov.get('target_scene_id')}
    old_list = list(prev_scenes)
    redirects: list[dict] = []
    orphaned_scene_ids: list[str] = []

    new_utts = [{u['utterance_id'] for u in s.get('utterances', [])} for s in candidates]
    old_utts = [
        set(s.get('utterance_ids') or [u['utterance_id'] for u in s.get('utterances', [])])
        for s in old_list
    ]

    sims: dict[tuple[int, int], float] = {}
    cov_old_mat: dict[tuple[int, int], float] = {}
    cov_new_mat: dict[tuple[int, int], float] = {}
    for ni, nscn in enumerate(candidates):
        ns, ne = int(nscn['start_ms']), int(nscn['end_ms'])
        for oi, oscn in enumerate(old_list):
            os_, oe = int(oscn['start_ms']), int(oscn['end_ms'])
            sims[(ni, oi)] = _scene_sim(nscn, oscn)
            cov_old_mat[(ni, oi)] = _cov_ratio(old_utts[oi], new_utts[ni], os_, oe, ns, ne)
            cov_new_mat[(ni, oi)] = _cov_ratio(new_utts[ni], old_utts[oi], ns, ne, os_, oe)

    def _old_priority(oscn: dict) -> tuple[int, int]:
        has_ovr = 1 if (oscn.get('lifecycle') == 'edited' or str(oscn.get('scene_id')) in override_scene_ids) else 0
        return (has_ovr, int(oscn.get('speech_ms') or (int(oscn['end_ms']) - int(oscn['start_ms']))))

    assigned_new: dict[int, str] = {}
    split_from: dict[int, str | None] = {}
    used_old: set[str] = set()

    # 1. Check N-to-1 merges first: one new scene covers >=2 old scenes significantly
    for ni in range(len(candidates)):
        absorbed = []
        for oi, oscn in enumerate(old_list):
            oid_str = str(oscn['scene_id'])
            if oid_str in used_old:
                continue
            if sims[(ni, oi)] >= cfg.scene_id_inherit_min or cov_old_mat[(ni, oi)] >= 0.70:
                absorbed.append((oi, oscn))
        if len(absorbed) >= 2:
            absorbed.sort(key=lambda pair: _old_priority(pair[1]), reverse=True)
            _, win_old = absorbed[0]
            win_id = str(win_old['scene_id'])
            assigned_new[ni] = win_id
            split_from[ni] = None
            used_old.add(win_id)
            for _, other_old in absorbed[1:]:
                other_id = str(other_old['scene_id'])
                if other_id != win_id:
                    redirects.append({
                        'from_scene_id': other_id,
                        'to_scene_id': win_id,
                        'reason': 'user_merge' if _old_priority(other_old)[0] else 'auto_merge',
                        'created_at_ms': now_ms,
                    })
                    used_old.add(other_id)

    # 2. Check 1-to-N splits: multiple unassigned new scenes fall inside one old scene
    for oi, oscn in enumerate(old_list):
        oid_str = str(oscn['scene_id'])
        if oid_str in used_old:
            continue
        uo = old_utts[oi]
        parts: list[int] = []
        for ni in range(len(candidates)):
            if ni in assigned_new:
                continue
            if cov_new_mat[(ni, oi)] >= 0.70:
                parts.append(ni)
        if len(parts) >= 2:
            if uo:
                covered = set()
                for ni in parts:
                    covered |= new_utts[ni]
                combined_cov = len(covered & uo) / len(uo)
            else:
                os_, oe = int(oscn['start_ms']), int(oscn['end_ms'])
                inter_sum = sum(
                    max(0, min(int(candidates[ni]['end_ms']), oe) - max(int(candidates[ni]['start_ms']), os_))
                    for ni in parts
                )
                combined_cov = inter_sum / max(1, oe - os_)
            if combined_cov >= 0.50:
                parts.sort(
                    key=lambda ni: (int(candidates[ni]['speech_ms']), len(new_utts[ni])),
                    reverse=True,
                )
                win_ni = parts[0]
                assigned_new[win_ni] = oid_str
                split_from[win_ni] = None
                used_old.add(oid_str)
                for other_ni in parts[1:]:
                    assigned_new[other_ni] = new_ulid('scn_', ts_ms=candidates[other_ni]['start_ms'])
                    split_from[other_ni] = oid_str

    # 3. Remaining 1-to-1 matches: symmetric sim >= 0.70, OR 1-to-1 superset growth (cov_old >= 0.70),
    #    OR single-scene shrink (cov_new >= 0.70 and sim >= 0.35).
    pairs: list[tuple[int, float, float, int, int]] = []
    for ni in range(len(candidates)):
        if ni in assigned_new:
            continue
        for oi in range(len(old_list)):
            oid_str = str(old_list[oi]['scene_id'])
            if oid_str in used_old:
                continue
            sim = sims[(ni, oi)]
            c_old = cov_old_mat[(ni, oi)]
            c_new = cov_new_mat[(ni, oi)]
            if sim >= cfg.scene_id_inherit_min:
                pairs.append((2, sim, c_old, ni, oi))
            elif c_old >= 0.70:
                pairs.append((1, c_old, sim, ni, oi))
            elif c_new >= 0.70 and sim >= 0.35:
                pairs.append((0, sim, c_new, ni, oi))
    pairs.sort(reverse=True)
    for _, _, _, ni, oi in pairs:
        oid_str = str(old_list[oi]['scene_id'])
        if ni in assigned_new or oid_str in used_old:
            continue
        assigned_new[ni] = oid_str
        split_from[ni] = None
        used_old.add(oid_str)

    for ni, scn in enumerate(candidates):
        scn['scene_id'] = assigned_new.get(ni) or new_ulid('scn_', ts_ms=scn['start_ms'])
        scn['split_from_scene_id'] = split_from.get(ni)

    # 4. Retire any prev_scenes strictly inside the recomputed target window that were neither
    #    inherited nor redirected (prevents stale/overlapping ghosts after recomputation).
    if window_bounds:
        t_date = window_bounds.get('target_date')
        w_s = window_bounds.get('start_ms')
        w_e = window_bounds.get('end_ms')
        for oi, oscn in enumerate(old_list):
            oid_str = str(oscn['scene_id'])
            if oid_str in used_old:
                continue
            os_, oe = int(oscn['start_ms']), int(oscn['end_ms'])
            in_target = bool(
                (t_date and oscn.get('primary_date') == t_date)
                or (w_s is not None and w_e is not None and os_ >= int(w_s) and oe <= int(w_e))
            )
            if not in_target:
                continue
            # If mostly absorbed into a surviving candidate, emit redirect; otherwise tombstone as orphan
            best_ni = None
            best_cov = 0.0
            for ni in range(len(candidates)):
                c_old = cov_old_mat[(ni, oi)]
                if c_old > best_cov:
                    best_cov = c_old
                    best_ni = ni
            if best_ni is not None and best_cov >= 0.50:
                redirects.append({
                    'from_scene_id': oid_str,
                    'to_scene_id': str(candidates[best_ni]['scene_id']),
                    'reason': 'auto_recompute_superseded',
                    'created_at_ms': now_ms,
                })
            else:
                orphaned_scene_ids.append(oid_str)

    return candidates, redirects, orphaned_scene_ids


# ---------------------------------------------------------------------------
# Main Pure-Function Entrypoint
# ---------------------------------------------------------------------------


def run_l1_window(
    window_bounds: dict[str, Any],
    utterances: list[dict[str, Any]],
    screen_spans: dict[str, Any] | list[dict[str, Any]] | None = None,
    speaker_reg: dict[str, Any] | None = None,
    prev_scenes: list[dict[str, Any]] | None = None,
    user_overrides: list[dict[str, Any]] | None = None,
    cfg: L1Config | None = None,
    llm_client: Stage1BClient | None = None,
    now_ms: int | None = None,
    tz_offset_min: int = 480,
    media_overlaps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the 5-stage pure-function L1 segmentation and classification pipeline."""
    cfg = cfg or L1Config()
    scr = _normalize_screen_spans(screen_spans)
    overrides = _active_overrides(user_overrides)
    rule_ver = cfg.config_hash()

    normed, overlap_meta = _prepare_utterances(utterances, speaker_reg, cfg, media_overlaps=media_overlaps)
    eff = [u for u in normed if not u['probable_echo'] and u['track_role'] != 'secondary']
    if now_ms is None:
        now_ms = (max(u['end_ms'] for u in normed) + 600_000) if normed else int(window_bounds.get('end_ms') or 0)

    # Signatures for cache key
    l0_sig = _sha256_hex([
        (
            u['utterance_id'], u['start_ms'], u['end_ms'], u['channel'],
            u['device_id'], u['text_clean'], u['orig_speaker_ref'], u.get('anon_ref'), u['audio_events'],
        )
        for u in normed
    ])
    scr_sig = _sha256_hex([
        (s['start_ms'], s['end_ms'], s.get('app_name'), s.get('window_title'), s.get('domain'))
        for s in scr['focused_spans'] + scr['alive_special_spans']
    ])
    manual_sig = _sha256_hex([
        (ov.get('override_id'), ov.get('op_type'), ov.get('target_scene_id'), ov.get('payload'))
        for ov in overrides
    ])

    if not eff:
        l1_cache_key = _sha256_hex({
            'schema': 'l1.v1', 'l0_sig': l0_sig, 'scr_sig': scr_sig,
            'manual_sig': manual_sig, 'rule_ver': rule_ver, 'llm_ver': '',
        })
        _, _, orphaned_scene_ids = _inherit_scene_ids([], prev_scenes, overrides, cfg, now_ms, window_bounds)
        return {
            'scenes': [],
            'redirects': [],
            'orphaned_scene_ids': orphaned_scene_ids,
            'l1_cache_key': l1_cache_key,
            'degraded_no_llm': False,
            'diagnostics': {'utterances_in': len(normed), 'effective': 0, 'stage1b_calls': 0},
        }

    split_uids, merge_ranges, applied_ov_ids = _resolve_split_merge_anchors(eff, overrides, prev_scenes)
    hard_splits = _compute_hard_splits(eff, scr, split_uids, merge_ranges, overlap_meta, cfg)

    breaker = {'consecutive_failures': 0, 'tripped': False, 'calls': 0, 'failures': 0}
    soft_candidates_diag: list[dict] = []
    boundary_splits: dict[int, str] = dict(hard_splits)

    # Scan soft boundaries inside each hard-split chunk
    timeline = TimeIndex(eff)
    hard_idx_list = [0] + sorted(hard_splits.keys()) + [len(eff)]
    for b_idx in range(len(hard_idx_list) - 1):
        lo, hi = hard_idx_list[b_idx], hard_idx_list[b_idx + 1]
        for i in range(lo + 1, hi):
            if _in_merge_protection(eff[i - 1]['end_ms'], eff[i]['start_ms'], merge_ranges):
                continue
            sc, reasons = score_soft_boundary(timeline, i, scr, cfg)
            if sc >= cfg.soft_split_high:
                boundary_splits[i] = 'soft_high:' + ','.join(reasons)
                soft_candidates_diag.append(
                    {'idx': i, 'score': round(sc, 3), 'decision': 'split_rule', 'reasons': reasons}
                )
            elif cfg.soft_split_low <= sc < cfg.soft_split_high:
                b_win = [
                    s.get('window_title')
                    for s in _meeting_spans_overlapping(scr, eff[i - 1]['start_ms'], eff[i - 1]['end_ms'])
                ]
                a_win = [
                    s.get('window_title') for s in _meeting_spans_overlapping(scr, eff[i]['start_ms'], eff[i]['end_ms'])
                ]
                req = {
                    'task': 'boundary_judge',
                    'prompt_version': 'l1_stage1b_boundary_v1.0',
                    'max_output_tokens': 96,
                    'candidate': {
                        'gap_ms': max(0, eff[i]['start_ms'] - eff[i - 1]['end_ms']),
                        'soft_score': round(sc, 3),
                        'reasons': reasons,
                        'window_before': b_win[0] if b_win else None,
                        'window_after': a_win[0] if a_win else None,
                    },
                    'before_lines': _make_1b_lines(eff[max(lo, i - 6) : i], 1, tz_offset_min),
                    'after_lines': _make_1b_lines(
                        eff[i : min(hi, i + 6)], len(eff[max(lo, i - 6) : i]) + 1, tz_offset_min
                    ),
                }
                resp = _call_stage1b_safe(llm_client, 'judge_boundary', req, breaker, cfg)
                if resp and resp.get('decision') == 'split' and resp.get('confidence_grade') in ('high', 'medium'):
                    boundary_splits[i] = 'stage1b:' + str(resp.get('reason_code') or 'llm_split')
                    soft_candidates_diag.append({'idx': i, 'score': round(sc, 3), 'decision': 'split_1b'})
                else:
                    soft_candidates_diag.append({'idx': i, 'score': round(sc, 3), 'decision': 'keep'})

    # Build initial segment index spans [lo, hi)
    seg_bounds = [0] + sorted(boundary_splits.keys()) + [len(eff)]
    raw_segments: list[tuple[int, int, str]] = []
    for k in range(len(seg_bounds) - 1):
        lo, hi = seg_bounds[k], seg_bounds[k + 1]
        if lo >= hi:
            continue
        # Long-segment back-to-back scan (>35 min)
        if (
            (eff[hi - 1]['end_ms'] - eff[lo]['start_ms']) > cfg.long_scene_scan_ms
            and llm_client is not None
            and not breaker['tripped']
        ):
            mid = (lo + hi) // 2
            slice_items = eff[max(lo, mid - 8) : min(hi, mid + 8)]
            req = {
                'task': 'long_scene_scan',
                'prompt_version': 'l1_stage1b_long_v1.0',
                'lines': _make_1b_lines(slice_items, 1, tz_offset_min),
            }
            resp = _call_stage1b_safe(llm_client, 'scan_long_scene', req, breaker, cfg)
            if resp and resp.get('decision') == 'split' and resp.get('confidence_grade') == 'high':
                split_idx = resp.get('split_after_idx')
                if isinstance(split_idx, int) and 1 <= split_idx < len(slice_items):
                    abs_split = max(lo, mid - 8) + split_idx
                    if lo < abs_split < hi:
                        raw_segments.append((lo, abs_split, boundary_splits.get(lo, 'start')))
                        raw_segments.append((abs_split, hi, 'stage1b_long_scan'))
                        continue
        raw_segments.append((lo, hi, boundary_splits.get(lo, 'start')))

    # Attach secondary & echo utterances into their covering segment bounds
    classified_segs: list[dict] = []
    duplicates = [
        (u['start_ms'] + int(u.get('calibrated_shift_ms') or 0), u)
        for u in normed if u['probable_echo'] or u['track_role'] == 'secondary'
    ]
    for lo, hi, split_reason in raw_segments:
        eff_slice = eff[lo:hi]
        s_ms = eff_slice[0]['start_ms']
        e_ms = eff_slice[-1]['end_ms']
        all_slice = eff_slice + [u for t, u in duplicates if s_ms - 5_000 <= t <= e_ms + 5_000]
        all_slice.sort(key=lambda u: (u['start_ms'], u['utterance_id']))
        cls = _classify_segment(eff_slice, all_slice, scr, cfg)

        # Stage 1B type disambiguation when rule confidence < 0.80
        if cls['confidence'] < 0.80 and llm_client is not None and not breaker['tripped']:
            req = {
                'task': 'type_disambiguate',
                'prompt_version': 'l1_stage1b_type_v1.0',
                'rule_guess': cls['scene_type'],
                'lines': _make_1b_lines(eff_slice[:12], 1, tz_offset_min),
            }
            resp = _call_stage1b_safe(llm_client, 'disambiguate_type', req, breaker, cfg)
            valid_types = {
                'meeting', 'call', 'in_person_chat', 'solo_memo', 'media_consumption', 'ambient_noise',
                'mixed_uncertain',
            }
            if resp and resp.get('scene_type') in valid_types:
                cls['scene_type'] = resp['scene_type']
                cls['confidence'] = max(cls['confidence'], 0.82)

        classified_segs.append({
            'eff_utts': eff_slice,
            'all_utts': all_slice,
            'start_ms': s_ms,
            'end_ms': e_ms,
            'split_reason': split_reason,
            'cls': cls,
        })

    # Stage 1C: merge adjacent solo_memo segments within solo_memo_merge_gap_ms (120s)
    merged_segs: list[dict] = []
    for seg in classified_segs:
        if (
            merged_segs
            and seg['cls']['scene_type'] == 'solo_memo'
            and merged_segs[-1]['cls']['scene_type'] == 'solo_memo'
            and seg['split_reason'] != 'user_manual_split'
            and (seg['start_ms'] - merged_segs[-1]['end_ms']) <= cfg.solo_memo_merge_gap_ms
        ):
            prev_seg = merged_segs[-1]
            prev_seg['eff_utts'] = prev_seg['eff_utts'] + seg['eff_utts']
            seen_ids = {u['utterance_id'] for u in prev_seg['all_utts']}
            for u in seg['all_utts']:
                if u['utterance_id'] not in seen_ids:
                    prev_seg['all_utts'].append(u)
                    seen_ids.add(u['utterance_id'])
            prev_seg['all_utts'].sort(key=lambda u: (u['start_ms'], u['utterance_id']))
            gap_merged = max(0, seg['start_ms'] - prev_seg['end_ms'])
            prev_seg['end_ms'] = max(prev_seg['end_ms'], seg['end_ms'])
            prev_seg['cls']['work_scene_meta']['merged_utterance_gap_max_ms'] = max(
                int(prev_seg['cls']['work_scene_meta'].get('merged_utterance_gap_max_ms') or 0),
                gap_merged,
            )
        else:
            merged_segs.append(seg)

    # Build SceneRecord dicts before Stage 1D ID inheritance
    llm_ver = f"{getattr(llm_client, 'model_tag', 'stage1b')}@v1" if breaker['calls'] > 0 else ''
    l1_cache_key = _sha256_hex({
        'schema': 'l1.v1', 'l0_sig': l0_sig, 'scr_sig': scr_sig,
        'manual_sig': manual_sig, 'rule_ver': rule_ver, 'llm_ver': llm_ver,
    })

    # Sub-windows are segmentation too: build them before anonymous cluster labels come back
    for seg in merged_segs:
        seg['_sub_windows'] = _build_sub_windows(
            seg['eff_utts'], min(u['start_ms'] for u in seg['all_utts']), max(u['end_ms'] for u in seg['all_utts']), cfg
        )
    # Restore anonymous WIN-cluster labels hidden from segmentation (unless interpolation found a real speaker)
    for u in normed:
        if u.get('anon_ref') and not u['speaker_interpolated']:
            u['orig_speaker_ref'] = u['effective_speaker_ref'] = u['anon_ref']
            u['speaker_name'] = u['anon_name']
            u['speaker_confidence'] = u['anon_conf']
            u['speaker_provisional'] = u['anon_prov']
    candidates: list[dict] = []
    for seg in merged_segs:
        eff_u = seg['eff_utts']
        all_u = seg['all_utts']
        cls = seg['cls']
        s_ms = min(u['start_ms'] for u in all_u)
        e_ms = max(u['end_ms'] for u in all_u)
        speech_ms = sum(max(0, u['end_ms'] - u['start_ms']) for u in eff_u)
        sub_windows = seg.pop('_sub_windows')

        by_dev_ch: dict[str, set[str]] = {}
        for u in all_u:
            by_dev_ch.setdefault(u['device_id'], set()).add(u['channel'])
        primary_utts = [u for u in all_u if u['track_role'] != 'secondary']
        primary_dev = primary_utts[0]['device_id'] if primary_utts else all_u[0]['device_id']
        tracks = [
            {
                'device_id': dev,
                'channels': sorted(chs),
                'role': 'primary' if dev == primary_dev else 'secondary',
                'clock_offset_ms': next(
                    (overlap_meta[(primary_dev, dev)]['clock_offset_ms']
                     for k in [(primary_dev, dev)] if k in overlap_meta),
                    0,
                ),
            }
            for dev, chs in sorted(by_dev_ch.items())
        ]

        spk_dir: dict[str, dict] = {}
        for u in all_u:
            ref = u['effective_speaker_ref']
            if ref not in spk_dir:
                spk_dir[ref] = {
                    'display_name': u['speaker_name'],
                    'is_self': ref == 'spk:self',
                    'confidence': round(float(u['speaker_confidence']), 3),
                    'provisional': bool(u['speaker_provisional']),
                }

        p_date = _date_str(s_ms, tz_offset_min)
        end_date = _date_str(e_ms, tz_offset_min)
        spans_mid = p_date != end_date

        tx_states = {u['tx_state'] for u in all_u}
        if 'pending' in tx_states or 'recording' in tx_states:
            tx_state = 'pending'
        elif tx_states == {'notext'}:
            tx_state = 'notext'
        elif 'notext' in tx_states:
            tx_state = 'partial'
        else:
            tx_state = 'complete'

        age_ms = now_ms - e_ms
        if tx_state == 'pending' or age_ms < 60_000:
            lifecycle = 'open'
        elif age_ms < 300_000 and not (
            cls['scene_type'] in ('meeting', 'call') and not _meeting_spans_overlapping(scr, e_ms, e_ms + 60_000)
        ):
            lifecycle = 'cooling'
        else:
            lifecycle = 'sealed'

        ov_focused = [s for s in scr['focused_spans'] if s['end_ms'] >= s_ms and s['start_ms'] <= e_ms]
        dom_apps = list(dict.fromkeys(s['app_name'] for s in ov_focused if s.get('app_name')))[:5]
        ov_mtg = _meeting_spans_overlapping(scr, s_ms, e_ms)
        mtg_titles = list(dict.fromkeys(s['window_title'] for s in ov_mtg if s.get('window_title')))
        ov_med = [s for s in scr['media_spans'] if s['end_ms'] >= s_ms and s['start_ms'] <= e_ms]

        meta = dict(cls['work_scene_meta'])
        if cls['media_meta']:
            meta['media_meta'] = cls['media_meta']
            meta['commentary_spans'] = cls['commentary_spans']
        meta['screen_context_summary'] = {
            'available': bool(ov_focused or ov_mtg or ov_med),
            'dominant_apps': dom_apps,
            'meeting_titles': mtg_titles,
            'media_apps_detected': list(dict.fromkeys(s['app_name'] for s in ov_med if s.get('app_name'))),
        }

        gov_ctx = (
            'personal_local'
            if cls['scene_type'] in ('solo_memo', 'media_consumption', 'ambient_noise')
            else 'work_internal'
        )
        gov_notice = 'not_required_solo' if cls['scene_type'] in ('solo_memo', 'ambient_noise') else 'unknown'
        governance = {
            'policy_profile': 'personal',
            'privacy_class': 'L2_private_structured',
            'consent': {
                'notice_status': gov_notice,
                'capture_context': gov_ctx,
                'updated_at_ms': now_ms,
            },
            'retention': {
                'policy_id': 'personal_default',
                'audio_expires_at_ms': None,
                'transcript_expires_at_ms': None,
                'l2_expires_at_ms': None,
                'legal_hold': False,
                'tombstone_state': 'active',
            },
        }

        indexed_utts = []
        for idx_u, u in enumerate(all_u, start=1):
            indexed_utts.append({**u, 'local_idx': idx_u})

        l1_content_hash = _sha256_hex({
            'scene_type': cls['scene_type'],
            'sub_windows': sub_windows,
            'utts': [
                (u['utterance_id'], u['text_clean'], u['effective_speaker_ref'], u['track_role'])
                for u in indexed_utts
            ],
        })

        candidates.append({
            'schema_version': 'l1.v1',
            'scene_id': '',
            'primary_date': p_date,
            'start_ms': s_ms,
            'end_ms': e_ms,
            'speech_ms': speech_ms,
            'spans_midnight': spans_mid,
            'lifecycle': lifecycle,
            'tx_state': tx_state,
            'scene_type': cls['scene_type'],
            'scene_type_confidence': round(float(cls['confidence']), 3),
            'media_subtype': cls['media_meta']['media_subtype'] if cls['media_meta'] else None,
            'media_ingest_path': cls['media_meta']['media_ingest_path'] if cls['media_meta'] else None,
            'has_user_commentary': bool(cls['media_meta']['has_user_commentary']) if cls['media_meta'] else False,
            'primary_device_id': primary_dev,
            'tracks': tracks,
            'sub_windows': sub_windows,
            'meta': meta,
            'governance': governance,
            'speaker_directory': spk_dir,
            'utterances': indexed_utts,
            'l1_cache_key': l1_cache_key,
            'l1_content_hash': l1_content_hash,
            'l1_rule_ver': rule_ver,
            'l1_degraded_no_llm': breaker['tripped'],
            'split_from_scene_id': None,
            'updated_at_ms': now_ms,
        })

    # Stage 1D: Debounce / scene_id inheritance, redirects & orphan retirement
    candidates, redirects, orphaned_scene_ids = _inherit_scene_ids(
        candidates, prev_scenes, overrides, cfg, now_ms, window_bounds=window_bounds,
    )

    # Replay override_type and override_governance at the end of Stage 1D
    scn_by_id = {s['scene_id']: s for s in candidates}
    for ov in overrides:
        sid = str(ov.get('target_scene_id') or '')
        scn = scn_by_id.get(sid)
        if not scn:
            continue
        op = ov.get('op_type')
        p = ov['payload']
        if op == 'override_type':
            if p.get('scene_type'):
                scn['scene_type'] = p['scene_type']
                scn['scene_type_confidence'] = 1.0
            if 'media_subtype' in p:
                scn['media_subtype'] = p['media_subtype']
                if scn['meta'].get('media_meta'):
                    scn['meta']['media_meta']['media_subtype'] = p['media_subtype']
            scn['lifecycle'] = 'edited'
            applied_ov_ids.add(str(ov.get('override_id') or ''))
        elif op == 'override_governance':
            gov = scn['governance']
            if p.get('notice_status'):
                gov['consent']['notice_status'] = p['notice_status']
                gov['consent']['updated_at_ms'] = now_ms
            if 'legal_hold' in p:
                gov['retention']['legal_hold'] = bool(p['legal_hold'])
            if 'local_private_lock' in p:
                gov['local_private_lock'] = bool(p['local_private_lock'])
            scn['lifecycle'] = 'edited'
            applied_ov_ids.add(str(ov.get('override_id') or ''))
        elif op in ('split_scene', 'merge_scenes'):
            scn['lifecycle'] = 'edited'

    # Recompute l1_content_hash after any override_type changes
    for scn in candidates:
        scn['l1_content_hash'] = _sha256_hex({
            'scene_type': scn['scene_type'],
            'media_subtype': scn['media_subtype'],
            'sub_windows': scn['sub_windows'],
            'utts': [
                (u['utterance_id'], u['text_clean'], u['effective_speaker_ref'], u['track_role'])
                for u in scn['utterances']
            ],
        })

    return {
        'scenes': candidates,
        'redirects': redirects,
        'orphaned_scene_ids': orphaned_scene_ids,
        'applied_override_ids': sorted(x for x in applied_ov_ids if x),
        'l1_cache_key': l1_cache_key,
        'degraded_no_llm': breaker['tripped'],
        'diagnostics': {
            'utterances_in': len(normed),
            'effective': len(eff),
            'scenes_out': len(candidates),
            'redirects_out': len(redirects),
            'orphans_out': len(orphaned_scene_ids),
            'cross_device_merges': len(overlap_meta),
            'soft_candidates': soft_candidates_diag,
            'stage1b_calls': breaker['calls'],
            'stage1b_failures': breaker['failures'],
        },
    }
