"""l3_engine.py — Bi-temporal L3 memory graph (memory_facts + memory_edges) distillation & query.

Maintains a zero-bloat SQLite bi-temporal graph:
- `valid_from_ms` / `valid_to_ms` (when truth held in the real world)
- `recorded_at_ms` (when distilled into ReEng)
- `superseded_by` + `memory_edges(edge_type='supersedes')` for versioned truth evolution
- Quote-free `evidence_json` (`quote_exact` never stored; only `{scene_id, utterance_id, start_ms, end_ms, quote_hash}`)
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from typing import Any

import reeng_fts as rfts
import reeng_query as rq

from . import schema as sem_schema
from . import semantic_db as sdb
from . import semantic_vec as svec
from .ulid import new_ulid

# v2: facts carry L2's item ids and speaker refs instead of positions and the names the model wrote. Facts of v1
# are corrected in place the next time their scene is distilled.
DISTILL_VERSION = 'l3.v2'

_ASPECT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('pricing', re.compile(r'(?i)(报价|价格|预算|折扣|费用|成本|单价|万元|rmb|usd|\d+[万千]?元|二档|一档|三档)')),
    (
        'schedule',
        re.compile(
            r'(?i)(排期|上线|发布|交付|截止|ddl|deadline|延期|推迟|提前|周[一二三四五六日天]|星期[一二三四五六日天]|礼拜[一二三四五六日天]|下周|本周|\d+月\d+日?|\d+号|\d+点|Q[1-4])'
        ),
    ),
    (
        'tech_choice',
        re.compile(
            r'(?i)(选型|架构|模型|数据库|框架|引擎|方案|ocr|asr|onnx|sqlite|postgres|redis|trt|cuda|cpu|gpu|llama|rapidocr|campplus|sensevoice)'
        ),
    ),
    ('owner', re.compile(r'(?i)(负责|接手|接管|对接|主导|跟进|owner|指派|移交)')),
    ('status', re.compile(r'(?i)(取消|暂停|终止|作废|弃用|关闭|完成|通过|冻结|批准|上线了)')),
)

_REVISION_CUE_RE = re.compile(
    r'(?i)(改为|改到|改用|改成|调整为|换成|变更|变更为|延期|推迟|延后|提前到|不再|取消|作废|弃用|撤销|替换|最新决定|推'
    r'翻|重新确定|instead|switch to|move to|postpone|cancel)'
)
_NEGATION_RE = re.compile(r'(?i)(不再|不采用|不做|取消|暂停|终止|作废|弃用|否决|拒绝|关闭|cancel|drop|disable|stop)')
_VALUE_TOKEN_RE = re.compile(
    r'(?i)(?:下?周[一二三四五六日天]|星期[一二三四五六日天]|礼拜[一二三四五六日天]|Q[1-4]|v\d+(?:\.\d+)*|'
    r'\d+(?:\.\d+)?(?:万?元|折|%|个?月|周|天|小时|点|号|日|MiB|GB|ms|s)?|一档|二档|三档|今天|明天|后天|月底|下月|本月)'
)
_STRIP_PUNCT_RE = re.compile(r'[\s\W_]+', re.UNICODE)
# Scopes an LLM fills in when an item has no real topic ("本次讨论"). Two unrelated items that both carry one are not
# in the same slot. Compared after `_strip_text`, so case and punctuation do not matter.
_GENERIC_SCOPE_RE = re.compile(
    r'^(?:(?:本次|这次|此次|当前|今天|今日)?(?:讨论|会议|沟通|交流|对话|聊天)(?:范围|内容|主题|事项|话题)?'
    r'|本次|当前|其他|其它|通用|日常|杂项|未知|无|暂无|未指定|'
    r'general|default|unknown|none|null|na|misc|other|others|meeting|discussion|'
    r'decided|promised|actiondue|hasopenquestion|note)$'
)
# Minimum character-bigram Jaccard for one fact to supersede another in the same slot. An explicit revision cue
# ("改到") or a changed value names what changed, so the rest may be reworded ("例会定在周一上午" -> "例会改到周二下午"
# is 0.077). A polarity flip or a plain restatement carries no such signal and must read as the same sentence.
_SLOT_MIN_SIM_SIGNALED = 0.06
_SLOT_MIN_SIM_UNSIGNALED = 0.18
_NOISE_FOR_KEY_RE = re.compile(
    r'(?i)(?:决定|确认|改为|改到|改用|改成|调整为|换成|变更为|延期|推迟|延后|提前到|最新决定|重新确定|'
    r'下?周[一二三四五六日天]|星期[一二三四五六日天]|礼拜[一二三四五六日天]|Q[1-4]|v\d+(?:\.\d+)*|'
    r'\d+(?:\.\d+)?(?:万?元|折|%|个?月|周|天|小时|点|号|日)?|今天|明天|后天|月底|下月|本月)'
)

_RELATION_SCHEMA = {
    'type': 'object',
    'additionalProperties': False,
    'properties': {
        'relation': {'type': 'string', 'enum': ['supersedes', 'reinforces', 'coexists']},
        'confidence': {'type': 'number'},
        'reason': {'type': 'string'},
    },
    'required': ['relation', 'confidence', 'reason'],
}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _strip_text(text: str) -> str:
    return _STRIP_PUNCT_RE.sub('', (text or '').lower())


def _char_bigrams(text: str) -> set[str]:
    s = _strip_text(text)
    if not s:
        return set()
    if len(s) == 1:
        return {s}
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _bigram_jaccard(a: str, b: str) -> float:
    ba, bb = _char_bigrams(a), _char_bigrams(b)
    if not ba or not bb:
        return 0.0
    union = len(ba | bb)
    return len(ba & bb) / union if union else 0.0


def _meaningful_scope(raw: str | None) -> str:
    """Normalized scope, or '' when it is a generic placeholder or under two characters."""
    s = _strip_text(str(raw or ''))
    return '' if len(s) < 2 or _GENERIC_SCOPE_RE.match(s) else s


def _fact_scope(fact: dict[str, Any]) -> str:
    meta = fact.get('meta') or {}
    raw = meta.get('scope')
    if not raw:
        raw = str(fact.get('predicate') or '').split(':', 1)[-1]
    return _meaningful_scope(raw)


def detect_fact_aspect(text: str) -> str:
    """Classify semantic slot aspect for bi-temporal conflict/supersession detection."""
    raw = str(text or '')
    for aspect, pat in _ASPECT_PATTERNS:
        if pat.search(raw):
            return aspect
    return 'general'


def _extract_value_tokens(text: str) -> tuple[str, ...]:
    raw = str(text or '')
    seen: list[str] = []
    for m in _VALUE_TOKEN_RE.finditer(raw):
        tok = m.group(0).strip().lower()
        if tok and tok not in seen:
            seen.append(tok)
    return tuple(seen)


def compute_fact_key(
    fact_type: str,
    subject_ref: str,
    scope_or_predicate: str | None,
    object_value: str,
) -> str:
    """Compute canonical bi-temporal slot key so evolving versions collide cleanly.

    A meaningful scope with a specific aspect anchors the slot (`decision:spk:self:上线排期:schedule`). Otherwise the
    key ends in a hash of the scope or, for a generic scope, of the statement without volatile numbers and dates,
    so two short topics such as 「寒暄」 and 「咖啡」 never share a key.
    """
    ft = str(fact_type or 'decision').strip().lower()
    subj = str(subject_ref or 'global').strip().lower()
    scope_norm = _meaningful_scope(scope_or_predicate)
    aspect = detect_fact_aspect(f'{scope_or_predicate or ""} {object_value}')

    if scope_norm:
        if aspect != 'general':
            return f'{ft}:{subj}:{scope_norm[:24]}:{aspect}'
        stem = scope_norm[:24]
    else:
        cleaned = _NOISE_FOR_KEY_RE.sub('', str(object_value or ''))
        stem = _strip_text(cleaned)[:16] or _strip_text(str(object_value or ''))[:16] or 'slot'

    digest_src = f'{ft}|{subj}|{aspect}|{stem}'
    return f'{ft}:{subj}:{aspect}:{hashlib.sha1(digest_src.encode("utf-8")).hexdigest()[:10]}'


def classify_fact_relation(
    old_fact: dict[str, Any],
    new_fact: dict[str, Any],
    *,
    llm_client: Any = None,
) -> tuple[str, float, str]:
    """Classify relation between an active fact and a newer incoming fact.

    Returns `(relation, confidence, reason)` where relation is one of:
    `'reinforces'`, `'supersedes'`, `'resolves'`, `'coexists'`.
    """
    old_type = str(old_fact.get('fact_type') or '')
    new_type = str(new_fact.get('fact_type') or '')
    old_obj = str(old_fact.get('object_value') or '').strip()
    new_obj = str(new_fact.get('object_value') or '').strip()
    old_subj = str(old_fact.get('subject_ref') or '').strip().lower()
    new_subj = str(new_fact.get('subject_ref') or '').strip().lower()
    old_key = str(old_fact.get('fact_key') or '')
    new_key = str(new_fact.get('fact_key') or '')

    sim = _bigram_jaccard(old_obj, new_obj)
    # Generic scopes ("本次讨论") are blanked, so they never put two facts in one slot
    old_scope = _fact_scope(old_fact)
    new_scope = _fact_scope(new_fact)
    same_scope = bool(
        old_scope and new_scope and (old_scope == new_scope or old_scope in new_scope or new_scope in old_scope)
    )

    # Cross-type: decision resolving an active open_question
    if old_type == 'open_question' and new_type == 'decision':
        if same_scope or sim >= 0.25:
            return 'resolves', round(max(0.72, min(0.95, 0.65 + sim * 0.4)), 3), 'decision_resolves_open_question'
        return 'coexists', 0.0, 'unrelated_question'

    if old_type != new_type:
        return 'coexists', 0.0, 'different_fact_type'

    old_asp = detect_fact_aspect(f'{old_fact.get("predicate", "")} {old_obj}')
    new_asp = detect_fact_aspect(f'{new_fact.get("predicate", "")} {new_obj}')
    same_key = bool(old_key and new_key and old_key == new_key)
    same_subj = (old_subj == new_subj) or ('global' in (old_subj, new_subj))
    compatible_slot = (
        same_key or (same_scope and old_asp == new_asp) or (same_subj and old_asp == new_asp and old_asp != 'general')
    )

    if not compatible_slot and sim < 0.28:
        return 'coexists', 0.0, 'disjoint_slot'

    old_vals = _extract_value_tokens(old_obj)
    new_vals = _extract_value_tokens(new_obj)
    old_neg = bool(_NEGATION_RE.search(old_obj))
    new_neg = bool(_NEGATION_RE.search(new_obj))
    has_rev_cue = bool(_REVISION_CUE_RE.search(new_obj))
    vals_differ = bool(old_vals and new_vals and set(old_vals) != set(new_vals))
    polarity_flipped = old_neg != new_neg

    # Check exact or near-identical reinforcement first
    if _strip_text(old_obj) == _strip_text(new_obj) or (
        sim >= 0.80 and not vals_differ and not polarity_flipped and not has_rev_cue
    ):
        return 'reinforces', round(max(0.82, sim), 3), 'same_truth_reinforced'

    # Deterministic supersession. A shared slot alone never suffices: the two statements must overlap in text,
    # so an unrelated sentence that happens to share a key or scope (sim=0) coexists instead.
    same_slot = same_key or same_scope
    if polarity_flipped and sim >= _SLOT_MIN_SIM_UNSIGNALED:
        return 'supersedes', 0.92, 'polarity_flipped'
    if has_rev_cue and ((same_slot and sim >= _SLOT_MIN_SIM_SIGNALED) or sim >= 0.18):
        return 'supersedes', round(max(0.84, min(0.96, 0.72 + sim * 0.3)), 3), 'explicit_revision_cue'
    if vals_differ and ((same_slot and sim >= _SLOT_MIN_SIM_SIGNALED) or sim >= 0.22):
        return 'supersedes', round(max(0.80, min(0.95, 0.70 + sim * 0.35)), 3), 'value_updated'
    if same_slot and sim >= _SLOT_MIN_SIM_UNSIGNALED and _strip_text(old_obj) != _strip_text(new_obj):
        return 'supersedes', 0.80, 'same_slot_updated_statement'
    if same_subj and old_asp == new_asp and sim >= 0.28:
        return 'supersedes', round(max(0.75, min(0.92, 0.60 + sim * 0.4)), 3), 'similar_topic_superseded'

    # Borderline LLM adjudication (only when caller explicitly passes llm_client)
    if (
        llm_client is not None
        and 0.18 <= sim < 0.28
        and not (hasattr(llm_client, 'is_breaker_open') and llm_client.is_breaker_open())
    ):
        try:
            prompt = (
                f'判断以下两条按时间先后出现的{new_type}事实关系：\n'
                f'旧事实: {old_obj}\n'
                f'新事实: {new_obj}\n'
                '若新事实推翻/替代/修改了旧事实返回 supersedes；若一致加强返回 reinforces；若无关返回 coexists。'
            )
            res = llm_client.extract_json(
                system_prompt='你是精确的双时态事实冲突判别器，只输出合法 JSON。',
                user_prompt=prompt,
                schema_name='l3_fact_relation',
                json_schema=_RELATION_SCHEMA,
                max_tokens=2048,
                temperature=0.0,
            )
            data = res.get('data') or {}
            rel = str(data.get('relation') or 'coexists')
            if rel in ('supersedes', 'reinforces', 'coexists'):
                return rel, round(float(data.get('confidence') or 0.70), 3), f"llm:{data.get('reason') or ''}"
        except Exception:  # noqa: BLE001
            pass

    return 'coexists', 0.0, 'no_conflict'


_DISPLAY_TIERS = ('auto', 'confirm', 'suppressed')
_TRUST_RANK = {'reviewed': 0, 'auto': 1, 'unverified': 2}


def fact_trust(confidence: float | None, meta: dict[str, Any] | None) -> dict[str, Any]:
    """Return how far downstream readers may trust one memory_fact.

    `trust` is 'reviewed' (a person reviewed the L2 item), 'auto' (high-confidence, unreviewed),
    or 'unverified' (confirm/suppressed tier, never reviewed). Facts distilled before L3 recorded
    `display_tier` get one inferred from `confidence` with the L2 thresholds, `review_state=None`,
    and `trust_inferred=True`.
    """
    m = meta if isinstance(meta, dict) else {}
    tier = m.get('display_tier')
    review = m.get('review_state') or None
    inferred = tier not in _DISPLAY_TIERS
    if inferred:
        conf = float(confidence or 0.0)
        tier = 'auto' if conf >= 0.75 else ('confirm' if conf >= 0.45 else 'suppressed')
    if review and review != 'unreviewed':
        trust = 'reviewed'
    elif tier == 'auto':
        trust = 'auto'
    else:
        trust = 'unverified'
    return {'display_tier': tier, 'review_state': review, 'trust': trust, 'trust_inferred': inferred}


def fact_trust_tag(trust: dict[str, Any], confidence: float | None) -> str:
    """Compact label such as 'unverified|confirm/unreviewed|0.68' for plain-text context."""
    review = trust['review_state'] or 'unknown'
    return f"{trust['trust']}|{trust['display_tier']}/{review}|{float(confidence or 0.0):.2f}"


def _load_meta(raw: str | None) -> dict[str, Any]:
    try:
        meta = json.loads(raw or '{}')
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _item_trust_meta(item: dict[str, Any], confidence: float) -> dict[str, Any]:
    out: dict[str, Any] = {'confidence': confidence}
    for key in ('display_tier', 'review_state'):
        if item.get(key):
            out[key] = item[key]
    return out


def _quote_free_evidence(refs: list[dict[str, Any]], scene_id: str) -> list[dict[str, Any]]:
    """Strip `quote_exact` so L3 memory stores only timestamp/hash anchors, never raw quotes."""
    out: list[dict[str, Any]] = []
    for ref in refs or []:
        if not isinstance(ref, dict):
            continue
        out.append({
            'scene_id': scene_id,
            'utterance_id': ref.get('utterance_id'),
            'start_ms': int(ref.get('start_ms') or 0),
            'end_ms': int(ref.get('end_ms') or 0),
            'channel': ref.get('channel'),
            'speaker_ref': ref.get('speaker_ref'),
            'quote_hash': ref.get('quote_hash'),
        })
    return out


def _make_edge(
    con: sqlite3.Connection,
    *,
    src_ref: str,
    edge_type: str,
    dst_ref: str,
    valid_from_ms: int,
    weight: float = 1.0,
    source_scene_id: str | None = None,
    evidence: list[dict[str, Any]] | None = None,
    now_ms: int | None = None,
) -> bool:
    t_now = _now_ms() if now_ms is None else int(now_ms)
    eid = new_ulid('edg_', ts_ms=t_now)
    cur = con.execute(
        'INSERT OR IGNORE INTO memory_edges '
        '(edge_id, src_ref, edge_type, dst_ref, weight, valid_from_ms, source_scene_id, evidence_json, updated_at_ms) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (
            eid, src_ref, edge_type, dst_ref, float(weight), int(valid_from_ms),
            source_scene_id, json.dumps(evidence or [], ensure_ascii=False), t_now,
        ),
    )
    return cur.rowcount > 0


def _distill_procedural_preferences(
    con: sqlite3.Connection, *, since_ms: int | None = None, now_ms: int | None = None
) -> dict[str, int]:
    """Distill procedural/preference facts from repeated user_overrides patterns (personal digital twin memory)."""
    if not rfts.has_table(con, 'user_overrides'):
        return {'created': 0, 'edges': 0}
    t_now = _now_ms() if now_ms is None else int(now_ms)
    sql = 'SELECT * FROM user_overrides WHERE reverted_by IS NULL'
    params: list[Any] = []
    if since_ms is not None:
        sql += ' AND created_at_ms >= ?'
        params.append(int(since_ms))
    sql += ' ORDER BY created_at_ms ASC'
    ov_rows = con.execute(sql, params).fetchall()

    type_counts: dict[str, list[sqlite3.Row]] = {}
    lock_rows: list[sqlite3.Row] = []
    dismiss_rows: list[sqlite3.Row] = []

    for r in ov_rows:
        op = str(r['op_type'])
        try:
            pl = json.loads(r['payload_json'] or '{}')
        except ValueError:
            pl = {}
        if op == 'override_type' and pl.get('scene_type'):
            st = str(pl['scene_type'])
            type_counts.setdefault(st, []).append(r)
        elif op == 'override_governance' and pl.get('local_private_lock'):
            lock_rows.append(r)
        elif op == 'review_l2_item' and pl.get('status') == 'dismissed':
            dismiss_rows.append(r)

    created = 0
    edges = 0
    prefs: list[tuple[str, str, str, list[sqlite3.Row]]] = []
    for target_type, rows in type_counts.items():
        if len(rows) >= 2:
            prefs.append((
                f'pref:spk:self:scene_type:{target_type}',
                'prefers_scene_type',
                f'用户多次手动纠正场景类型为 {target_type}（累计 {len(rows)} 次）',
                rows,
            ))
    if len(lock_rows) >= 2:
        prefs.append((
            'pref:spk:self:privacy:local_lock',
            'prefers_privacy_lock',
            f'用户多次启用本地隐私锁阻止跨端共享（累计 {len(lock_rows)} 次）',
            lock_rows,
        ))
    if len(dismiss_rows) >= 2:
        prefs.append((
            'pref:spk:self:extraction:strict_dismiss',
            'prefers_strict_todo_filter',
            f'用户多次驳回自动抽取待办（累计 {len(dismiss_rows)} 次），偏好更保守抽取',
            dismiss_rows,
        ))

    for fkey, pred, obj_val, rows in prefs:
        latest_ms = int(rows[-1]['created_at_ms'])
        existing = con.execute(
            "SELECT fact_id, object_value FROM memory_facts WHERE fact_key = ? AND status = 'active'",
            (fkey,),
        ).fetchone()
        if existing and existing['object_value'] == obj_val:
            continue
        fid = new_ulid('fct_', ts_ms=t_now)
        ev = [
            {'override_id': r['override_id'], 'op_type': r['op_type'], 'at_ms': int(r['created_at_ms'])} for r in rows
        ]
        if existing:
            con.execute(
                "UPDATE memory_facts SET status='superseded', valid_to_ms=?, superseded_by=?, updated_at_ms=? "
                "WHERE fact_id=?",
                (latest_ms, fid, t_now, existing['fact_id']),
            )
            sem_schema.upsert_fact_fts(
                con, existing['fact_id'], 'preference', 'spk:self', pred, existing['object_value'], status='superseded'
            )
            if _make_edge(
                con, src_ref=fid, edge_type='supersedes', dst_ref=existing['fact_id'], valid_from_ms=latest_ms,
                evidence=ev, now_ms=t_now,
            ):
                edges += 1
        con.execute(
            'INSERT INTO memory_facts '
            '(fact_id, fact_key, fact_type, subject_ref, predicate, object_value, valid_from_ms, valid_to_ms, '
            'recorded_at_ms, superseded_by, status, confidence, privacy_scope, source_scene_id, source_item_id, '
            'evidence_json, meta_json, updated_at_ms) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                fid, fkey, 'preference', 'spk:self', pred, obj_val,
                latest_ms, None, t_now, None, 'active', min(0.95, 0.70 + 0.05 * len(rows)),
                'personal_local', None, str(rows[-1]['override_id']),
                json.dumps(ev, ensure_ascii=False), json.dumps({'count': len(rows)}, ensure_ascii=False), t_now,
            ),
        )
        sem_schema.upsert_fact_fts(con, fid, 'preference', 'spk:self', pred, obj_val, status='active')
        created += 1
        if _make_edge(
            con, src_ref='spk:self', edge_type='prefers', dst_ref=fid, valid_from_ms=latest_ms, evidence=ev,
            now_ms=t_now,
        ):
            edges += 1

    return {'created': created, 'edges': edges}


_REVIEW_CLOSURE_STATUS = {'done': 'resolved', 'dismissed': 'retracted', 'superseded': 'superseded'}


def _apply_review_closures(con: sqlite3.Connection, scene_id: str, projected_l2: dict[str, Any], now_ms: int) -> int:
    """Close the active memory_facts of items that a review_l2_item override marked done, dismissed or superseded.

    A fact belongs to the item with its text. Its item id only decides for an item whose text was edited: facts
    distilled by older versions carry positional ids (`act_01`) that can name another item today.
    """
    closed = 0
    for coll_key, ftype, text_key in (('commitments', 'commitment', 'what'), ('action_items', 'action_item', 'title')):
        items = projected_l2.get(coll_key) or []
        if not any(item.get('status') in _REVIEW_CLOSURE_STATUS for item in items):
            continue
        by_id = {str(item.get('item_id') or ''): item for item in items}
        by_text = {str(item.get(text_key) or '').strip(): item for item in items}
        for r in con.execute(
            'SELECT fact_id, fact_type, subject_ref, predicate, object_value, source_item_id FROM memory_facts '
            "WHERE source_scene_id = ? AND fact_type = ? AND status = 'active'",
            (scene_id, ftype),
        ).fetchall():
            item = by_id.get(str(r['source_item_id']))
            if item is None or str(item.get(text_key) or '').strip() != r['object_value']:
                item = by_text.get(r['object_value'], item)
            new_status = _REVIEW_CLOSURE_STATUS.get(str((item or {}).get('status')))
            if new_status is None:
                continue
            con.execute(
                'UPDATE memory_facts SET status=?, valid_to_ms=?, updated_at_ms=? WHERE fact_id=?',
                (new_status, now_ms, now_ms, r['fact_id']),
            )
            sem_schema.upsert_fact_fts(
                con,
                r['fact_id'],
                r['fact_type'],
                r['subject_ref'],
                r['predicate'],
                r['object_value'],
                status=new_status,
            )
            closed += 1
    return closed


def _scene_candidate_facts(
    scene_row: sqlite3.Row,
    l2_row: sqlite3.Row,
    projected_l2: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[tuple[str, str, str, int, list[dict[str, Any]]]]]:
    """Extract normalized L3 candidate facts and static scene edges from one scene's active L2."""
    scene_id = str(scene_row['scene_id'])
    s_ms = int(scene_row['start_ms'])
    privacy_scope = 'shareable_derivative' if int(l2_row['l3_exportable'] or 0) == 1 else 'personal_local'
    scene_title = str(projected_l2.get('title') or '').strip()
    topics = [str(t).strip() for t in (projected_l2.get('topics') or []) if str(t).strip()]
    primary_topic = topics[0] if topics else (scene_title or scene_id)

    candidates: list[dict[str, Any]] = []
    static_edges: list[tuple[str, str, str, int, list[dict[str, Any]]]] = []

    for part in projected_l2.get('participants') or []:
        sref = str(part.get('speaker_ref') or '').strip()
        if sref and sref != 'spk:unknown':
            static_edges.append((sref, 'participated_in', f'scene:{scene_id}', s_ms, []))

    entity_subject_hint = None
    for ent in projected_l2.get('entities') or []:
        cname = str(ent.get('canonical_name') or '').strip()
        kind = str(ent.get('kind') or 'term')
        if not cname:
            continue
        eref = f'{kind}:{cname}'
        if kind == 'project' and entity_subject_hint is None:
            entity_subject_hint = eref
        qfree_ev = _quote_free_evidence(ent.get('evidence_refs') or [], scene_id)
        static_edges.append((f'scene:{scene_id}', 'mentions', eref, s_ms, qfree_ev))

    default_subject = entity_subject_hint or (f'topic:{primary_topic}' if primary_topic else 'global')

    for idx, dec in enumerate(projected_l2.get('decisions') or [], start=1):
        stmt = str(dec.get('statement') or '').strip()
        if not stmt:
            continue
        if dec.get('display_tier') == 'suppressed':
            continue
        did = str(dec.get('item_id') or f'dec_{idx:02d}')
        scope = str(dec.get('scope') or '').strip() or primary_topic
        decided_by = [str(x) for x in (dec.get('decided_by') or []) if x]
        subj = decided_by[0] if len(decided_by) == 1 and decided_by[0] != 'spk:unknown' else default_subject
        ev = _quote_free_evidence(dec.get('evidence_refs') or [], scene_id)
        conf = float(dec.get('confidence') or 0.75)
        candidates.append({
            'fact_type': 'decision',
            'fact_key': compute_fact_key('decision', subj, scope, stmt),
            'subject_ref': str(subj or '').strip() or default_subject,
            'predicate': f'decided:{scope}' if scope else 'decided',
            'object_value': stmt,
            'valid_from_ms': s_ms,
            'confidence': conf,
            'privacy_scope': privacy_scope,
            'source_scene_id': scene_id,
            'source_item_id': did,
            'evidence': ev,
            'meta': {
                'scope': scope, 'rationale': dec.get('rationale'), 'decided_by': decided_by, 'topics': topics,
                **_item_trust_meta(dec, conf),
            },
        })
        for actor in decided_by:
            if actor and actor != 'spk:unknown':
                static_edges.append((actor, 'decided_on', f'item:{scene_id}:{did}', s_ms, ev))

    for idx, cmt in enumerate(projected_l2.get('commitments') or [], start=1):
        st = str(cmt.get('status') or 'open')
        if st in ('dismissed', 'superseded') or cmt.get('display_tier') == 'suppressed':
            continue
        what = str(cmt.get('what') or '').strip()
        if not what:
            continue
        cid = str(cmt.get('item_id') or f'cmt_{idx:02d}')
        promisor = str(cmt.get('promisor') or 'spk:unknown').strip()
        promisee = str(cmt.get('promisee') or '').strip() or None
        ev = _quote_free_evidence(cmt.get('evidence_refs') or [], scene_id)
        scope = primary_topic
        conf = float(cmt.get('confidence') or 0.72)
        candidates.append({
            'fact_type': 'commitment',
            'fact_key': compute_fact_key('commitment', promisor, scope, what),
            'subject_ref': str(promisor or '').strip() or 'spk:unknown',
            'predicate': f"promised:{cmt.get('direction') or 'third_party'}",
            'object_value': what,
            'valid_from_ms': s_ms,
            'valid_to_ms': None,
            'status': 'resolved' if st == 'done' else 'active',
            'confidence': conf,
            'privacy_scope': privacy_scope,
            'source_scene_id': scene_id,
            'source_item_id': cid,
            'evidence': ev,
            'meta': {
                'scope': scope, 'direction': cmt.get('direction'), 'promisee': promisee, 'due_iso': cmt.get('due_iso'),
                'due_raw': cmt.get('due_raw'), **_item_trust_meta(cmt, conf),
            },
        })
        if promisor != 'spk:unknown' and promisee and promisee != 'spk:unknown':
            static_edges.append((promisor, 'owes_to', promisee, s_ms, ev))
        if promisor != 'spk:unknown' and entity_subject_hint:
            static_edges.append((promisor, 'works_on', entity_subject_hint, s_ms, ev))

    for idx, act in enumerate(projected_l2.get('action_items') or [], start=1):
        st = str(act.get('status') or 'open')
        if st in ('dismissed', 'superseded') or act.get('display_tier') == 'suppressed':
            continue
        title = str(act.get('title') or '').strip()
        if not title:
            continue
        aid = str(act.get('item_id') or f'act_{idx:02d}')
        owner = str(act.get('owner_ref') or default_subject).strip()
        ev = _quote_free_evidence(act.get('evidence_refs') or [], scene_id)
        conf = float(act.get('confidence') or 0.72)
        candidates.append({
            'fact_type': 'action_item',
            'fact_key': compute_fact_key('action_item', owner, primary_topic, title),
            'subject_ref': str(owner or '').strip() or default_subject,
            'predicate': 'action_due',
            'object_value': title,
            'valid_from_ms': s_ms,
            'status': 'resolved' if st == 'done' else 'active',
            'confidence': conf,
            'privacy_scope': privacy_scope,
            'source_scene_id': scene_id,
            'source_item_id': aid,
            'evidence': ev,
            'meta': {
                'scope': primary_topic, 'due_iso': act.get('due_iso'), 'due_raw': act.get('due_raw'),
                'priority_hint': act.get('priority_hint'), **_item_trust_meta(act, conf),
            },
        })
        if owner and owner != 'spk:unknown':
            static_edges.append((owner, 'owns', f'item:{scene_id}:{aid}', s_ms, ev))

    for idx, oq in enumerate(projected_l2.get('open_questions') or [], start=1):
        qtext = str(oq.get('question') or '').strip()
        if not qtext or oq.get('display_tier') == 'suppressed':
            continue
        qid = str(oq.get('item_id') or f'qst_{idx:02d}')
        owner = str(oq.get('owner_ref') or default_subject).strip()
        ev = _quote_free_evidence(oq.get('evidence_refs') or [], scene_id)
        conf = float(oq.get('confidence') or 0.65)
        candidates.append({
            'fact_type': 'open_question',
            'fact_key': compute_fact_key('open_question', owner, primary_topic, qtext),
            'subject_ref': str(owner or '').strip() or default_subject,
            'predicate': f'has_open_question:{primary_topic}',
            'object_value': qtext,
            'valid_from_ms': s_ms,
            'confidence': conf,
            'privacy_scope': privacy_scope,
            'source_scene_id': scene_id,
            'source_item_id': qid,
            'evidence': ev,
            'meta': {'scope': primary_topic, **_item_trust_meta(oq, conf)},
        })

    for idx, cn in enumerate(projected_l2.get('commentary_notes') or [], start=1):
        txt = str(cn.get('text') or '').strip()
        if not txt or cn.get('display_tier') == 'suppressed':
            continue
        nid = str(cn.get('note_id') or f'cn_{idx:02d}')
        ev = _quote_free_evidence(cn.get('evidence_refs') or [], scene_id)
        conf = float(cn.get('confidence') or 0.72)
        candidates.append({
            'fact_type': 'commentary_insight',
            'fact_key': compute_fact_key('commentary_insight', 'spk:self', primary_topic, txt),
            'subject_ref': 'spk:self',
            'predicate': f"commentary:{cn.get('kind') or 'insight'}",
            'object_value': txt,
            'valid_from_ms': int(cn.get('media_anchor_ms') or s_ms),
            'confidence': conf,
            'privacy_scope': privacy_scope,
            'source_scene_id': scene_id,
            'source_item_id': nid,
            'evidence': ev,
            'meta': {
                'scope': primary_topic, 'media_context_summary': cn.get('media_context_summary'),
                **_item_trust_meta(cn, conf),
            },
        })

    return candidates, static_edges


def _active_l2_rows(con: sqlite3.Connection, scene_id: str) -> list[sqlite3.Row]:
    return con.execute(
        'SELECT * FROM l2_extractions WHERE scene_id = ? AND is_active = 1 '
        "AND extraction_status IN ('ok', 'commentary_only')",
        (scene_id,),
    ).fetchall()


def _l2_fingerprint(l2_rows: list[sqlite3.Row]) -> str:
    """Hash of the scene's active L2 content. L2 can rewrite a row in place under the same `l2_cache_key`
    (an LLM rerun on identical input), so the key alone cannot tell L3 whether it has seen this content."""
    h = hashlib.sha256()
    for r in sorted(l2_rows, key=lambda r: (str(r['extraction_mode']), str(r['l2_cache_key']))):
        h.update(
            f"{r['extraction_mode']}|{r['l2_cache_key']}|{r['extraction_status']}|{r['l3_exportable']}|"
            f"{r['generated_at_ms']}|{r['payload_json']}\0".encode()
        )
    return 'sha256:' + h.hexdigest()[:32]


def l3_distill_is_current(
    con: sqlite3.Connection,
    scene_id: str,
    l2_rows: list[sqlite3.Row] | None = None,
    distill_ver: str = DISTILL_VERSION,
) -> bool:
    """True when L3 already distilled exactly the scene's current active L2 (`l2_rows`, loaded when omitted).

    Runs recorded before `l2_payload_hash` existed count as current unless an active L2 row was generated after them.
    """
    if l2_rows is None:
        l2_rows = _active_l2_rows(con, scene_id)
    if not l2_rows:
        return False
    base_l2 = next((r for r in l2_rows if r['extraction_mode'] in ('default', 'commentary_only')), l2_rows[0])
    # SELECT * so a read-only caller on a database the worker has not migrated yet still works
    run = con.execute(
        'SELECT * FROM l3_distill_runs WHERE scene_id = ? AND l2_cache_key = ? AND distill_ver = ?',
        (scene_id, str(base_l2['l2_cache_key']), distill_ver),
    ).fetchone()
    if run is None:
        return False
    payload_hash = run['l2_payload_hash'] if 'l2_payload_hash' in run.keys() else None  # noqa: SIM118 (Row)
    if payload_hash is not None:
        return payload_hash == _l2_fingerprint(l2_rows)
    return int(run['distilled_at_ms']) >= max(int(r['generated_at_ms'] or 0) for r in l2_rows)


def _current_scene_items(
    con: sqlite3.Connection, scene_id: str, speaker_map: dict[str, dict[str, Any]], cache: dict[str, Any],
) -> set[tuple[str, str]]:
    """(fact_type, text) of every item the scene's current active L2 would distill as active; empty when deleted."""
    if scene_id not in cache:
        items: set[tuple[str, str]] = set()
        srow = con.execute('SELECT * FROM l1_scenes WHERE scene_id = ?', (scene_id,)).fetchone()
        l2_rows = _active_l2_rows(con, scene_id) if srow is not None and srow['lifecycle'] != 'tombstoned' else []
        projected = sdb.load_projected_scene(con, scene_id, speaker_map, l2_rows)
        if projected:
            base_l2 = next((r for r in l2_rows if r['extraction_mode'] in ('default', 'commentary_only')), l2_rows[0])
            cands, _ = _scene_candidate_facts(srow, base_l2, projected)
            items = {(c['fact_type'], c['object_value']) for c in cands if c.get('status', 'active') == 'active'}
        cache[scene_id] = items
    return cache[scene_id]


def _find_restorable_victims(
    con: sqlite3.Connection,
    pairs: list[tuple[str, str]],
    *,
    speaker_map: dict[str, dict[str, Any]],
    scene_cache: dict[str, Any],
) -> list[dict[str, Any]]:
    """Facts superseded through one of `pairs` (superseder, victim) that become active again once those go away.

    A victim comes back only when the pair's superseder is the one that superseded it, no other still-active
    superseder points at it, and its own scene is live and its current L2 still produces it.
    """
    gone = set(pairs)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for src, dst in pairs:
        if dst in seen:
            continue
        v = con.execute('SELECT * FROM memory_facts WHERE fact_id = ?', (dst,)).fetchone()
        if v is None or v['status'] != 'superseded' or v['superseded_by'] != src or not v['source_scene_id']:
            continue
        others = con.execute(
            'SELECT e.src_ref FROM memory_edges e JOIN memory_facts s ON s.fact_id = e.src_ref '
            "WHERE e.edge_type = 'supersedes' AND e.dst_ref = ? AND e.valid_to_ms IS NULL AND s.status = 'active'",
            (dst,),
        ).fetchall()
        if any((str(o[0]), dst) not in gone for o in others):
            continue
        items = _current_scene_items(con, str(v['source_scene_id']), speaker_map, scene_cache)
        if (v['fact_type'], v['object_value']) not in items:
            continue
        seen.add(dst)
        out.append({**dict(v), 'meta': _load_meta(v['meta_json']), '_superseded_by': src})
    return out


def _restore_victims(con: sqlite3.Connection, victims: list[dict[str, Any]], *, reason: str, now_ms: int) -> int:
    restored = 0
    for v in victims:
        meta = {
            **v['meta'], 'restored_reason': reason, 'restored_from_superseded_by': v['_superseded_by'],
            'restored_at_ms': now_ms,
        }
        cur = con.execute(
            "UPDATE memory_facts SET status='active', valid_to_ms=NULL, superseded_by=NULL, meta_json=?, "
            'updated_at_ms=? '
            "WHERE fact_id=? AND status='superseded'",
            (json.dumps(meta, ensure_ascii=False), now_ms, v['fact_id']),
        )
        if not cur.rowcount:
            continue
        sem_schema.upsert_fact_fts(
            con, v['fact_id'], v['fact_type'], v['subject_ref'], v['predicate'], v['object_value'], status='active',
        )
        con.execute(
            "UPDATE memory_edges SET valid_to_ms=?, updated_at_ms=? "
            "WHERE edge_type='supersedes' AND src_ref=? AND dst_ref=? AND valid_to_ms IS NULL",
            (now_ms, now_ms, v['_superseded_by'], v['fact_id']),
        )
        restored += 1
    return restored


def _supersedes_pairs(con: sqlite3.Connection, superseder_ids: list[str]) -> list[tuple[str, str]]:
    return [
        (fid, str(r[0]))
        for fid in superseder_ids
        for r in con.execute(
            "SELECT dst_ref FROM memory_edges WHERE src_ref = ? AND edge_type = 'supersedes' AND valid_to_ms IS NULL",
            (fid,),
        )
    ]


def restore_superseded_victims(
    con: sqlite3.Connection, superseder_ids: list[str], *, reason: str, now_ms: int, dry_run: bool = False,
) -> list[str]:
    """Reactivate facts that `superseder_ids` superseded, now that those facts were retracted or rerun away.

    Call inside the transaction that takes the superseders offline. Returns the ids restored (or, with `dry_run`,
    the ids that would be).
    """
    victims = _find_restorable_victims(
        con, _supersedes_pairs(con, superseder_ids), speaker_map=sdb.load_speaker_map(con), scene_cache={},
    )
    if not dry_run:
        _restore_victims(con, victims, reason=reason, now_ms=now_ms)
    return [str(v['fact_id']) for v in victims]


def _pair_with_existing(
    candidates: list[dict[str, Any]], rows: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(candidate, fact) pairs of the same statement in one scene; each fact is used once.

    Several items of a scene can share a text, so the closest fact goes first: active, then the same item id and
    subject.
    """
    options = sorted(
        (
            row['status'] != 'active',
            (row['source_item_id'] != cand['source_item_id']) + (row['subject_ref'] != cand['subject_ref']),
            i, j,
        )
        for i, cand in enumerate(candidates) for j, row in enumerate(rows)
        if (cand['fact_type'], cand['object_value']) == (row['fact_type'], row['object_value'])
    )
    pairs: dict[int, int] = {}
    for _, _, i, j in options:
        if i not in pairs and j not in pairs.values():
            pairs[i] = j
    return [(candidates[i], rows[j]) for i, j in sorted(pairs.items())]


def distill_l3_memory(
    con: sqlite3.Connection,
    *,
    since_days: int = 30,
    scene_ids: list[str] | None = None,
    llm_client: Any = None,
    force: bool = False,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Chronologically distill active L2 scenes into bi-temporal `memory_facts` and `memory_edges`."""
    t0 = _now_ms()
    sem_schema.ensure_semantic_schema(con)
    ts_now = t0 if now_ms is None else int(now_ms)
    cutoff_ms = ts_now - int(since_days) * 86_400_000

    where = ["s.lifecycle IN ('sealed', 'edited')"]
    params: list[Any] = []
    if scene_ids:
        ph = ','.join('?' * len(scene_ids))
        where.append(f's.scene_id IN ({ph})')
        params.extend(scene_ids)
    else:
        where.append('s.start_ms >= ?')
        params.append(cutoff_ms)

    scene_rows = con.execute(
        f"SELECT s.* FROM l1_scenes s WHERE {' AND '.join(where)} ORDER BY s.start_ms ASC, s.scene_id ASC",
        params,
    ).fetchall()

    speaker_map = sdb.load_speaker_map(con)

    stats = {
        'ok': True,
        'distill_ver': DISTILL_VERSION,
        'scenes_scanned': len(scene_rows),
        'scenes_distilled': 0,
        'scenes_skipped_done': 0,
        'scenes_skipped_policy': 0,
        'facts_created': 0,
        'facts_reinforced': 0,
        'facts_corrected': 0,
        'facts_superseded': 0,
        'facts_superseded_rerun': 0,
        'facts_restored': 0,
        'questions_resolved': 0,
        'facts_closed_by_review': 0,
        'edges_created': 0,
        'preferences_created': 0,
    }

    for srow in scene_rows:
        sid = str(srow['scene_id'])
        try:
            gov = json.loads(srow['governance_json'] or '{}')
        except ValueError:
            gov = {}
        consent = gov.get('consent') or {}
        if (
            consent.get('notice_status') == 'declined_must_purge'
            or consent.get('capture_context') == 'regulated_restricted'
        ):
            stats['scenes_skipped_policy'] += 1
            continue

        l2_rows = _active_l2_rows(con, sid)
        if not l2_rows:
            continue

        base_l2 = next((r for r in l2_rows if r['extraction_mode'] in ('default', 'commentary_only')), l2_rows[0])
        ck = str(base_l2['l2_cache_key'])
        if not force and l3_distill_is_current(con, sid, l2_rows):
            stats['scenes_skipped_done'] += 1
            continue

        projected = sdb.load_projected_scene(con, sid, speaker_map, l2_rows)
        if not projected:
            continue

        candidates, static_edges = _scene_candidate_facts(srow, base_l2, projected)

        # Load current active facts and classify candidate relations OUTSIDE any write tx
        active_pool = [
            {
                **dict(ar),
                'meta': json.loads(ar['meta_json'] or '{}') if ar['meta_json'] else {},
            }
            for ar in con.execute(
                "SELECT * FROM memory_facts WHERE status = 'active' ORDER BY valid_from_ms DESC LIMIT 400"
            )
        ]

        # Facts of this scene that the current L2 still produces are kept, unless forced; every other active fact of
        # the scene is stale. A fact that an earlier rerun superseded as stale does not count, so an item that comes
        # back is distilled again.
        kept = _pair_with_existing(candidates, [
            dict(r) for r in con.execute('SELECT * FROM memory_facts WHERE source_scene_id = ?', (sid,))
            if _load_meta(r['meta_json']).get('superseded_reason') != 'scene_rerun'
        ]) if not force else []
        kept_fact_ids = {str(row['fact_id']) for _, row in kept}
        kept_cands = {id(cand) for cand, _ in kept}
        new_cands = [cand for cand in candidates if id(cand) not in kept_cands]
        identity = ('source_item_id', 'subject_ref', 'predicate', 'fact_key')
        corrected = [(cand, row) for cand, row in kept if any(cand[k] != row[k] for k in identity)]

        # A rerun of this scene (new L2 content, speaker relabel, or force) replaces its earlier output. Facts the
        # stale ones superseded in other scenes come back and are judged again against this scene's new facts.
        stale_rows = [
            r for r in con.execute(
                "SELECT fact_id, fact_type, subject_ref, predicate, object_value, meta_json FROM memory_facts "
                "WHERE source_scene_id = ? AND status = 'active'",
                (sid,),
            ).fetchall()
            if str(r['fact_id']) not in kept_fact_ids
        ]
        victims = _find_restorable_victims(
            con, _supersedes_pairs(con, [str(r['fact_id']) for r in stale_rows]),
            speaker_map=speaker_map, scene_cache={},
        )
        active_pool.extend({**v, 'status': 'active', 'valid_to_ms': None, 'superseded_by': None} for v in victims)

        planned_ops: list[dict[str, Any]] = []
        for cand in new_cands:
            matched_supersede: list[dict[str, Any]] = []
            matched_resolve: list[dict[str, Any]] = []
            reinforced_row: dict[str, Any] | None = None

            for af in active_pool:
                if af.get('source_scene_id') == sid:
                    continue
                if int(af.get('valid_from_ms') or 0) > int(cand['valid_from_ms']):
                    continue
                rel, rel_conf, reason = classify_fact_relation(af, cand, llm_client=llm_client)
                if rel == 'reinforces' and reinforced_row is None:
                    reinforced_row = af
                    break
                if rel == 'supersedes':
                    matched_supersede.append({**af, '_rel_conf': rel_conf, '_reason': reason})
                elif rel == 'resolves':
                    matched_resolve.append({**af, '_rel_conf': rel_conf, '_reason': reason})

            planned_ops.append({
                'cand': cand,
                'reinforced': reinforced_row,
                'supersede': matched_supersede,
                'resolve': matched_resolve,
            })

        # Short atomic write transaction for this scene
        scn_created = 0
        scn_superseded = 0
        scn_edges = 0
        outer_tx = con.in_transaction
        if not outer_tx:
            con.execute('BEGIN IMMEDIATE')
        try:
            stats['facts_closed_by_review'] += _apply_review_closures(con, sid, projected, ts_now)
            for cand, row in corrected:
                con.execute(
                    'UPDATE memory_facts SET source_item_id = ?, subject_ref = ?, predicate = ?, fact_key = ?, '
                    'updated_at_ms = ? WHERE fact_id = ?',
                    (*(cand[k] for k in identity), ts_now, row['fact_id']),
                )
                sem_schema.upsert_fact_fts(
                    con, row['fact_id'], row['fact_type'], cand['subject_ref'], cand['predicate'], row['object_value'],
                    status=row['status'],
                )
            stats['facts_corrected'] += len(corrected)

            for r in stale_rows:
                stale_meta = {
                    **_load_meta(r['meta_json']), 'superseded_reason': 'scene_rerun', 'superseded_by_l2_cache_key': ck,
                }
                cur = con.execute(
                    "UPDATE memory_facts SET status='superseded', valid_to_ms=?, meta_json=?, updated_at_ms=? "
                    "WHERE fact_id=? AND status='active'",
                    (ts_now, json.dumps(stale_meta, ensure_ascii=False), ts_now, r['fact_id']),
                )
                if not cur.rowcount:
                    continue
                sem_schema.upsert_fact_fts(
                    con, r['fact_id'], r['fact_type'], r['subject_ref'], r['predicate'], r['object_value'],
                    status='superseded',
                )
                scn_superseded += 1
                stats['facts_superseded_rerun'] += 1
            stats['facts_restored'] += _restore_victims(con, victims, reason='superseder_scene_rerun', now_ms=ts_now)

            for op in planned_ops:
                cand = op['cand']
                if op['reinforced'] is not None:
                    af = op['reinforced']
                    old_meta = dict(af.get('meta') or {})
                    old_meta['reinforce_count'] = int(old_meta.get('reinforce_count', 1)) + 1
                    new_conf = round(min(0.99, max(float(af['confidence']), float(cand['confidence'])) + 0.03), 3)
                    con.execute(
                        'UPDATE memory_facts SET confidence = ?, meta_json = ?, updated_at_ms = ? WHERE fact_id = ?',
                        (new_conf, json.dumps(old_meta, ensure_ascii=False), ts_now, af['fact_id']),
                    )
                    stats['facts_reinforced'] += 1
                    continue

                fid = new_ulid('fct_', ts_ms=ts_now)
                f_status = str(cand.get('status') or 'active')
                f_valid_to = (
                    ts_now if f_status == 'resolved' and cand.get('valid_to_ms') is None else cand.get('valid_to_ms')
                )

                con.execute(
                    'INSERT INTO memory_facts '
                    '(fact_id, fact_key, fact_type, subject_ref, predicate, object_value, valid_from_ms, valid_to_ms, '
                    'recorded_at_ms, superseded_by, status, confidence, privacy_scope, source_scene_id, '
                    'source_item_id, '
                    'evidence_json, meta_json, updated_at_ms) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (
                        fid, cand['fact_key'], cand['fact_type'], cand['subject_ref'], cand['predicate'],
                        cand['object_value'], int(cand['valid_from_ms']), f_valid_to, ts_now, None,
                        f_status, float(cand['confidence']), cand['privacy_scope'], sid,
                        cand['source_item_id'], json.dumps(cand['evidence'], ensure_ascii=False),
                        json.dumps(cand['meta'], ensure_ascii=False), ts_now,
                    ),
                )
                sem_schema.upsert_fact_fts(
                    con, fid, cand['fact_type'], cand['subject_ref'], cand['predicate'], cand['object_value'],
                    status=f_status,
                )
                kept_fact_ids.add(fid)
                scn_created += 1

                for af in op['supersede']:
                    cur = con.execute(
                        "UPDATE memory_facts SET status='superseded', valid_to_ms=?, superseded_by=?, updated_at_ms=? "
                        "WHERE fact_id=? AND status='active'",
                        (int(cand['valid_from_ms']), fid, ts_now, af['fact_id']),
                    )
                    if cur.rowcount > 0:
                        sem_schema.upsert_fact_fts(
                            con, af['fact_id'], af['fact_type'], af['subject_ref'], af['predicate'], af['object_value'],
                            status='superseded',
                        )
                        scn_superseded += cur.rowcount
                        if _make_edge(
                            con, src_ref=fid, edge_type='supersedes', dst_ref=af['fact_id'],
                            valid_from_ms=int(cand['valid_from_ms']), weight=float(af.get('_rel_conf') or 0.85),
                            source_scene_id=sid, evidence=cand['evidence'], now_ms=ts_now,
                        ):
                            scn_edges += 1

                for qf in op['resolve']:
                    cur = con.execute(
                        "UPDATE memory_facts SET status='resolved', valid_to_ms=?, superseded_by=?, updated_at_ms=? "
                        "WHERE fact_id=? AND status='active'",
                        (int(cand['valid_from_ms']), fid, ts_now, qf['fact_id']),
                    )
                    if cur.rowcount > 0:
                        sem_schema.upsert_fact_fts(
                            con, qf['fact_id'], qf['fact_type'], qf['subject_ref'], qf['predicate'], qf['object_value'],
                            status='resolved',
                        )
                        stats['questions_resolved'] += cur.rowcount
                        if _make_edge(
                            con, src_ref=fid, edge_type='supports', dst_ref=qf['fact_id'],
                            valid_from_ms=int(cand['valid_from_ms']), weight=float(qf.get('_rel_conf') or 0.80),
                            source_scene_id=sid, evidence=cand['evidence'], now_ms=ts_now,
                        ):
                            scn_edges += 1

            for src_r, etype, dst_r, v_ms, e_ev in static_edges:
                if _make_edge(
                    con, src_ref=src_r, edge_type=etype, dst_ref=dst_r, valid_from_ms=v_ms, source_scene_id=sid,
                    evidence=e_ev, now_ms=ts_now,
                ):
                    scn_edges += 1

            con.execute(
                'INSERT INTO l3_distill_runs (scene_id, l2_cache_key, distill_ver, facts_created, facts_superseded, '
                'edges_created, distilled_at_ms, l2_payload_hash) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(scene_id, l2_cache_key, distill_ver) DO UPDATE SET '
                'facts_created=excluded.facts_created, facts_superseded=excluded.facts_superseded, '
                'edges_created=excluded.edges_created, distilled_at_ms=excluded.distilled_at_ms, '
                'l2_payload_hash=excluded.l2_payload_hash',
                (sid, ck, DISTILL_VERSION, scn_created, scn_superseded, scn_edges, ts_now, _l2_fingerprint(l2_rows)),
            )
            if not outer_tx:
                con.commit()
        except BaseException:
            if not outer_tx and con.in_transaction:
                con.rollback()
            raise

        stats['scenes_distilled'] += 1
        stats['facts_created'] += scn_created
        stats['facts_superseded'] += scn_superseded
        stats['edges_created'] += scn_edges

    # Distill procedural preferences from user_overrides
    pref_outer = con.in_transaction
    if not pref_outer:
        con.execute('BEGIN IMMEDIATE')
    try:
        pref_res = _distill_procedural_preferences(con, since_ms=None if scene_ids else cutoff_ms, now_ms=ts_now)
        if not pref_outer:
            con.commit()
    except BaseException:
        if not pref_outer and con.in_transaction:
            con.rollback()
        raise
    stats['preferences_created'] += pref_res['created']
    stats['facts_created'] += pref_res['created']
    stats['edges_created'] += pref_res['edges']
    stats['took_ms'] = _now_ms() - t0
    return stats


def cleanup_stale_facts(
    con: sqlite3.Connection,
    *,
    dry_run: bool = True,
    scene_ids: list[str] | None = None,
    requeue_scene_ids: list[str] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """One-off backfill of what P1/P2 now prevent, safe to run twice and with `dry_run` (the default) read-only.

    1. Retract active facts of tombstoned scenes.
    2. Supersede active facts of a scene that its current active L2 no longer produces, matched on fact type and exact
       text as distill does, never on `source_item_id`, which older versions reused (`act_01`). An older wording of a
       statement the current L2 rewords is stale too. Scenes without an active ok L2 are only counted.
    3. Undo cross-scene `supersedes` edges the current `classify_fact_relation` rejects (an unrelated sentence that
       shared a generic scope such as 「本次讨论」 or a short-topic key): delete the edge and restore its victim.
    4. Archive `candidate` / `pending_review` vocab entries the current gate rejects (\"8天表\").
    5. Queue L2 (and through it L3) for `requeue_scene_ids`, such as an acceptance scene.

    Steps 1 to 3 restore a superseded fact only when its scene is live, its current L2 still produces it, and no
    other active fact supersedes it.
    """
    from . import l2_engine as l2

    sem_schema.ensure_semantic_schema(con)
    ts_now = _now_ms() if now_ms is None else int(now_ms)
    week_ago = ts_now - 7 * 86_400_000
    report: dict[str, Any] = {
        'ok': True, 'dry_run': dry_run,
        'tombstoned_scenes': 0, 'tombstoned_facts_retracted': 0,
        'scenes_checked': 0, 'scenes_without_active_l2': 0, 'stale_scenes': 0,
        'stale_facts_superseded': 0, 'stale_facts_older_than_7d': 0,
        'misfired_supersedes_edges': 0, 'facts_restored': 0,
        'vocab_archived': 0, 'vocab_archived_terms': [], 'requeued_scenes': [],
        'stale_fact_ids_sample': [], 'misfired_edges_sample': [], 'restored_fact_ids_sample': [],
    }
    restored: set[str] = set()
    scene_filter = ''
    params: list[Any] = []
    if scene_ids:
        scene_filter = f" AND f.source_scene_id IN ({','.join('?' * len(scene_ids))})"
        params = list(scene_ids)

    started_tx = not dry_run and not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        tomb = [
            str(r[0]) for r in con.execute(
                'SELECT DISTINCT f.source_scene_id FROM memory_facts f '
                'JOIN l1_scenes s ON s.scene_id = f.source_scene_id '
                f"WHERE f.status = 'active' AND s.lifecycle = 'tombstoned'{scene_filter}",
                params,
            )
        ]
        report['tombstoned_scenes'] = len(tomb)
        for sid in tomb:
            retired_ids = [
                str(r[0]) for r in con.execute(
                    "SELECT fact_id FROM memory_facts WHERE source_scene_id = ? AND status = 'active'", (sid,),
                )
            ]
            # retire_scene_facts restores these itself; the dry run only names them
            restored.update(restore_superseded_victims(
                con, retired_ids, reason='superseder_scene_tombstoned:backfill', now_ms=ts_now, dry_run=True,
            ))
            if dry_run:
                report['tombstoned_facts_retracted'] += con.execute(
                    "SELECT COUNT(*) FROM memory_facts WHERE source_scene_id = ? AND status = 'active'", (sid,),
                ).fetchone()[0]
            else:
                report['tombstoned_facts_retracted'] += sdb.retire_scene_facts(
                    con, sid, reason='scene_tombstoned:backfill', now_ms=ts_now,
                )

        speaker_map = sdb.load_speaker_map(con)
        live = [
            str(r[0]) for r in con.execute(
                'SELECT DISTINCT f.source_scene_id FROM memory_facts f '
                'JOIN l1_scenes s ON s.scene_id = f.source_scene_id '
                f"WHERE f.status = 'active' AND s.lifecycle != 'tombstoned'{scene_filter}",
                params,
            )
        ]
        for sid in live:
            report['scenes_checked'] += 1
            srow = con.execute('SELECT * FROM l1_scenes WHERE scene_id = ?', (sid,)).fetchone()
            l2_rows = con.execute(
                "SELECT * FROM l2_extractions WHERE scene_id = ? AND is_active = 1 "
                "AND extraction_status IN ('ok', 'commentary_only')",
                (sid,),
            ).fetchall()
            projected = sdb.load_projected_scene(con, sid, speaker_map, l2_rows)
            if not projected:
                report['scenes_without_active_l2'] += 1
                continue
            base_l2 = next((r for r in l2_rows if r['extraction_mode'] in ('default', 'commentary_only')), l2_rows[0])
            cands, _ = _scene_candidate_facts(srow, base_l2, projected)
            current = {(c['fact_type'], c['object_value']) for c in cands}
            stale = [
                r for r in con.execute(
                    "SELECT fact_id, fact_type, subject_ref, predicate, object_value, valid_from_ms, meta_json "
                    "FROM memory_facts WHERE source_scene_id = ? AND status = 'active' AND fact_type != 'preference'",
                    (sid,),
                )
                if (r['fact_type'], r['object_value']) not in current
            ]
            if not stale:
                continue
            report['stale_scenes'] += 1
            for r in stale:
                report['stale_facts_superseded'] += 1
                if int(r['valid_from_ms']) < week_ago:
                    report['stale_facts_older_than_7d'] += 1
                if len(report['stale_fact_ids_sample']) < 20:
                    report['stale_fact_ids_sample'].append(str(r['fact_id']))
                if dry_run:
                    continue
                meta = {
                    **_load_meta(r['meta_json']), 'superseded_reason': 'scene_rerun',
                    'superseded_by_l2_cache_key': str(base_l2['l2_cache_key']), 'backfill': True,
                }
                con.execute(
                    "UPDATE memory_facts SET status='superseded', valid_to_ms=?, meta_json=?, updated_at_ms=? "
                    'WHERE fact_id=?',
                    (ts_now, json.dumps(meta, ensure_ascii=False), ts_now, r['fact_id']),
                )
                sem_schema.upsert_fact_fts(
                    con, r['fact_id'], r['fact_type'], r['subject_ref'], r['predicate'], r['object_value'],
                    status='superseded',
                )
            restored.update(restore_superseded_victims(
                con, [str(r['fact_id']) for r in stale], reason='superseder_scene_rerun:backfill', now_ms=ts_now,
                dry_run=dry_run,
            ))

        misfired: list[tuple[str, str, str]] = []
        for e in con.execute(
            'SELECT e.edge_id, s.*, d.fact_id AS d_fact_id FROM memory_edges e '
            'JOIN memory_facts s ON s.fact_id = e.src_ref JOIN memory_facts d ON d.fact_id = e.dst_ref '
            "WHERE e.edge_type = 'supersedes' AND s.source_scene_id IS NOT NULL AND d.source_scene_id IS NOT NULL "
            'AND s.source_scene_id != d.source_scene_id ORDER BY e.edge_id'
        ).fetchall():
            old = con.execute('SELECT * FROM memory_facts WHERE fact_id = ?', (e['d_fact_id'],)).fetchone()
            if scene_ids and e['source_scene_id'] not in scene_ids and old['source_scene_id'] not in scene_ids:
                continue
            rel, _, _ = classify_fact_relation(_fact_as_written_now(old), _fact_as_written_now(e))
            if rel == 'supersedes':
                continue
            misfired.append((str(e['edge_id']), str(e['fact_id']), str(old['fact_id'])))
            if len(report['misfired_edges_sample']) < 20:
                report['misfired_edges_sample'].append({
                    'superseder': str(e['fact_id']), 'victim': str(old['fact_id']), 'now_judged': rel,
                    'sim': round(_bigram_jaccard(str(old['object_value']), str(e['object_value'])), 3),
                })
        report['misfired_supersedes_edges'] = len(misfired)
        victims = _find_restorable_victims(
            con, [(src, dst) for _, src, dst in misfired], speaker_map=speaker_map, scene_cache={},
        )
        restored.update(str(v['fact_id']) for v in victims)
        if not dry_run:
            _restore_victims(con, victims, reason='misfired_supersedes:backfill', now_ms=ts_now)
            for edge_id, _, _ in misfired:
                con.execute('DELETE FROM memory_edges WHERE edge_id = ?', (edge_id,))
        report['facts_restored'] = len(restored)
        report['restored_fact_ids_sample'] = sorted(restored)[:20]

        if not scene_ids and rfts.has_table(con, 'vocab_candidates'):
            for r in con.execute(
                'SELECT candidate_id, canonical_term FROM vocab_candidates '
                "WHERE status IN ('candidate', 'pending_review')"
            ).fetchall():
                if l2.is_valid_vocab_term(str(r['canonical_term'] or '')):
                    continue
                report['vocab_archived'] += 1
                report['vocab_archived_terms'].append(str(r['canonical_term']))
                if not dry_run:
                    con.execute(
                        "UPDATE vocab_candidates SET status='archived', updated_at_ms=? WHERE candidate_id=?",
                        (ts_now, r['candidate_id']),
                    )

        for sid in requeue_scene_ids or []:
            row = con.execute(
                'SELECT scene_type, has_user_commentary, lifecycle FROM l1_scenes WHERE scene_id = ?', (sid,),
            ).fetchone()
            if row is None or row['lifecycle'] == 'tombstoned':
                report['requeued_scenes'].append({'scene_id': sid, 'queued': False, 'reason': 'missing_or_tombstoned'})
                continue
            mode = l2.base_extraction_mode(row['scene_type'], row['has_user_commentary'])
            jid = None if dry_run else sdb.enqueue_job(
                con, job_type='l2_extract', target_key=sid, priority=5, payload={'extraction_mode': mode},
            )
            report['requeued_scenes'].append(
                {'scene_id': sid, 'queued': not dry_run, 'job_id': jid, 'extraction_mode': mode},
            )

        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise
    return report


def _fact_as_written_now(row: sqlite3.Row) -> dict[str, Any]:
    """A stored fact with its `fact_key` recomputed by the current `compute_fact_key`, for re-judging old edges."""
    fact = {**dict(row), 'meta': _load_meta(row['meta_json'])}
    scope = fact['meta'].get('scope') or str(row['predicate'] or '').split(':', 1)[-1]
    fact['fact_key'] = compute_fact_key(row['fact_type'], row['subject_ref'], scope, row['object_value'])
    return fact


def query_memory_facts(
    con: sqlite3.Connection,
    *,
    query: str | None = None,
    subject: str | None = None,
    fact_type: str | None = None,
    status: str = 'active',
    as_of_ms: int | None = None,
    from_ms: int | None = None,
    to_ms: int | None = None,
    include_history: bool = False,
    include_withdrawn: bool = True,
    limit: int = 50,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    embedder: Any = None,
    min_vec_score: float = svec.DEFAULT_MIN_SCORE,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Query bi-temporal `memory_facts` cleanly on RO or RW connections.

    `from_ms` / `to_ms` bound when a fact became valid. `include_withdrawn=False` leaves out retracted facts and
    the old wording a re-run of the same scene replaced (superseded without a successor): neither is a change of mind.
    """
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    if not rfts.has_table(con, 'memory_facts'):
        return {'ok': True, 'tz': tz_mode, 'tz_label': tz_label, 'count': 0, 'facts': []}

    where: list[str] = []
    params: list[Any] = []
    join_fts = ''
    # conditions that hold for keyword hits and vector hits alike
    scope_where: list[str] = []
    scope_params: list[Any] = []

    def scope(cond: str, *values: Any) -> None:
        scope_where.append(cond)
        scope_params.extend(values)

    if from_ms is not None:
        scope('mf.valid_from_ms >= ?', int(from_ms))
    if to_ms is not None:
        scope('mf.valid_from_ms < ?', int(to_ms))
    if not include_withdrawn:
        scope("mf.status != 'retracted' AND NOT (mf.status = 'superseded' AND mf.superseded_by IS NULL)")
    if fact_type:
        scope('mf.fact_type = ?', fact_type)
    if subject:
        sub_pat = subject.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        scope(
            "(lower(mf.subject_ref) LIKE lower(?) ESCAPE '\\' OR lower(mf.object_value) LIKE lower(?) ESCAPE '\\' "
            "OR mf.subject_ref IN (SELECT speaker_ref FROM speaker_registry "
            "WHERE lower(display_name) LIKE lower(?) ESCAPE '\\'))",
            *[f'%{sub_pat}%'] * 3,
        )
    if exclude_scene_ids:
        scope(
            "COALESCE(mf.source_scene_id, '') NOT IN (SELECT value FROM json_each(?))",
            json.dumps(sorted(exclude_scene_ids)),
        )

    qtext = (query or '').strip()
    if qtext and rfts.has_table(con, 'memory_facts_fts'):
        has_unindexed = rfts.query_has_unindexed_chars(qtext)
        fts_expr, like_terms = rfts.build_fts_query(qtext)
        fts_ready = con.execute('SELECT 1 FROM memory_facts_fts LIMIT 1').fetchone() is not None
        use_fts = not has_unindexed and fts_expr is not None and fts_ready
        if use_fts:
            join_fts = 'JOIN memory_facts_fts f ON f.rowid = mf.rowid'
            where.append('memory_facts_fts MATCH ?')
            params.append(fts_expr)
            for term in like_terms:
                if rfts.is_single_cjk_token(term):
                    where.append(f'{sem_schema.FACT_TEXT_SQL} LIKE lower(?)')
                    params.append(f'%{term}%')
        else:
            pat = qtext.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            where.append(f"{sem_schema.FACT_TEXT_SQL} LIKE lower(?) ESCAPE '\\'")
            params.append(f'%{pat}%')
    elif qtext:
        pat = qtext.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        where.append(f"{sem_schema.FACT_TEXT_SQL} LIKE lower(?) ESCAPE '\\'")
        params.append(f'%{pat}%')

    if as_of_ms is not None:
        t_as = int(as_of_ms)
        where.append('mf.valid_from_ms <= ?')
        params.append(t_as)
        where.append('(mf.valid_to_ms IS NULL OR mf.valid_to_ms > ?)')
        params.append(t_as)
        where.append("mf.status != 'retracted'")
    elif not include_history and status != 'all':
        where.append('mf.status = ?')
        params.append(status)

    where += scope_where
    params += scope_params
    where_sql = f"WHERE {' AND '.join(where)}" if where else ''
    order_sql = 'ORDER BY mf.valid_from_ms DESC, mf.recorded_at_ms DESC LIMIT ?'
    params.append(int(limit))

    sql = f'SELECT mf.* FROM memory_facts mf {join_fts} {where_sql} {order_sql}'
    rows = con.execute(sql, params).fetchall()

    vec_scores: dict[str, float] = {}
    if qtext and as_of_ms is None and status in ('active', 'all'):
        vec_hits = svec.search_vectors(
            con,
            qtext,
            entity_type='memory_fact',
            limit=max(int(limit), 20),
            min_score=min_vec_score,
            exclude_scene_ids=exclude_scene_ids,
            embedder=embedder,
            cfg=cfg,
        )
        seen_fids = {str(r['fact_id']) for r in rows}
        add_ids: list[str] = []
        for vh in vec_hits:
            fid = str(vh['entity_id'])
            vec_scores[fid] = float(vh['score'])
            if fid not in seen_fids:
                add_ids.append(fid)
        if add_ids:
            ph = ','.join('?' * len(add_ids))
            v_where = ' AND '.join([f'mf.fact_id IN ({ph})', "mf.status = 'active'", *scope_where])
            extra_rows = {
                str(r['fact_id']): r
                for r in con.execute(f'SELECT mf.* FROM memory_facts mf WHERE {v_where}', [*add_ids, *scope_params])
            }
            rows = [*rows, *(extra_rows[fid] for fid in add_ids if fid in extra_rows)][: int(limit)]

    speaker_map = sdb.load_speaker_map(con)
    facts: list[dict[str, Any]] = []
    for r in rows:
        try:
            ev = json.loads(r['evidence_json'] or '[]')
        except ValueError:
            ev = []
        meta = _load_meta(r['meta_json'])
        sref = str(r['subject_ref'])
        facts.append({
            'fact_id': r['fact_id'],
            'fact_key': r['fact_key'],
            'fact_type': r['fact_type'],
            'subject_ref': sref,
            'subject_name': sdb.speaker_name(sref, speaker_map),
            'predicate': r['predicate'],
            'object_value': r['object_value'],
            'valid_from_ms': int(r['valid_from_ms']),
            'valid_to_ms': int(r['valid_to_ms']) if r['valid_to_ms'] is not None else None,
            'valid_from_iso': rq.fmt_iso_tz(int(r['valid_from_ms']), tz),
            'valid_to_iso': rq.fmt_iso_tz(int(r['valid_to_ms']), tz) if r['valid_to_ms'] is not None else None,
            'recorded_at_ms': int(r['recorded_at_ms']),
            'superseded_by': r['superseded_by'],
            'status': r['status'],
            'confidence': float(r['confidence']),
            **fact_trust(r['confidence'], meta),
            'privacy_scope': r['privacy_scope'],
            'source_scene_id': r['source_scene_id'],
            'source_item_id': r['source_item_id'],
            'evidence': ev,
            'meta': meta,
        })
    if as_of_ms is None and not include_history:
        # Default retrieval: reviewed and auto-tier facts first; unverified candidates keep their order after them
        facts.sort(key=lambda f: _TRUST_RANK[f['trust']])

    return {
        'ok': True,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'status': status,
        'as_of_ms': as_of_ms,
        'count': len(facts),
        'facts': facts,
    }
