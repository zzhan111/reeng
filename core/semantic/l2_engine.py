"""l2_engine.py — L2 structured extraction, deterministic EvidenceRef backfill,

media zero-todo guard, commitment direction correction, confidence calibration,
Map-Reduce long-scene merge, and vocab_candidates anti-pollution filtering.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import time
from typing import Any

from .l1_engine import is_hard_cut_pair
from .llm_client import LLMRequestError

POLICY_VERSION = 'gov_personal_v1'
# v1.1: item-level `modality`, cross-chunk context, hard-cut marking. Bumping these changes l2_cache_key, so a
# rerun of a scene supersedes its v1.0 facts (P1 same-scene rerun logic).
PROMPT_VERSIONS = {
    'meeting': 'l2_meeting_zh_v1.1',
    'call': 'l2_call_zh_v1.1',
    'in_person_chat': 'l2_chat_zh_v1.1',
    'solo_memo': 'l2_solo_zh_v1.1',
    'mixed_uncertain': 'l2_mixed_zh_v1.1',
    'commentary_only': 'l2_media_commentary_zh_v1.1',
    'media_notes_on_demand': 'l2_media_notes_zh_v1.0',
    'rule_fastpath': 'l2_fastpath_v1.0',
}

# Speech act of one extracted item. Only binding statements become decisions, commitments, or action items;
# open questions also accept a genuine exploratory question. Items without the field (v1.0 payloads) count as binding.
_MODALITY_ENUM = [
    'binding_decision', 'exploratory_question', 'hypothetical_example', 'opinion', 'third_party_reference',
]
_BINDING_MODALITIES = frozenset({'binding_decision'})
_QUESTION_MODALITIES = frozenset({'binding_decision', 'exploratory_question'})
_HYPOTHETICAL_RE = re.compile(r'(比如说|比如|譬如|例如|假设|假如|假定|打个比方|举个例子|举例来说|设想一下|要是说)')
# Lines of the previous chunk shown read-only before each later chunk, and how far back to look for an open hypothesis
CONTEXT_OVERLAP_UTTS = 6
CONTEXT_HYPOTHESIS_LOOKBACK = 40
_VALUE_TOKEN_RE = re.compile(
    r'\d+(?:\.\d+)?|[周星期礼拜][一二三四五六日天]|[一二三四五六七八九十两]+[天周月年个次号点]'
)
_NUM_CLASSIFIER_RE = re.compile(
    r'[\d一二三四五六七八九十两]+\s*(?:天|个|次|条|份|张|周|月|年|小时|分钟|号|点|人|页|版|期|轮|项|遍|块|元|万|岁)'
)

_GRADE_BASE = {'high': 0.90, 'medium': 0.68, 'low': 0.40}
_UNVERIFIED_FACTOR_STRICT = 0.6  # decisions / open questions heard only from unknown or interpolated speakers
_GRADE_RANK = {'high': 3, 'medium': 2, 'low': 1}
_CONF_GRADE_ENUM = ['high', 'medium', 'low']

_STOPWORDS_ZH = frozenset({
    '今天', '明天', '后天', '昨天', '上午', '下午', '晚上', '现在', '刚才', '时候', '东西',
    '事情', '问题', '方案', '地方', '大家', '各位', '我们', '你们', '他们', '自己', '这里',
    '那里', '这个', '那个', '什么', '怎么', '为什么', '可以', '没有', '已经', '一下', '一起',
    '比较', '非常', '应该', '可能', '需要', '感觉', '觉得', '认为', '确认', '处理', '推进',
    '安排', '讨论', '沟通', '同步', '会议', '通话', '记录', '备注', '老师', '同学', '朋友',
})
_STOPWORDS_EN = frozenset({
    'the', 'and', 'for', 'with', 'this', 'that', 'from', 'have', 'will', 'are', 'was', 'were',
    'not', 'but', 'you', 'they', 'our', 'your', 'can', 'todo', 'done', 'open', 'item', 'meeting',
})
_CJK_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')
_EN_WORD_RE = re.compile(r'^[A-Za-z][A-Za-z0-9._-]{1,}$')
_DIGITS_ONLY_RE = re.compile(r'^[\d\s\-:/.%]+$')
_STRIP_PUNCT_RE = re.compile(r'[\s\W_]+', re.UNICODE)
_TRIVIAL_MEMO_TRIGGER_RE = re.compile(
    r'(?i)(记一下|备忘|提醒我|别忘了|待会儿要|回头要|明天要|下周要|待办|todo)'
)
_TRIVIAL_ACTION_VERB_RE = re.compile(
    r'(?i)(发|改|查|约|买|写|确认|提交|回复|联系|整理|准备|同步|安排|更新|修|测|send|fix|check)'
)
_TRIVIAL_TIME_OR_OBJ_RE = re.compile(
    r'(?i)(今天|明天|后天|周[一二三四五六日天]|下周|上午|下午|晚上|点前|\d+点|报价|合同|文档|接口|代码|邮件|表|方案|绩效|kpi|okr|sop)'
)
TRIVIAL_FRAGMENT_TYPES = frozenset({'solo_memo', 'in_person_chat', 'mixed_uncertain'})
TRIVIAL_FRAGMENT_MAX_CHARS = 14


def is_trivial_fragment_texts(scene_type: str, texts: list[str], *, extraction_mode: str = 'default') -> bool:
    """Return True for ultra-short non-meeting fragments (<15 effective chars, no memo/action signal)."""
    if extraction_mode != 'default' or scene_type not in TRIVIAL_FRAGMENT_TYPES:
        return False
    joined = ' '.join((t or '').strip() for t in texts if (t or '').strip())
    if not joined:
        return True
    if _TRIVIAL_MEMO_TRIGGER_RE.search(joined):
        return False
    if _TRIVIAL_ACTION_VERB_RE.search(joined) and _TRIVIAL_TIME_OR_OBJ_RE.search(joined):
        return False
    eff_chars = len(_STRIP_PUNCT_RE.sub('', joined))
    return eff_chars <= TRIVIAL_FRAGMENT_MAX_CHARS


# A scene has one base extraction at a time; `media_notes_on_demand` is an add-on that lives next to it.
BASE_EXTRACTION_MODES = ('default', 'commentary_only')


def base_extraction_mode(scene_type: Any, has_user_commentary: Any) -> str:
    """The base extraction mode a scene of this type calls for."""
    return 'commentary_only' if str(scene_type) == 'media_consumption' and has_user_commentary else 'default'


def is_trivial_fragment_bundle(bundle: dict[str, Any], *, extraction_mode: str = 'default') -> bool:
    st = str(bundle.get('scene_type') or 'mixed_uncertain')
    if extraction_mode != 'default' or st not in TRIVIAL_FRAGMENT_TYPES:
        return False
    all_utts = list(bundle.get('utterances') or [])
    eff_utts = [u for u in all_utts if not u.get('probable_echo') and u.get('track_role') != 'secondary']
    if not eff_utts:
        eff_utts = all_utts
    texts = [str(u.get('text_clean') or u.get('text_raw') or '') for u in eff_utts]
    return is_trivial_fragment_texts(st, texts, extraction_mode=extraction_mode)

# ---------------------------------------------------------------------------
# Strict JSON Schemas for Inkling-2-Mini (B2 validated)
# ---------------------------------------------------------------------------


_WORK_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'properties': {
        'title': {'type': 'string'},
        'topics': {'type': 'array', 'items': {'type': 'string'}},
        'summary_bullets': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'text': {'type': 'string'},
                    'evidence_indices': {'type': 'array', 'items': {'type': 'integer'}},
                },
                'required': ['text', 'evidence_indices'],
            },
        },
        'participants': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'speaker_ref': {'type': 'string'},
                    'display_name': {'type': 'string'},
                    'role_hint': {'type': ['string', 'null']},
                    'confidence_grade': {'type': 'string', 'enum': _CONF_GRADE_ENUM},
                },
                'required': ['speaker_ref', 'display_name', 'role_hint', 'confidence_grade'],
            },
        },
        'decisions': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'statement': {'type': 'string'},
                    'rationale': {'type': ['string', 'null']},
                    'decided_by': {'type': 'array', 'items': {'type': 'string'}},
                    'scope': {'type': ['string', 'null']},
                    'modality': {'type': 'string', 'enum': _MODALITY_ENUM},
                    'confidence_grade': {'type': 'string', 'enum': _CONF_GRADE_ENUM},
                    'evidence_indices': {'type': 'array', 'items': {'type': 'integer'}},
                },
                'required': ['statement', 'rationale', 'decided_by', 'scope', 'modality', 'confidence_grade',
                    'evidence_indices'],
            },
        },
        'commitments': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'promisor': {'type': 'string'},
                    'promisee': {'type': ['string', 'null']},
                    'direction': {'type': 'string', 'enum': ['i_owe', 'owed_to_me', 'third_party']},
                    'what': {'type': 'string'},
                    'due_raw': {'type': ['string', 'null']},
                    'modality': {'type': 'string', 'enum': _MODALITY_ENUM},
                    'confidence_grade': {'type': 'string', 'enum': _CONF_GRADE_ENUM},
                    'evidence_indices': {'type': 'array', 'items': {'type': 'integer'}},
                },
                'required': ['promisor', 'promisee', 'direction', 'what', 'due_raw', 'modality',
                    'confidence_grade', 'evidence_indices'],
            },
        },
        'action_items': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'title': {'type': 'string'},
                    'owner_ref': {'type': ['string', 'null']},
                    'owner_name': {'type': ['string', 'null']},
                    'due_raw': {'type': ['string', 'null']},
                    'priority_hint': {'type': 'string', 'enum': ['high', 'normal', 'low']},
                    'modality': {'type': 'string', 'enum': _MODALITY_ENUM},
                    'confidence_grade': {'type': 'string', 'enum': _CONF_GRADE_ENUM},
                    'evidence_indices': {'type': 'array', 'items': {'type': 'integer'}},
                },
                'required': ['title', 'owner_ref', 'owner_name', 'due_raw', 'priority_hint', 'modality',
                    'confidence_grade', 'evidence_indices'],
            },
        },
        'open_questions': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'question': {'type': 'string'},
                    'owner_ref': {'type': ['string', 'null']},
                    'modality': {'type': 'string', 'enum': _MODALITY_ENUM},
                    'confidence_grade': {'type': 'string', 'enum': _CONF_GRADE_ENUM},
                    'evidence_indices': {'type': 'array', 'items': {'type': 'integer'}},
                },
                'required': ['question', 'owner_ref', 'modality', 'confidence_grade', 'evidence_indices'],
            },
        },
        'entities': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'kind': {'type': 'string', 'enum': ['person', 'project', 'org', 'term']},
                    'canonical_name': {'type': 'string'},
                    'surface_forms': {'type': 'array', 'items': {'type': 'string'}},
                    'suspected_asr_variants': {'type': 'array', 'items': {'type': 'string'}},
                    'modality': {'type': 'string', 'enum': _MODALITY_ENUM},
                    'confidence_grade': {'type': 'string', 'enum': _CONF_GRADE_ENUM},
                    'evidence_indices': {'type': 'array', 'items': {'type': 'integer'}},
                },
                'required': ['kind', 'canonical_name', 'surface_forms', 'suspected_asr_variants', 'modality',
                    'confidence_grade', 'evidence_indices'],
            },
        },
    },
    'required': [
        'title', 'topics', 'summary_bullets', 'participants',
        'decisions', 'commitments', 'action_items', 'open_questions', 'entities',
    ],
}

_SOLO_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'properties': {
        'title': {'type': 'string'},
        'topics': {'type': 'array', 'items': {'type': 'string'}},
        'summary_bullets': _WORK_SCHEMA['properties']['summary_bullets'],
        'action_items': _WORK_SCHEMA['properties']['action_items'],
        'entities': _WORK_SCHEMA['properties']['entities'],
    },
    'required': ['title', 'topics', 'summary_bullets', 'action_items', 'entities'],
}

_COMMENTARY_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'properties': {
        'title': {'type': 'string'},
        'topics': {'type': 'array', 'items': {'type': 'string'}},
        'commentary_notes': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'kind': {'type': 'string', 'enum': ['idea_to_apply', 'insight', 'question', 'reminder']},
                    'text': {'type': 'string'},
                    'media_context_summary': {'type': 'string'},
                    'confidence_grade': {'type': 'string', 'enum': _CONF_GRADE_ENUM},
                    'evidence_indices': {'type': 'array', 'items': {'type': 'integer'}},
                },
                'required': ['kind', 'text', 'media_context_summary', 'confidence_grade', 'evidence_indices'],
            },
        },
        'action_items': _WORK_SCHEMA['properties']['action_items'],
        'entities': _WORK_SCHEMA['properties']['entities'],
    },
    'required': ['title', 'topics', 'commentary_notes', 'action_items', 'entities'],
}

_MEDIA_NOTES_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'properties': {
        'title': {'type': 'string'},
        'topics': {'type': 'array', 'items': {'type': 'string'}},
        'takeaways': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'text': {'type': 'string'},
                    'evidence_indices': {'type': 'array', 'items': {'type': 'integer'}},
                },
                'required': ['text', 'evidence_indices'],
            },
        },
        'concepts': {
            'type': 'array',
            'items': {
                'type': 'object',
                'additionalProperties': False,
                'properties': {
                    'term': {'type': 'string'},
                    'brief': {'type': 'string'},
                    'vocab_eligible': {'type': 'boolean'},
                },
                'required': ['term', 'brief', 'vocab_eligible'],
            },
        },
    },
    'required': ['title', 'topics', 'takeaways', 'concepts'],
}


# ---------------------------------------------------------------------------
# Hashing & Cache Keys
# ---------------------------------------------------------------------------


def _sha256_prefixed(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return 'sha256:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()


def quote_hash(text: str) -> str:
    norm = re.sub(r'\s+', ' ', (text or '').strip())
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()[:12]


def compute_l2_input_digest(bundle: dict[str, Any], extraction_mode: str = 'default') -> str:
    utts = [
        (
            u.get('local_idx'),
            u.get('channel'),
            u.get('effective_speaker_ref') or u.get('speaker_ref'),
            u.get('text_clean'),
            u.get('audio_events'),
            u.get('track_role'),
        )
        for u in (bundle.get('utterances') or [])
        if not u.get('probable_echo') and u.get('track_role') != 'secondary'
    ]
    scr = (bundle.get('meta') or {}).get('screen_context_summary') or {}
    return _sha256_prefixed({
        'extraction_mode': extraction_mode,
        'scene_type': bundle.get('scene_type'),
        'media_subtype': bundle.get('media_subtype'),
        'sub_windows': bundle.get('sub_windows') or [],
        'utts': utts,
        'meeting_titles': scr.get('meeting_titles') or [],
    })


def compute_l2_cache_key(
    bundle: dict[str, Any],
    *,
    extraction_mode: str = 'default',
    model_id: str = 'inkling-2-mini',
    backend_tag: str = 'llama.cpp-win-cuda',
    prompt_ver: str | None = None,
    policy_ver: str = POLICY_VERSION,
) -> str:
    st = str(bundle.get('scene_type') or 'mixed_uncertain')
    pver = prompt_ver or PROMPT_VERSIONS.get(
        extraction_mode if extraction_mode != 'default' else st,
        PROMPT_VERSIONS['rule_fastpath'],
    )
    return _sha256_prefixed({
        'schema': 'l2.v1',
        'extraction_mode': extraction_mode,
        'l2_input_digest': compute_l2_input_digest(bundle, extraction_mode),
        'model_id': model_id,
        'backend_tag': backend_tag,
        'prompt_ver': pver,
        'policy_ver': policy_ver,
    })


# ---------------------------------------------------------------------------
# Relative Chinese Date Normalizer
# ---------------------------------------------------------------------------

_WEEKDAY_MAP = {'一': 0, '二': 1, '三': 2, '四': 3, '五': 4, '六': 5, '日': 6, '天': 6}
_CN_DIGITS = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
_NUM = r'(\d{1,2}|[一二两三四五六七八九十]{1,3})'
_WEEKDAY_RE = re.compile(r'(下下个?|下个?|上个?|本|这个?)?(?:周|星期|礼拜)([一二三四五六日天])')
_DAYS_RE = re.compile(_NUM + r'\s*天\s*(?:之?内|以内|之?后)')
_DAY_OF_MONTH_RE = re.compile(r'(?<![\d月])' + _NUM + r'\s*号')
_DAY_WORDS = (
    (re.compile('大后天'), 3),
    (re.compile('后天'), 2),
    (re.compile('明[天日早晚]'), 1),
    (re.compile('今[天日早晚]'), 0),
)
_CLOCK_RE = re.compile(
    r'(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|早|晚)?\s*' + _NUM + r'\s*[点时](?:(半)|(\d{1,2})分?)?'
)


def _cn_int(text: str) -> int | None:
    """'8', '八', '十二', '二十五' as an int; None for approximate runs such as '一两'."""
    if text.isdigit():
        return int(text)
    tens, has_ten, ones = text.partition('十')
    if not has_ten:
        return _CN_DIGITS.get(text)
    hi, lo = _CN_DIGITS.get(tens or '一'), _CN_DIGITS.get(ones) if ones else 0
    return None if hi is None or lo is None else hi * 10 + lo


def _month_end(day: dt.date, months_ahead: int = 0) -> dt.date:
    first = day.replace(day=1)
    for _ in range(months_ahead + 1):
        first = (first + dt.timedelta(days=32)).replace(day=1)
    return first - dt.timedelta(days=1)


def _due_day(s: str, base: dt.date) -> dt.date | None:
    """The calendar day a relative Chinese deadline names, seen from `base`."""
    wd = _WEEKDAY_RE.search(s)
    if wd:
        monday = base - dt.timedelta(days=base.weekday())
        day = monday + dt.timedelta(days=_WEEKDAY_MAP[wd.group(2)])
        prefix = (wd.group(1) or '').rstrip('个')
        if prefix:
            return day + dt.timedelta(days=7 * {'下下': 2, '下': 1, '上': -1}.get(prefix, 0))
        return day if day >= base else day + dt.timedelta(days=7)
    for pattern, offset in _DAY_WORDS:
        if pattern.search(s):
            return base + dt.timedelta(days=offset)
    m = _DAYS_RE.search(s)
    n = _cn_int(m.group(1)) if m else None
    if n is not None:
        return base + dt.timedelta(days=n)
    m = _DAY_OF_MONTH_RE.search(s)
    n = _cn_int(m.group(1)) if m else None
    if n is not None:
        for months_ahead in (0, 1):
            last = _month_end(base, months_ahead)
            if n <= last.day and last.replace(day=n) >= base:
                return last.replace(day=n)
    if '月底' in s:
        return _month_end(base, 1 if '下月' in s or '下个月' in s else 0)
    if '年底' in s:
        return dt.date(base.year, 12, 31)
    if '每' not in s and any(word in s for word in ('中午', '下午', '傍晚', '晚上', '点前')):
        return base
    return None


def normalize_due_date(due_raw: str | None, scene_start_ms: int, tz_offset_min: int = 480) -> tuple[str | None, str]:
    """(ISO date or datetime, precision) of a spoken deadline relative to the scene; (None, 'fuzzy') when unclear."""
    if not due_raw or not str(due_raw).strip():
        return None, 'none'
    s = str(due_raw).strip()
    tz = dt.timezone(dt.timedelta(minutes=tz_offset_min))
    scene_start = dt.datetime.fromtimestamp(scene_start_ms / 1000.0, tz=tz)
    base_date = scene_start.date()

    iso_m = re.search(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})', s)
    if iso_m:
        try:
            return dt.date(*map(int, iso_m.groups())).isoformat(), 'date'
        except ValueError:
            pass

    md_m = re.search(r'(\d{1,2})月(\d{1,2})[日号]?', s)
    if md_m:
        try:
            d = dt.date(base_date.year, int(md_m.group(1)), int(md_m.group(2)))
            if d < base_date - dt.timedelta(days=30):
                d = dt.date(base_date.year + 1, d.month, d.day)
            return d.isoformat(), 'date'
        except ValueError:
            pass

    day = _due_day(s, base_date)
    if day is None:
        if '下周' in s or '下星期' in s or '下礼拜' in s:
            return (base_date + dt.timedelta(days=7 - base_date.weekday())).isoformat(), 'week'
        return None, 'fuzzy'

    clock = _CLOCK_RE.search(s)
    hour = _cn_int(clock.group(2)) if clock else None
    if clock is None or hour is None:
        return day.isoformat(), 'date'
    period = clock.group(1) or ''
    if clock.group(2) == '一' and period not in ('凌晨', '中午', '下午'):
        return day.isoformat(), 'date'  # 「早一点」「晚一点」 mean a bit earlier / later, not one o'clock
    minute = 30 if clock.group(3) else int(clock.group(4) or 0)
    if hour == 12 and period in ('晚上', '晚'):
        day, hour = day + dt.timedelta(days=1), 0
    elif hour < 12 and (period in ('下午', '傍晚', '晚上', '晚') or (period == '中午' and hour < 10)):
        hour += 12
    if hour > 23 or minute > 59:
        return day.isoformat(), 'date'
    due = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    half_day = dt.timedelta(hours=12)
    if not period and hour < 12 and due < scene_start <= due + half_day:
        due += half_day  # 「5点前」 said in the afternoon is 17:00
    return due.isoformat(), 'datetime'


# ---------------------------------------------------------------------------
# Evidence Backfill, Calibration, Direction Correction
# ---------------------------------------------------------------------------


def _build_evidence_ref(u: dict[str, Any]) -> dict[str, Any]:
    txt = str(u.get('text_clean') or u.get('text_raw') or '').strip()
    quote = txt[:60]
    spk_ref = str(u.get('effective_speaker_ref') or u.get('speaker_ref') or 'spk:unknown')
    return {
        'utterance_id': str(u['utterance_id']),
        'start_ms': int(u['start_ms']),
        'end_ms': int(u['end_ms']),
        'ts_precision': str(u.get('ts_precision') or 'exact'),
        'channel': str(u.get('channel') or 'mic'),
        'speaker_ref': spk_ref,
        'quote_exact': quote,
        'quote_hash': quote_hash(txt),
    }


def _resolve_evidence(
    indices: Any,
    idx_map: dict[int, dict[str, Any]],
    *,
    require_track_role: str | None = None,
    max_refs: int = 5,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (evidence_refs, matched_utterance_dicts)."""
    if not isinstance(indices, list):
        return [], []
    seen_uids: set[str] = set()
    refs: list[dict[str, Any]] = []
    utts: list[dict[str, Any]] = []
    for raw_idx in indices:
        if not isinstance(raw_idx, int) or isinstance(raw_idx, bool):
            continue
        u = idx_map.get(raw_idx)
        if not u:
            continue
        uid = str(u['utterance_id'])
        if uid in seen_uids:
            continue
        seen_uids.add(uid)
        refs.append(_build_evidence_ref(u))
        utts.append(u)
        if len(refs) >= max_refs:
            break

    if require_track_role is not None and not any(u.get('track_role') == require_track_role for u in utts):
        return [], []
    return refs, utts


def _calibrate_confidence(
    grade: str,
    cited_utts: list[dict[str, Any]],
    bundle: dict[str, Any],
    *,
    owner_ref: str | None = None,
    check_speaker_null: bool = True,
    unverified_factor: float = 0.75,
) -> tuple[float, str]:
    """Calibrated confidence and display tier.

    Evidence whose speakers are all unknown or interpolated multiplies confidence by `unverified_factor` and caps
    the tier at `confirm`. Decisions and open questions pass a stronger factor: a medium-grade item heard only from
    `spk:unknown` (0.68 * 0.6 = 0.41) is `suppressed`, so it never becomes an active fact.
    """
    base = _GRADE_BASE.get(grade, 0.68)
    short_or_approx = all(
        len(re.sub(r'\s+', '', str(u.get('text_clean') or ''))) < 6 or u.get('ts_precision') == 'chunk_approx'
        for u in cited_utts
    )
    ev_factor = 0.88 if (cited_utts and short_or_approx) else 1.0

    up_factor = 1.0
    if bundle.get('scene_type') == 'mixed_uncertain':
        up_factor *= 0.75
    meta = bundle.get('meta') or {}
    if meta.get('single_side_audio'):
        up_factor *= 0.85
    spk_dir = bundle.get('speaker_directory') or {}
    if owner_ref and (spk_dir.get(owner_ref) or {}).get('provisional'):
        up_factor *= 0.85

    all_spk_unverified = bool(cited_utts) and all(
        (u.get('effective_speaker_ref') or u.get('speaker_ref')) == 'spk:unknown'
        or bool(u.get('speaker_interpolated'))
        for u in cited_utts
    )
    if check_speaker_null and all_spk_unverified:
        up_factor *= unverified_factor

    conf = round(max(0.0, min(1.0, base * ev_factor * up_factor)), 3)
    if conf >= 0.75:
        tier = 'auto'
    elif conf >= 0.45:
        tier = 'confirm'
    else:
        tier = 'suppressed'

    if bundle.get('scene_type') == 'mixed_uncertain' and tier == 'auto':
        tier = 'confirm'
    if check_speaker_null and all_spk_unverified and tier == 'auto':
        tier = 'confirm'
    return conf, tier


_SELF_WORDS = frozenset({'我', '本人', '自己', 'self', 'me'})
_NOBODY_WORDS = frozenset(
    {'unknown', 'none', 'null', '未知', '不明', '待定', '未定', '未明确', '未指定', '说话人待定', '未知说话人'}
)
_SPK_REF_RE = re.compile(r'spk:[\w.:-]*\w')


def resolve_speaker_ref(text: Any, names: dict[str, str]) -> str:
    """The speaker_ref an extraction means by `text`; the text itself when it names no speaker (「对方」, 「团队」).

    The model reads lines labelled 「说话人 2 (spk:win:2)」 and mostly writes back a part of the label: 「老大」,
    「说话人2」, 「240」. `names` maps the speakers of the scene to the names in those labels.
    """
    s = str(text or '').strip()
    if s in names:
        return s
    key = re.sub(r'\s+', '', s).removeprefix('疑似:')
    if key.lower() in _SELF_WORDS:
        return 'spk:self'
    refs = set(_SPK_REF_RE.findall(s))
    if len(refs) == 1:
        return refs.pop()
    for ref, name in names.items():
        if key and re.sub(r'\s+', '', name) == key:
            return ref
    if key.isdigit():
        numbered = [ref for ref in names if ref.endswith(f':{key}')]
        if len(numbered) == 1:
            return numbered[0]
    return 'spk:unknown' if key.lower() in _NOBODY_WORDS else s


def _person_ref(text: Any, bundle: dict[str, Any]) -> str:
    spk_dir = bundle.get('speaker_directory') or {}
    return resolve_speaker_ref(text, {
        str(ref): str((info or {}).get('display_name') or '') for ref, info in spk_dir.items()
    })


def _correct_commitment_direction(
    promisor: str,
    promisee: str | None,
    bundle: dict[str, Any],
) -> tuple[str, str | None, str]:
    p_or = _person_ref(promisor, bundle)
    p_ee = _person_ref(promisee, bundle) if promisee else None
    if p_or == 'spk:self':
        return p_or, p_ee, 'i_owe'
    if p_ee == 'spk:self':
        return p_or, p_ee, 'owed_to_me'
    return p_or, p_ee, 'third_party'


def _item_modality(item: dict[str, Any], cited_utts: list[dict[str, Any]]) -> str:
    """Speech act of one LLM item; a binding label on lines that all open with an example cue is downgraded.

    v1.0 payloads have no `modality` and count as binding.
    """
    mod = str(item.get('modality') or 'binding_decision')
    if mod not in _MODALITY_ENUM:
        mod = 'binding_decision'
    if mod == 'binding_decision' and cited_utts and all(
        _HYPOTHETICAL_RE.search(str(u.get('text_clean') or u.get('text_raw') or '')) for u in cited_utts
    ):
        return 'hypothetical_example'
    return mod


def _bigram_list(text: str) -> list[str]:
    s = _STRIP_PUNCT_RE.sub('', (text or '').lower())
    return [s[i : i + 2] for i in range(len(s) - 1)] if len(s) > 1 else ([s] if s else [])


def texts_near_duplicate(a: str, b: str, *, min_dice: float = 0.7) -> bool:
    """Same statement reworded: character-bigram Dice >= min_dice and the same numbers, dates and counts.

    Differing value tokens ("周三" vs "周五", "8天" vs "18天") are a different fact, never a duplicate.
    """
    sa, sb = _STRIP_PUNCT_RE.sub('', a or '').lower(), _STRIP_PUNCT_RE.sub('', b or '').lower()
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    if min(len(sa), len(sb)) < 6:
        return False
    if sorted(_VALUE_TOKEN_RE.findall(sa)) != sorted(_VALUE_TOKEN_RE.findall(sb)):
        return False
    ba, bb = set(_bigram_list(sa)), set(_bigram_list(sb))
    return 2 * len(ba & bb) / (len(ba) + len(bb)) >= min_dice


# ---------------------------------------------------------------------------
# Prompt Formatting & Map-Reduce Merge
# ---------------------------------------------------------------------------


def _format_lines_prompt(
    utts: list[dict[str, Any]],
    bundle: dict[str, Any],
    tz_offset_min: int,
    *,
    start_idx: int = 1,
    commentary_only_mode: bool = False,
    context_utts: list[dict[str, Any]] | None = None,
    context_note: str = '',
) -> tuple[str, dict[int, dict[str, Any]]]:
    """Numbered prompt lines for `utts`.

    `context_utts` (the end of the previous chunk) are shown unnumbered and marked read-only, so they can explain the
    lines that follow but can never be cited. A line that continues a hard cut (same audio chunk, <=100 ms, previous
    line cut off mid-clause) is marked as the rest of the previous line.
    """
    tz = dt.timezone(dt.timedelta(minutes=tz_offset_min))
    spk_dir = bundle.get('speaker_directory') or {}
    idx_map: dict[int, dict[str, Any]] = {}
    lines: list[str] = []

    hotwords = bundle.get('hotwords') or {}
    replace_rules = hotwords.get('replace_rules') or []
    bias_terms = hotwords.get('bias_terms') or []

    def _apply_hotword_rules(raw_txt: str) -> str:
        t = raw_txt
        for rule in replace_rules:
            surf = str(rule.get('surface') or '')
            canon = str(rule.get('canonical') or '')
            if surf and canon:
                t = t.replace(surf, canon)
        return t

    if commentary_only_mode:
        comm_spans = (bundle.get('meta') or {}).get('commentary_spans') or []
        utt_by_id = {str(u['utterance_id']): u for u in (bundle.get('utterances') or [])}
        num = 1
        for sp in comm_spans:
            anchor = sp.get('media_anchor') or {}
            ctx_ids = anchor.get('context_utterance_ids') or []
            for cid in ctx_ids:
                cu = utt_by_id.get(str(cid))
                if cu:
                    t_str = dt.datetime.fromtimestamp(int(cu['start_ms']) / 1000.0, tz=tz).strftime('%H:%M:%S')
                    lines.append(
                        f'[媒体背景，禁止从中抽待办] [{t_str}] {_apply_hotword_rules(cu.get("text_clean", ""))}'
                    )
            for uid in sp.get('commentary_utterance_ids') or []:
                u = utt_by_id.get(str(uid))
                if not u:
                    continue
                idx_map[num] = u
                t_str = dt.datetime.fromtimestamp(int(u['start_ms']) / 1000.0, tz=tz).strftime('%H:%M:%S')
                lines.append(f'[{num}] [{t_str} 我(批注)] {_apply_hotword_rules(u.get("text_clean", ""))}')
                num += 1
        if bias_terms and lines:
            lines.insert(0, '常用专名词表：' + '、'.join(str(x) for x in bias_terms[:20]))
        return '\n'.join(lines), idx_map

    if bias_terms:
        lines.append('常用专名词表：' + '、'.join(str(x) for x in bias_terms[:20]))

    def _label(u: dict[str, Any]) -> str:
        t_str = dt.datetime.fromtimestamp(int(u['start_ms']) / 1000.0, tz=tz).strftime('%H:%M:%S')
        ref = str(u.get('effective_speaker_ref') or u.get('speaker_ref') or 'spk:unknown')
        disp = str((spk_dir.get(ref) or {}).get('display_name') or ref)
        if ref == 'spk:unknown':
            disp = '说话人待定'
        elif u.get('speaker_interpolated'):
            disp = f'疑似:{disp}'
        return f'{t_str} {disp} ({ref})'

    if context_note:
        lines.append(f'[语境提示，仅供参考] {context_note}')
    prev: dict[str, Any] | None = None
    for u in context_utts or []:
        lines.append(f'[前文·仅参考，禁止引用与抽取] [{_label(u)}] {_apply_hotword_rules(u.get("text_clean", ""))}')
        prev = u
    for k, u in enumerate(utts):
        num = start_idx + k
        idx_map[num] = u
        cont = '(接上句) ' if prev is not None and is_hard_cut_pair(prev, u) else ''
        lines.append(f'[{num}] [{_label(u)}] {cont}{_apply_hotword_rules(u.get("text_clean", ""))}')
        prev = u
    return '\n'.join(lines), idx_map


# The model copies the prompt's window label into titles ("子窗#1/1会议摘要")
_WINDOW_LABEL_RE = re.compile(r'^子窗\s*#?\s*\d*(?:\s*/\s*\d+)?[ab]?[\s:：·-]*')
# A title of nothing but these words does not say what the scene was about
_EMPTY_TITLE_RE = re.compile(
    r'(?:会议|通话|对话|讨论|沟通|口述|备忘录?|录音|片段|碎片化?|结构化|简短|短|内容|记录|摘要|抽取|总结|场景|子窗|未命名|'
    r'solo_memo|meeting|call|in_person_chat|media_consumption|mixed_uncertain|[\s/、·的与和])+'
)
_TITLE_FROM_TOPICS_CHARS = 30


def _named_title(title: Any) -> str:
    """`title` without the window label, or '' when it names no subject."""
    text = _WINDOW_LABEL_RE.sub('', str(title or '').strip())
    return '' if _EMPTY_TITLE_RE.fullmatch(text) else text


def scene_title(payload: dict[str, Any]) -> str:
    """Title of an L2 payload, or its topics when the title names no subject."""
    named = _named_title(payload.get('title'))
    if named:
        return named
    for topic in filter(None, map(_named_title, payload.get('topics') or [])):
        longer = f'{named}、{topic}' if named else topic
        if named and len(longer) > _TITLE_FROM_TOPICS_CHARS:
            break
        named = longer
    return named or _WINDOW_LABEL_RE.sub('', str(payload.get('title') or '').strip())


def _pick_merged_title(partials: list[dict[str, Any]]) -> str:
    titles = [t for p in partials if (t := str(p.get('title') or '').strip())]
    return next(filter(None, map(_named_title, titles)), titles[0] if titles else '')


def _merge_subwindow_raw(partials: list[dict[str, Any]]) -> dict[str, Any]:
    if len(partials) == 1:
        return partials[0]
    merged: dict[str, Any] = {
        'title': _pick_merged_title(partials),
        'topics': [],
        'summary_bullets': [],
        'participants': [],
        'decisions': [],
        'commitments': [],
        'action_items': [],
        'open_questions': [],
        'entities': [],
        'takeaways': [],
        'concepts': [],
    }
    seen_topics: set[str] = set()
    seen_parts: dict[str, dict] = {}
    seen_ent: dict[str, dict] = {}
    seen_cp: set[str] = set()

    def _add_unique(field: str, item: Any, text_key: str, group_key: str | None = None) -> None:
        """Append `item` unless an earlier one says the same thing in other words; then merge its evidence."""
        if not isinstance(item, dict):
            return
        txt = str(item.get(text_key) or '')
        if not _STRIP_PUNCT_RE.sub('', txt):
            return
        for prev in merged[field]:
            if group_key is not None and str(prev.get(group_key) or '') != str(item.get(group_key) or ''):
                continue
            if texts_near_duplicate(str(prev.get(text_key) or ''), txt):
                prev['evidence_indices'] = list(dict.fromkeys(
                    (prev.get('evidence_indices') or []) + (item.get('evidence_indices') or [])
                ))
                grade = str(item.get('confidence_grade'))
                if _GRADE_RANK.get(grade, 0) > _GRADE_RANK.get(str(prev.get('confidence_grade')), 0):
                    prev['confidence_grade'] = grade
                return
        merged[field].append(dict(item))

    for p in partials:
        for t in p.get('topics') or []:
            if t not in seen_topics and len(merged['topics']) < 5:
                seen_topics.add(t)
                merged['topics'].append(t)
        for b in p.get('summary_bullets') or []:
            _add_unique('summary_bullets', b, 'text')
        for pt in p.get('participants') or []:
            ref = pt.get('speaker_ref') or pt.get('display_name') or ''
            if ref not in seen_parts:
                seen_parts[ref] = pt
        for d in p.get('decisions') or []:
            _add_unique('decisions', d, 'statement')
        for c in p.get('commitments') or []:
            _add_unique('commitments', c, 'what', group_key='promisor')
        for a in p.get('action_items') or []:
            _add_unique('action_items', a, 'title')
        for q in p.get('open_questions') or []:
            _add_unique('open_questions', q, 'question')
        for e in p.get('entities') or []:
            cname = str(e.get('canonical_name') or '').strip()
            if not cname:
                continue
            if cname not in seen_ent:
                seen_ent[cname] = dict(e)
            else:
                prev = seen_ent[cname]
                prev['evidence_indices'] = list(dict.fromkeys(
                    (prev.get('evidence_indices') or []) + (e.get('evidence_indices') or [])
                ))
        for tk in p.get('takeaways') or []:
            _add_unique('takeaways', tk, 'text')
        for cp in p.get('concepts') or []:
            term = str(cp.get('term') or '').strip()
            if term and term not in seen_cp:
                seen_cp.add(term)
                merged['concepts'].append(cp)

    merged['participants'] = list(seen_parts.values())
    merged['entities'] = list(seen_ent.values())
    return merged


# ---------------------------------------------------------------------------
# Fast-Path Builders & Governance / L3 Handoff
# ---------------------------------------------------------------------------


def _has_unredacted_quotes(items_present: dict[str, Any]) -> bool:
    for val in items_present.values():
        if not isinstance(val, list):
            continue
        for item in val:
            if not isinstance(item, dict):
                continue
            for ref in item.get('evidence_refs') or []:
                if isinstance(ref, dict) and ref.get('quote_exact') is not None:
                    return True
    return False


def _build_l3_handoff(bundle: dict[str, Any], extraction_status: str, items_present: dict[str, Any]) -> dict[str, Any]:
    gov = bundle.get('governance') or {}
    consent = gov.get('consent') or {}
    notice = str(consent.get('notice_status') or 'unknown')
    ctx = str(consent.get('capture_context') or 'personal_local')
    privacy_class = str(gov.get('privacy_class') or 'L2_private_structured')
    blocked: list[str] = []
    if extraction_status not in ('ok', 'commentary_only'):
        blocked.append(f'status_{extraction_status}')
    if notice not in ('not_required_solo', 'disclosed_verbal', 'disclosed_system', 'explicit_consent'):
        blocked.append(f'consent_{notice}')
    if ctx == 'regulated_restricted':
        blocked.append('regulated_restricted')
    if gov.get('local_private_lock'):
        blocked.append('local_private_lock')
    if privacy_class != 'L2_shareable_derivative' or _has_unredacted_quotes(items_present):
        blocked.append('contains_unredacted_quotes')
    exportable = len(blocked) == 0
    deriv_hash = _sha256_prefixed(items_present) if exportable else None
    return {
        'exportable': exportable,
        'blocked_reasons': blocked,
        'derivative_ready': exportable,
        'derivative_hash': deriv_hash,
    }


def _fastpath_title(bundle: dict[str, Any], default_title: str) -> str:
    meta = bundle.get('meta') or {}
    mm = meta.get('media_meta') or {}
    hint = mm.get('source_hint') or {}
    wt = str(hint.get('window_title') or '').strip()
    if wt:
        plat = str(hint.get('platform') or '').strip()
        prefix = f'{plat} · ' if plat and plat.lower() not in wt.lower() else ''
        return f'{prefix}{wt}'[:32]
    for u in bundle.get('utterances') or []:
        if not u.get('probable_echo') and u.get('track_role') != 'secondary':
            tx = str(u.get('text_clean') or '').strip()
            if tx:
                return tx[:32]
    return default_title


def _base_extraction(
    bundle: dict[str, Any],
    *,
    l2_cache_key: str,
    extraction_mode: str,
    extraction_status: str,
    model_id: str,
    backend_tag: str,
    prompt_ver: str,
    elapsed_ms: int,
    token_in: int,
    token_out: int,
    now_ms: int,
    title: str,
    topics: list[str],
) -> dict[str, Any]:
    return {
        'schema_version': 'l2.v1',
        'scene_id': str(bundle['scene_id']),
        'l2_cache_key': l2_cache_key,
        'extraction_mode': extraction_mode,
        'extraction_status': extraction_status,
        'generated_at_ms': now_ms,
        'provenance': {
            'model_id': model_id,
            'backend_tag': backend_tag,
            'prompt_version': prompt_ver,
            'policy_version': POLICY_VERSION,
            'elapsed_ms': elapsed_ms,
            'token_in': token_in,
            'token_out': token_out,
        },
        'title': title[:64],
        'topics': list(topics[:5]),
        'summary_bullets': [],
        'participants': [],
        'decisions': [],
        'commitments': [],
        'action_items': [],
        'open_questions': [],
        'commentary_notes': [],
        'media_notes': None,
        'entities': [],
        'governance': bundle.get('governance') or {
            'policy_profile': 'personal',
            'privacy_class': 'L2_private_structured',
            'consent': {'notice_status': 'unknown', 'capture_context': 'personal_local', 'updated_at_ms': now_ms},
            'retention': {'policy_id': 'personal_default', 'tombstone_state': 'active'},
        },
        'l3_handoff': {'exportable': False, 'blocked_reasons': [], 'derivative_ready': False, 'derivative_hash': None},
    }


# ---------------------------------------------------------------------------
# Main L2 Extraction Function
# ---------------------------------------------------------------------------


def extract_scene_l2(
    bundle: dict[str, Any],
    *,
    llm_client: Any = None,
    extraction_mode: str = 'default',
    tz_offset_min: int = 480,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Run deterministic/LLM L2 extraction for one L1ToL2Bundle."""
    ts_now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    st = str(bundle.get('scene_type') or 'mixed_uncertain')
    gov = bundle.get('governance') or {}
    notice = str((gov.get('consent') or {}).get('notice_status') or 'unknown')

    # Auto-route commentary media on default mode
    if st == 'media_consumption' and extraction_mode == 'default' and bundle.get('has_user_commentary'):
        extraction_mode = 'commentary_only'

    model_id = str(getattr(llm_client, 'model_tag', None) or getattr(llm_client, 'model', None) or 'inkling-2-mini')
    backend_tag = str(getattr(llm_client, 'backend_tag', None) or 'llama.cpp-win-cuda')

    # 1. Zero-LLM Governance / Noise / Media fast paths
    if notice == 'declined_must_purge':
        ck = compute_l2_cache_key(
            bundle, extraction_mode=extraction_mode, model_id='rule_fastpath', backend_tag='cpu',
            prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
        )
        out = _base_extraction(
            bundle, l2_cache_key=ck, extraction_mode=extraction_mode, extraction_status='skipped_policy',
            model_id='rule_fastpath', backend_tag='cpu', prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
            elapsed_ms=0, token_in=0, token_out=0, now_ms=ts_now, title='合规跳过记录', topics=[],
        )
        out['l3_handoff'] = _build_l3_handoff(bundle, 'skipped_policy', {})
        return out

    if st == 'ambient_noise' and extraction_mode == 'default':
        ck = compute_l2_cache_key(
            bundle, extraction_mode='default', model_id='rule_fastpath', backend_tag='cpu',
            prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
        )
        out = _base_extraction(
            bundle, l2_cache_key=ck, extraction_mode='default', extraction_status='skipped_noise',
            model_id='rule_fastpath', backend_tag='cpu', prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
            elapsed_ms=0, token_in=0, token_out=0, now_ms=ts_now, title='环境音/短碎语', topics=[],
        )
        out['l3_handoff'] = _build_l3_handoff(bundle, 'skipped_noise', {})
        return out

    if is_trivial_fragment_bundle(bundle, extraction_mode=extraction_mode):
        ck = compute_l2_cache_key(
            bundle, extraction_mode='default', model_id='rule_fastpath', backend_tag='cpu',
            prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
        )
        out = _base_extraction(
            bundle, l2_cache_key=ck, extraction_mode='default', extraction_status='skipped_noise',
            model_id='rule_fastpath', backend_tag='cpu', prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
            elapsed_ms=0, token_in=0, token_out=0, now_ms=ts_now, title='简短片语/口语碎片', topics=[],
        )
        out['l3_handoff'] = _build_l3_handoff(bundle, 'skipped_noise', {})
        return out

    if st == 'media_consumption' and extraction_mode == 'default':
        subtype = str(bundle.get('media_subtype') or 'unknown_media')
        ck = compute_l2_cache_key(
            bundle, extraction_mode='default', model_id='rule_fastpath', backend_tag='cpu',
            prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
        )
        if subtype == 'entertainment':
            out = _base_extraction(
                bundle, l2_cache_key=ck, extraction_mode='default', extraction_status='skipped_media_noise',
                model_id='rule_fastpath', backend_tag='cpu', prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
                elapsed_ms=0, token_in=0, token_out=0, now_ms=ts_now,
                title=_fastpath_title(bundle, '影视/音乐播放'), topics=['娱乐媒体'],
            )
            out['l3_handoff'] = _build_l3_handoff(bundle, 'skipped_media_noise', {})
            return out
        out = _base_extraction(
            bundle, l2_cache_key=ck, extraction_mode='default', extraction_status='minimal_media',
            model_id='rule_fastpath', backend_tag='cpu', prompt_ver=PROMPT_VERSIONS['rule_fastpath'],
            elapsed_ms=0, token_in=0, token_out=0, now_ms=ts_now,
            title=_fastpath_title(bundle, '音视频学习/收听'), topics=['媒体学习'],
        )
        out['l3_handoff'] = _build_l3_handoff(bundle, 'minimal_media', {})
        return out

    if llm_client is None:
        raise LLMRequestError('LLM client required for non-fastpath L2 extraction')

    prompt_key = extraction_mode if extraction_mode in ('commentary_only', 'media_notes_on_demand') else st
    prompt_ver = PROMPT_VERSIONS.get(prompt_key, PROMPT_VERSIONS['meeting'])
    ck = compute_l2_cache_key(
        bundle, extraction_mode=extraction_mode, model_id=model_id,
        backend_tag=backend_tag, prompt_ver=prompt_ver,
    )

    _CONCISE_GUIDANCE = (
        ' 请输出紧凑单行JSON（严禁多余空格和缩进换行），思考过程极简，严格控制输出长度：'
        'summary_bullets 2–5条、open_questions 最多4条、entities 最多6个、participants 仅列主要发言人（最多5个）。'
    )
    _MODALITY_GUIDANCE = (
        ' 每条 decisions/commitments/action_items/open_questions/entities 都要标注 modality：'
        'binding_decision=明确拍板、确认或答应要做；exploratory_question=真正待回答的问题；'
        'hypothetical_example=口语举例或假设推演（"比如说……"、"假设……"、"打个比方"）；opinion=个人看法或感受；'
        'third_party_reference=转述外部案例、别人公司的做法。'
        '举例、假设、反问、转述严禁抽为 decisions、commitments、action_items 或 open_questions，'
        '也不得据此产出 project 实体；拿不准时宁可只写进 summary_bullets。'
        '标 "(接上句)" 的行是上一行被 ASR 切断的后半句，两行合起来是同一句话、通常是同一个人说的。'
        '标 [前文·仅参考] 的行和 [语境提示] 只用来理解上下文，不要从中抽取，也不要引用其编号。'
    )
    if extraction_mode == 'commentary_only':
        schema_name, schema = 'l2_commentary', _COMMENTARY_SCHEMA
        sys_prompt = (
            '你是中文学习批注抽取引擎。只能从带编号 [N] 的用户口述批注中抽取想法和个人待办；'
            '标记为 [媒体背景] 的句子仅供理解上下文指代，严禁从中抽取任何待办或承诺！严格按 JSON Schema 输出。'
            + _CONCISE_GUIDANCE + _MODALITY_GUIDANCE
        )
    elif extraction_mode == 'media_notes_on_demand':
        schema_name, schema = 'l2_media_notes', _MEDIA_NOTES_SCHEMA
        sys_prompt = (
            '你是中文课程/播客学习要点抽取引擎。提炼核心观点 takeaways 与关键概念 concepts；'
            '只依据给定行号 [N] 填写 evidence_indices，严禁编造。严格按 JSON Schema 输出。'
            + _CONCISE_GUIDANCE
        )
    elif st == 'solo_memo':
        schema_name, schema = 'l2_solo_memo', _SOLO_SCHEMA
        sys_prompt = (
            '你是中文个人口述备忘抽取引擎。单条口述可能包含多个独立主题，请分别抽取 summary_bullets 与 action_items，'
            '只能引用给定短行号 [N] 作为 evidence_indices。严格按 JSON Schema 输出。'
            + _CONCISE_GUIDANCE + _MODALITY_GUIDANCE
        )
    else:
        schema_name, schema = 'l2_work_scene', _WORK_SCHEMA
        sys_prompt = (
            '你是精准的中文办公会议/通话结构化抽取引擎。必须针对本子窗核心讨论产出 2–5 条摘要要点(summary_bullets)，'
            '并严格区分决定(decisions)、双向承诺(commitments)、待办(action_items)、未决问题(open_questions)和实体(entities)。'
            '每条的 evidence_indices 只能填写给定短行号 [N]，严禁编造时间戳或原文。严格按 JSON Schema 输出。'
            + _CONCISE_GUIDANCE + _MODALITY_GUIDANCE
        )

    # 3. Map-Reduce over sub_windows (or single commentary pass)
    all_utts = list(bundle.get('utterances') or [])
    eff_utts = [u for u in all_utts if not u.get('probable_echo') and u.get('track_role') != 'secondary']
    if not eff_utts and extraction_mode != 'commentary_only':
        eff_utts = all_utts

    global_idx_map: dict[int, dict[str, Any]] = {}
    partials: list[dict[str, Any]] = []
    total_elapsed = 0
    total_in = 0
    total_out = 0

    if extraction_mode == 'commentary_only':
        prompt_text, idx_map = _format_lines_prompt(eff_utts, bundle, tz_offset_min, commentary_only_mode=True)
        global_idx_map.update(idx_map)
        if not idx_map:
            out = _base_extraction(
                bundle, l2_cache_key=ck, extraction_mode='commentary_only', extraction_status='commentary_only',
                model_id=model_id, backend_tag=backend_tag, prompt_ver=prompt_ver,
                elapsed_ms=0, token_in=0, token_out=0, now_ms=ts_now,
                title=_fastpath_title(bundle, '媒体收听与批注'), topics=['媒体批注'],
            )
            out['l3_handoff'] = _build_l3_handoff(bundle, 'commentary_only', {})
            return out
        res = llm_client.extract_json(
            system_prompt=sys_prompt,
            user_prompt=f'场景类型: {st}\n内容:\n{prompt_text}',
            schema_name=schema_name,
            json_schema=schema,
            max_tokens=8192,
            temperature=0.1,
        )
        partials.append(res['data'])
        total_elapsed += int(res.get('elapsed_ms') or 0)
        usage = res.get('usage') or {}
        total_in += int(usage.get('prompt_tokens') or 0)
        total_out += int(usage.get('completion_tokens') or 0)
    else:
        sub_wins = bundle.get('sub_windows') or [{
            'win_idx': 0, 'start_ms': bundle['start_ms'], 'end_ms': bundle['end_ms'],
            'utt_idx_range': [1, len(eff_utts)],
        }]
        # Subdivide oversized windows (e.g. 200-1500 utterance meetings) into bounded chunks
        # so Inkling-2-Mini stays comfortably within max_tokens and timeout bounds.
        max_chunk_utts = 140
        max_chunk_chars = 4200
        total_est_chars = sum(len(str(u.get('text_clean') or u.get('text_raw') or '')) + 24 for u in eff_utts)
        dedup_overlap = len(eff_utts) > max_chunk_utts or (len(sub_wins) > 1 and total_est_chars > max_chunk_chars)
        covered_hi = 0
        chunks: list[tuple[int, list[dict[str, Any]]]] = []
        for sw in sub_wins:
            lo_1, hi_1 = sw.get('utt_idx_range') or [1, len(eff_utts)]
            eff_lo_1 = max(int(lo_1), covered_hi + 1) if dedup_overlap else int(lo_1)
            eff_hi_1 = int(hi_1)
            if eff_hi_1 < eff_lo_1:
                continue
            lo_0 = max(0, eff_lo_1 - 1)
            hi_0 = min(len(eff_utts), eff_hi_1)
            slice_utts = eff_utts[lo_0:hi_0] if hi_0 >= lo_0 and (len(sub_wins) > 1 or dedup_overlap) else eff_utts
            if not slice_utts:
                continue
            covered_hi = max(covered_hi, hi_0)
            base_start = lo_0 + 1 if (len(sub_wins) > 1 or dedup_overlap) else 1
            cur_batch: list[dict[str, Any]] = []
            cur_chars = 0
            cur_start = base_start
            for offset, u in enumerate(slice_utts):
                u_len = len(str(u.get('text_clean') or u.get('text_raw') or '')) + 24
                full = len(cur_batch) >= max_chunk_utts or cur_chars + u_len > max_chunk_chars
                # Never cut between the halves of an ASR hard cut (a few lines of slack)
                if full and cur_batch and is_hard_cut_pair(cur_batch[-1], u) and len(cur_batch) < max_chunk_utts + 4:
                    full = False
                if cur_batch and full:
                    chunks.append((cur_start, cur_batch))
                    cur_batch = []
                    cur_chars = 0
                    cur_start = base_start + offset
                cur_batch.append(u)
                cur_chars += u_len
            if cur_batch:
                chunks.append((cur_start, cur_batch))

        total_chunks = len(chunks)
        chunk_max_tokens = 5120 if total_chunks > 1 else 6144
        failed_chunks = 0

        def _normalize_chunk_partial(
            raw_data: dict[str, Any],
            start_num: int,
            chunk_utts: list[dict[str, Any]],
            win_map: dict[int, dict[str, Any]],
        ) -> dict[str, Any]:
            """Repair 1-based local index slips and guarantee >=1 grounded summary_bullet per substantive chunk."""
            data = dict(raw_data or {})
            n_u = len(chunk_utts)
            valid_keys = set(win_map.keys())

            def _fix_indices(raw_indices: Any) -> list[int]:
                if not isinstance(raw_indices, list):
                    return []
                ints = [x for x in raw_indices if isinstance(x, int) and not isinstance(x, bool)]
                in_win = [x for x in ints if x in valid_keys]
                if in_win:
                    return in_win
                # Salvage LLM returning 1-based local line numbers instead of global [start_num..]
                if start_num > 1 and ints and all(1 <= x <= n_u for x in ints):
                    shifted = [start_num + x - 1 for x in ints if (start_num + x - 1) in valid_keys]
                    if shifted:
                        return shifted
                return []

            for field in (
                'summary_bullets', 'decisions', 'commitments', 'action_items',
                'open_questions', 'entities', 'takeaways',
            ):
                items = data.get(field)
                if not isinstance(items, list):
                    continue
                fixed_items = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    it_copy = dict(item)
                    if 'evidence_indices' in it_copy:
                        it_copy['evidence_indices'] = _fix_indices(it_copy.get('evidence_indices'))
                    fixed_items.append(it_copy)
                data[field] = fixed_items

            # Ensure every substantive chunk contributes at least 1 grounded summary bullet
            if extraction_mode == 'default' and st != 'ambient_noise':
                valid_bullets = [
                    b for b in (data.get('summary_bullets') or [])
                    if str(b.get('text') or '').strip() and (b.get('evidence_indices') or [])
                ]
                eff_chunk_chars = sum(
                    len(_STRIP_PUNCT_RE.sub('', str(u.get('text_clean') or u.get('text_raw') or '')))
                    for u in chunk_utts
                )
                if not valid_bullets and n_u >= 6 and eff_chunk_chars >= 60:
                    synth: list[dict[str, Any]] = []
                    seen_synth: set[str] = set()
                    for field, text_key in (
                        ('decisions', 'statement'),
                        ('action_items', 'title'),
                        ('commitments', 'what'),
                        ('open_questions', 'question'),
                    ):
                        for item in data.get(field) or []:
                            txt = str(item.get(text_key) or '').strip()
                            ev = item.get('evidence_indices') or []
                            k = re.sub(r'\s+', '', txt)[:20]
                            if txt and ev and k not in seen_synth:
                                seen_synth.add(k)
                                synth.append({'text': txt[:140], 'evidence_indices': ev[:3]})
                                if len(synth) >= 2:
                                    break
                        if len(synth) >= 2:
                            break
                    if not synth:
                        # Last resort: anchor on the longest substantive utterance in this chunk
                        best_off, best_txt = max(
                            (
                                (idx_k, str(u.get('text_clean') or u.get('text_raw') or '').strip())
                                for idx_k, u in enumerate(chunk_utts)
                            ),
                            key=lambda p: len(_STRIP_PUNCT_RE.sub('', p[1])),
                        )
                        if best_txt:
                            synth.append({
                                'text': f'讨论内容：{best_txt[:100]}',
                                'evidence_indices': [start_num + best_off],
                            })
                    if synth:
                        data['summary_bullets'] = synth
            return data

        def _chunk_context(start_num: int) -> tuple[list[dict[str, Any]], str]:
            """Read-only tail of the lines before this chunk and a one-line note on the topic and any open example."""
            lo_0 = start_num - 1
            if lo_0 <= 0:
                return [], ''
            ctx = eff_utts[max(0, lo_0 - CONTEXT_OVERLAP_UTTS):lo_0]
            notes: list[str] = []
            prev = next((p for p in reversed(partials) if str(p.get('title') or '').strip()), None)
            if prev is not None:
                title = _named_title(prev['title'])[:40]
                topics = '、'.join(str(t) for t in (prev.get('topics') or [])[:3] if str(t).strip())
                if title or topics:
                    notes.append('上一子窗议题：' + (f'{title}（{topics}）' if title and topics else title or topics))
            tz = dt.timezone(dt.timedelta(minutes=tz_offset_min))
            for u in reversed(eff_utts[max(0, lo_0 - CONTEXT_HYPOTHESIS_LOOKBACK):lo_0]):
                txt = str(u.get('text_clean') or u.get('text_raw') or '')
                if _HYPOTHETICAL_RE.search(txt):
                    t_str = dt.datetime.fromtimestamp(int(u['start_ms']) / 1000.0, tz=tz).strftime('%H:%M:%S')
                    notes.append(
                        f'前文 {t_str} 有人用举例/假设开启推演（「{txt.strip()[:40]}」），本子窗开头可能仍在该假设里，'
                        '除非有人明确拍板，不要抽为决定或待办'
                    )
                    break
            return ctx, '；'.join(notes)

        def _run_subchunk(
            start_num: int, chunk_utts: list[dict[str, Any]], label: str, allow_split: bool = True
        ) -> bool:
            nonlocal total_elapsed, total_in, total_out
            ctx_utts, ctx_note = _chunk_context(start_num)
            prompt_text, win_map = _format_lines_prompt(
                chunk_utts, bundle, tz_offset_min, start_idx=start_num, context_utts=ctx_utts, context_note=ctx_note,
            )
            global_idx_map.update(win_map)
            window_line = f'子窗 #{label}\n' if total_chunks > 1 else ''
            try:
                res = llm_client.extract_json(
                    system_prompt=sys_prompt,
                    user_prompt=f'场景类型: {st}\n{window_line}对话:\n{prompt_text}',
                    schema_name=schema_name,
                    json_schema=schema,
                    max_tokens=chunk_max_tokens,
                    temperature=0.1,
                )
            except LLMRequestError:
                if allow_split and total_chunks > 1 and len(chunk_utts) >= 24 and not llm_client.is_breaker_open():
                    mid = len(chunk_utts) // 2
                    ok_a = _run_subchunk(start_num, chunk_utts[:mid], f'{label}a', allow_split=False)
                    ok_b = _run_subchunk(start_num + mid, chunk_utts[mid:], f'{label}b', allow_split=False)
                    if ok_a or ok_b:
                        return True
                if total_chunks == 1 or llm_client.is_breaker_open():
                    raise
                return False
            partials.append(_normalize_chunk_partial(res['data'], start_num, chunk_utts, win_map))
            total_elapsed += int(res.get('elapsed_ms') or 0)
            usage = res.get('usage') or {}
            total_in += int(usage.get('prompt_tokens') or 0)
            total_out += int(usage.get('completion_tokens') or 0)
            return True

        for chunk_idx, (start_num, chunk_utts) in enumerate(chunks, start=1):
            ok = _run_subchunk(start_num, chunk_utts, f'{chunk_idx}/{total_chunks}', allow_split=True)
            if not ok:
                failed_chunks += 1
                # Synthesize minimal grounded placeholder so timeline has no silent gap if partial failure is tolerated
                if len(chunk_utts) >= 6:
                    best_off, best_txt = max(
                        (
                            (idx_k, str(u.get('text_clean') or u.get('text_raw') or '').strip())
                            for idx_k, u in enumerate(chunk_utts)
                        ),
                        key=lambda p: len(_STRIP_PUNCT_RE.sub('', p[1])),
                    )
                    if best_txt:
                        partials.append({
                            'title': '',
                            'topics': [],
                            'summary_bullets': [{
                                'text': f'讨论片段（部分分片降级）：{best_txt[:90]}',
                                'evidence_indices': [start_num + best_off],
                            }],
                            'participants': [], 'decisions': [], 'commitments': [],
                            'action_items': [], 'open_questions': [], 'entities': [],
                        })
                if failed_chunks * 2 >= total_chunks:
                    raise LLMRequestError(f'L2 extraction failed on {failed_chunks}/{total_chunks} chunks')

    merged_raw = _merge_subwindow_raw(partials) if partials else {}

    # 4. Deterministic post-processing, EvidenceRef backfill & hard guards
    if extraction_mode == 'commentary_only':
        status = 'commentary_only'
    elif extraction_mode == 'media_notes_on_demand':
        status = 'media_notes_on_demand'
    elif bundle.get('lifecycle') == 'open':
        status = 'provisional'
    else:
        status = 'ok'

    out = _base_extraction(
        bundle,
        l2_cache_key=ck,
        extraction_mode=extraction_mode,
        extraction_status=status,
        model_id=model_id,
        backend_tag=backend_tag,
        prompt_ver=prompt_ver,
        elapsed_ms=total_elapsed,
        token_in=total_in,
        token_out=total_out,
        now_ms=ts_now,
        title=scene_title(merged_raw) or _fastpath_title(bundle, '未命名场景'),
        topics=[str(t).strip() for t in (merged_raw.get('topics') or []) if str(t).strip()],
    )

    scene_start_ms = int(bundle.get('start_ms') or 0)
    spk_dir = bundle.get('speaker_directory') or {}
    modality_filtered = 0  # items dropped as example, opinion or someone else's story

    if extraction_mode == 'media_notes_on_demand':
        meta = bundle.get('meta') or {}
        hint = (meta.get('media_meta') or {}).get('source_hint') or {}
        src_label = ' · '.join(x for x in (hint.get('platform'), hint.get('window_title')) if x) or out['title']
        takeaways = []
        for idx, tk in enumerate(merged_raw.get('takeaways') or [], start=1):
            refs, _ = _resolve_evidence(tk.get('evidence_indices'), global_idx_map)
            if not refs or not str(tk.get('text') or '').strip():
                continue
            takeaways.append({
                'takeaway_id': f'tk_{idx:02d}',
                'text': str(tk['text']).strip(),
                'evidence_refs': refs,
            })
        concepts = []
        for cp in merged_raw.get('concepts') or []:
            term = str(cp.get('term') or '').strip()
            if not term:
                continue
            concepts.append({
                'term': term,
                'brief': str(cp.get('brief') or '').strip(),
                'vocab_eligible': bool(cp.get('vocab_eligible', True))
                and st == 'media_consumption'
                and bundle.get('media_subtype') in ('educational', 'editorial', None),
            })
        out['media_notes'] = {
            'source_label': src_label,
            'takeaways': takeaways,
            'concepts': concepts,
            'references': [{'kind': 'video_url_or_title', 'label': src_label}] if src_label else [],
        }
        # Hard guard: zero decisions/commitments/action_items/open_questions on media_notes_on_demand
        out['l3_handoff'] = _build_l3_handoff(bundle, status, {})
        return out

    # Commentary-only mode (strictly requires user_commentary track_role on every item!)
    if extraction_mode == 'commentary_only':
        comm_spans = (bundle.get('meta') or {}).get('commentary_spans') or []
        anchor_by_uid: dict[str, int] = {}
        for sp in comm_spans:
            a_ms = int((sp.get('media_anchor') or {}).get('anchor_ms') or scene_start_ms)
            for uid in sp.get('commentary_utterance_ids') or []:
                anchor_by_uid[str(uid)] = a_ms

        for idx, cn in enumerate(merged_raw.get('commentary_notes') or [], start=1):
            refs, utts = _resolve_evidence(
                cn.get('evidence_indices'), global_idx_map, require_track_role='user_commentary'
            )
            if not refs or not str(cn.get('text') or '').strip():
                continue
            conf, tier = _calibrate_confidence(
                str(cn.get('confidence_grade') or 'medium'), utts, bundle, owner_ref='spk:self'
            )
            a_ms = anchor_by_uid.get(refs[0]['utterance_id'], max(0, refs[0]['start_ms'] - 12_000))
            out['commentary_notes'].append({
                'note_id': f'cn_{idx:02d}',
                'kind': str(cn.get('kind') or 'insight'),
                'text': str(cn['text']).strip(),
                'media_context_summary': str(cn.get('media_context_summary') or '').strip(),
                'media_anchor_ms': a_ms,
                'confidence': conf,
                'display_tier': tier,
                'review_state': 'unreviewed',
                'evidence_refs': refs,
            })

        for idx, act in enumerate(merged_raw.get('action_items') or [], start=1):
            refs, utts = _resolve_evidence(
                act.get('evidence_indices'), global_idx_map, require_track_role='user_commentary'
            )
            if not refs or not str(act.get('title') or '').strip():
                continue
            if _item_modality(act, utts) not in _BINDING_MODALITIES:
                modality_filtered += 1
                continue
            due_iso, due_prec = normalize_due_date(act.get('due_raw'), scene_start_ms, tz_offset_min)
            conf, tier = _calibrate_confidence(
                str(act.get('confidence_grade') or 'medium'), utts, bundle, owner_ref='spk:self'
            )
            out['action_items'].append({
                'item_id': f'act_{idx:02d}',
                'title': str(act['title']).strip(),
                'owner_ref': 'spk:self',
                'owner_name': str((spk_dir.get('spk:self') or {}).get('display_name') or '我'),
                'owner_is_self': True,
                'due_raw': act.get('due_raw'),
                'due_iso': due_iso,
                'due_precision': due_prec,
                'priority_hint': str(act.get('priority_hint') or 'normal'),
                'linked_commitment_id': None,
                'source_kind': 'media_user_commentary',
                'status': 'open',
                'confidence': conf,
                'display_tier': tier,
                'review_state': 'unreviewed',
                'evidence_refs': refs,
            })

        for idx, ent in enumerate(merged_raw.get('entities') or [], start=1):
            refs, _ = _resolve_evidence(
                ent.get('evidence_indices'), global_idx_map, require_track_role='user_commentary', max_refs=3
            )
            cname = str(ent.get('canonical_name') or '').strip()
            if not refs or not cname:
                continue
            out['entities'].append({
                'entity_id': f'ent_{idx:02d}',
                'kind': str(ent.get('kind') or 'term'),
                'canonical_name': cname,
                'surface_forms': list(dict.fromkeys([str(x) for x in (ent.get('surface_forms') or [cname]) if x])),
                'suspected_asr_variants': list(
                    dict.fromkeys([str(x) for x in (ent.get('suspected_asr_variants') or []) if x])
                ),
                'occurrence_count': len(refs),
                'vocab_eligible': True,
                'confidence': _GRADE_BASE.get(str(ent.get('confidence_grade') or 'medium'), 0.68),
                'evidence_refs': refs,
            })

        out['participants'] = [{
            'speaker_ref': 'spk:self',
            'display_name': str((spk_dir.get('spk:self') or {}).get('display_name') or '我'),
            'name_source': 'claimed',
            'is_self': True,
            'role_hint': '观看与批注者',
            'confidence': 0.92,
        }]
        out['provenance']['modality_filtered'] = modality_filtered
        out['l3_handoff'] = _build_l3_handoff(bundle, status, {
            'title': out['title'], 'commentary_notes': out['commentary_notes'], 'action_items': out['action_items'],
        })
        return out

    # Standard Work / Solo / Mixed L2 post-processing
    for idx, b in enumerate(merged_raw.get('summary_bullets') or [], start=1):
        refs, _ = _resolve_evidence(b.get('evidence_indices'), global_idx_map, max_refs=3)
        if not refs or not str(b.get('text') or '').strip():
            continue
        out['summary_bullets'].append({
            'bullet_id': f'bul_{idx:02d}',
            'text': str(b['text']).strip()[:160],
            'evidence_refs': refs,
        })

    # Participants (seeded from speaker_directory + enriched by LLM)
    llm_parts = {
        str(p.get('speaker_ref') or ''): p for p in (merged_raw.get('participants') or []) if p.get('speaker_ref')
    }
    for ref, info in spk_dir.items():
        if ref == 'spk:unknown':
            continue
        lp = llm_parts.get(ref) or {}
        out['participants'].append({
            'speaker_ref': ref,
            'display_name': str(info.get('display_name') or lp.get('display_name') or ref),
            'name_source': 'claimed' if ref == 'spk:self' else 'diarization_label',
            'is_self': bool(info.get('is_self') or ref == 'spk:self'),
            'role_hint': lp.get('role_hint'),
            'confidence': float(
                info.get('confidence') or _GRADE_BASE.get(str(lp.get('confidence_grade') or 'medium'), 0.7)
            ),
        })

    if st != 'solo_memo':
        for idx, dec in enumerate(merged_raw.get('decisions') or [], start=1):
            refs, utts = _resolve_evidence(dec.get('evidence_indices'), global_idx_map)
            if not refs or not str(dec.get('statement') or '').strip():
                continue
            modality = _item_modality(dec, utts)
            if modality not in _BINDING_MODALITIES:
                modality_filtered += 1
                continue
            conf, tier = _calibrate_confidence(
                str(dec.get('confidence_grade') or 'medium'), utts, bundle, unverified_factor=_UNVERIFIED_FACTOR_STRICT,
            )
            out['decisions'].append({
                'item_id': f'dec_{idx:02d}',
                'statement': str(dec['statement']).strip(),
                'rationale': dec.get('rationale'),
                'decided_by': list(dict.fromkeys(_person_ref(x, bundle) for x in (dec.get('decided_by') or []) if x)),
                'scope': dec.get('scope'),
                'modality': modality,
                'confidence': conf,
                'display_tier': tier,
                'review_state': 'unreviewed',
                'evidence_refs': refs,
            })

        for idx, cmt in enumerate(merged_raw.get('commitments') or [], start=1):
            refs, utts = _resolve_evidence(cmt.get('evidence_indices'), global_idx_map)
            if not refs or not str(cmt.get('what') or '').strip():
                continue
            modality = _item_modality(cmt, utts)
            if modality not in _BINDING_MODALITIES:
                modality_filtered += 1
                continue
            promisor, promisee, direction = _correct_commitment_direction(
                str(cmt.get('promisor') or refs[0]['speaker_ref']),
                cmt.get('promisee'),
                bundle,
            )
            due_iso, due_prec = normalize_due_date(cmt.get('due_raw'), scene_start_ms, tz_offset_min)
            conf, tier = _calibrate_confidence(
                str(cmt.get('confidence_grade') or 'medium'), utts, bundle, owner_ref=promisor
            )
            out['commitments'].append({
                'item_id': f'cmt_{idx:02d}',
                'promisor': promisor,
                'promisee': promisee,
                'direction': direction,
                'what': str(cmt['what']).strip(),
                'due_raw': cmt.get('due_raw'),
                'due_iso': due_iso,
                'due_precision': due_prec,
                'status': 'open',
                'modality': modality,
                'confidence': conf,
                'display_tier': tier,
                'review_state': 'unreviewed',
                'evidence_refs': refs,
            })

        for idx, qst in enumerate(merged_raw.get('open_questions') or [], start=1):
            refs, utts = _resolve_evidence(qst.get('evidence_indices'), global_idx_map)
            if not refs or not str(qst.get('question') or '').strip():
                continue
            modality = _item_modality(qst, utts)
            if modality not in _QUESTION_MODALITIES:
                modality_filtered += 1
                continue
            owner_ref = _person_ref(qst.get('owner_ref'), bundle) or None
            conf, tier = _calibrate_confidence(
                str(qst.get('confidence_grade') or 'medium'), utts, bundle, owner_ref=owner_ref,
                unverified_factor=_UNVERIFIED_FACTOR_STRICT,
            )
            out['open_questions'].append({
                'item_id': f'qst_{idx:02d}',
                'question': str(qst['question']).strip(),
                'owner_ref': owner_ref,
                'status': 'open',
                'modality': modality,
                'confidence': conf,
                'display_tier': tier,
                'review_state': 'unreviewed',
                'evidence_refs': refs,
            })

    for idx, act in enumerate(merged_raw.get('action_items') or [], start=1):
        refs, utts = _resolve_evidence(act.get('evidence_indices'), global_idx_map)
        if not refs or not str(act.get('title') or '').strip():
            continue
        modality = _item_modality(act, utts)
        if modality not in _BINDING_MODALITIES:
            modality_filtered += 1
            continue
        raw_owner = act.get('owner_ref') or ('spk:self' if st == 'solo_memo' else refs[0]['speaker_ref'])
        owner_ref = _person_ref(raw_owner, bundle)
        owner_is_self = owner_ref == 'spk:self'
        owner_name = str(act.get('owner_name') or (spk_dir.get(owner_ref) or {}).get('display_name') or owner_ref)
        due_iso, due_prec = normalize_due_date(act.get('due_raw'), scene_start_ms, tz_offset_min)
        conf, tier = _calibrate_confidence(
            str(act.get('confidence_grade') or 'medium'),
            utts,
            bundle,
            owner_ref=owner_ref,
            check_speaker_null=(st != 'solo_memo'),
        )
        out['action_items'].append({
            'item_id': f'act_{idx:02d}',
            'title': str(act['title']).strip(),
            'owner_ref': owner_ref,
            'owner_name': owner_name,
            'owner_is_self': owner_is_self,
            'due_raw': act.get('due_raw'),
            'due_iso': due_iso,
            'due_precision': due_prec,
            'priority_hint': str(act.get('priority_hint') or 'normal'),
            'linked_commitment_id': None,
            'status': 'open',
            'modality': modality,
            'confidence': conf,
            'display_tier': tier,
            'review_state': 'unreviewed',
            'evidence_refs': refs,
        })

    for idx, ent in enumerate(merged_raw.get('entities') or [], start=1):
        refs, utts = _resolve_evidence(ent.get('evidence_indices'), global_idx_map, max_refs=3)
        cname = str(ent.get('canonical_name') or '').strip()
        if not refs or not cname:
            continue
        modality = _item_modality(ent, utts)
        kind = str(ent.get('kind') or 'term')
        # A project named only inside an example, opinion or someone else's story is not one of ours
        ent_binding = modality in _QUESTION_MODALITIES
        if not ent_binding and kind == 'project':
            kind = 'term'
        out['entities'].append({
            'entity_id': f'ent_{idx:02d}',
            'kind': kind,
            'canonical_name': cname,
            'surface_forms': list(dict.fromkeys([str(x) for x in (ent.get('surface_forms') or [cname]) if x])),
            'suspected_asr_variants': list(
                dict.fromkeys([str(x) for x in (ent.get('suspected_asr_variants') or []) if x])
            ),
            'occurrence_count': len(refs),
            'modality': modality,
            'vocab_eligible': ent_binding,
            'confidence': _GRADE_BASE.get(str(ent.get('confidence_grade') or 'medium'), 0.68),
            'evidence_refs': refs,
        })

    out['provenance']['modality_filtered'] = modality_filtered
    out['l3_handoff'] = _build_l3_handoff(bundle, status, {
        'title': out['title'],
        'topics': out['topics'],
        'decisions': out['decisions'],
        'commitments': out['commitments'],
        'action_items': out['action_items'],
    })
    return out


# ---------------------------------------------------------------------------
# Vocab Candidates Anti-Pollution Filter (L2 -> vocabularyWords)
# ---------------------------------------------------------------------------


VOCAB_SINGLE_MIN_CONFIDENCE = 0.9  # a term heard once must be high-confidence to become a candidate


def is_valid_vocab_term(term: str) -> bool:
    """Whether `term` may enter the ASR hotword vocabulary at all.

    Numbers with a classifier ("18天整体工作标准", "8天表") are spoken quantities, not names.
    """
    s = (term or '').strip()
    if not s or _DIGITS_ONLY_RE.match(s) or _NUM_CLASSIFIER_RE.search(s):
        return False
    cjk_cnt = len(_CJK_RE.findall(s))
    if cjk_cnt > 0:
        return len(s) >= 2 and s not in _STOPWORDS_ZH
    if len(s) < 3 or s.lower() in _STOPWORDS_EN:
        return False
    return _EN_WORD_RE.match(s) is not None or len(s) >= 3


def extract_vocab_candidates(bundle: dict[str, Any], extraction: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract vocab candidates strictly honoring media anti-pollution rules."""
    status = str(extraction.get('extraction_status') or '')
    if status in ('skipped_noise', 'skipped_media_noise', 'minimal_media', 'skipped_policy', 'failed'):
        return []

    candidates: list[dict[str, Any]] = []
    seen_terms: set[str] = set()

    if status == 'media_notes_on_demand':
        if bundle.get('media_subtype') not in ('educational', 'editorial', None):
            return []
        mn = extraction.get('media_notes') or {}
        for cp in mn.get('concepts') or []:
            if not cp.get('vocab_eligible'):
                continue
            term = str(cp.get('term') or '').strip()
            if is_valid_vocab_term(term) and term not in seen_terms:
                seen_terms.add(term)
                candidates.append({
                    'canonical_term': term,
                    'kind': 'term',
                    'rule_mode': 'bias_only',
                    'surface_variant': '',
                    'occurrence_count': 1,
                })
        return candidates

    for ent in extraction.get('entities') or []:
        if ent.get('vocab_eligible') is False:
            continue
        occ = max(1, int(ent.get('occurrence_count') or 1))
        if occ < 2 and float(ent.get('confidence') or 0.0) < VOCAB_SINGLE_MIN_CONFIDENCE:
            continue
        term = str(ent.get('canonical_name') or '').strip()
        kind = str(ent.get('kind') or 'term')
        if kind not in ('person', 'project', 'org', 'term'):
            kind = 'term'
        if not is_valid_vocab_term(term) or term in seen_terms:
            continue
        seen_terms.add(term)
        candidates.append({
            'canonical_term': term,
            'kind': kind,
            'rule_mode': 'bias_only',
            'surface_variant': '',
            'occurrence_count': occ,
        })
    return candidates
