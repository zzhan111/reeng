"""collaboration.py — Sanitized team minutes, evidence-backed briefings, and vocab feedback loop.

Enforces hard privacy barriers on cross-team exports:
- Never exports `declined_must_purge`, `local_private_lock`, `regulated_restricted`,
  `ambient_noise`, `media_consumption`, or private IM/solo scenes unless explicitly promoted.
- Strips 100% of raw `quote_exact` verbatim excerpts from team derivatives.
- Scrubs inline secrets (`reeng_screen._scrub_secrets`), local filesystem paths,
  and personal complaint/side-chat remarks.
- Briefings (`pre_meeting`, `morning`, `daily`) are strictly read-only (`?mode=ro` safe).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from typing import Any

import reeng_fts as rfts
import reeng_query as rq
import reeng_screen as rss

from . import l3_engine as l3
from . import schema as sem_schema
from . import semantic_query as sq
from .ulid import new_ulid

_PERSONAL_COMPLAINT_RE = re.compile(
    r'(?i)(吐槽|私下说|别往外传|不要外传|别告诉|个人觉得太烂|真坑|傻[逼比x]|私聊说|私下抱怨|受不了了)'
)
_ABS_POSIX_PATH_RE = re.compile(r'(?:^|(?<=\s))/(?:home|Users|tmp|var|etc|opt|mnt)/[^\s"\'<>|]+')


def _now_ms() -> int:
    return int(time.time() * 1000)


def _scrub_export_text(text: str | None) -> str:
    s = str(text or '').strip()
    if not s:
        return ''
    s = rss._scrub_secrets(s)
    s = rss._ABS_WIN_PATH_RE.sub('[path]', s)
    s = _ABS_POSIX_PATH_RE.sub('[path]', s)
    return re.sub(r'[ \t]{2,}', ' ', s).strip()


def _is_personal_complaint(text: str | None) -> bool:
    return bool(text and _PERSONAL_COMPLAINT_RE.search(text))


def _sanitize_evidence_anchors(refs: list[dict[str, Any]], tz: dt.tzinfo) -> list[dict[str, Any]]:
    """Keep only quote-free timestamp anchors for team-shareable derivatives."""
    out: list[dict[str, Any]] = []
    for r in refs or []:
        if not isinstance(r, dict):
            continue
        s_ms = int(r.get('start_ms') or 0)
        e_ms = int(r.get('end_ms') or s_ms)
        out.append({
            'time_range': f"{rq.fmt_iso_tz(s_ms, tz)[11:19]}-{rq.fmt_iso_tz(e_ms, tz)[11:19]}",
            'start_ms': s_ms,
            'end_ms': e_ms,
            'quote_hash': r.get('quote_hash'),
        })
    return out


# ---------------------------------------------------------------------------
# Team Minutes Sanitization, Shareable Promotion & Export
# ---------------------------------------------------------------------------


def _clear_quotes_in_l2(payload: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy projected/raw L2 payload with every `quote_exact` cleared to None."""
    cloned = json.loads(json.dumps(payload, ensure_ascii=False))
    for key in (
        'summary_bullets', 'decisions', 'commitments', 'action_items', 'open_questions', 'commentary_notes', 'entities',
    ):
        for item in cloned.get(key) or []:
            if isinstance(item, dict):
                for ev in item.get('evidence_refs') or []:
                    if isinstance(ev, dict) and 'quote_exact' in ev:
                        ev['quote_exact'] = None
    return cloned


def promote_scene_shareable(
    con: sqlite3.Connection,
    scene_id: str,
    *,
    notice_status: str = 'disclosed_system',
) -> dict[str, Any]:
    """Safely mark an eligible scene as `L2_shareable_derivative` with all quotes stripped."""
    if notice_status not in ('not_required_solo', 'disclosed_verbal', 'disclosed_system', 'explicit_consent'):
        raise ValueError(f'invalid shareable notice_status: {notice_status!r}')
    sem_schema.ensure_semantic_schema(con)
    srow = con.execute('SELECT * FROM l1_scenes WHERE scene_id = ?', (scene_id,)).fetchone()
    if srow is None:
        raise KeyError(f'scene not found: {scene_id}')
    try:
        gov = json.loads(srow['governance_json'] or '{}')
    except ValueError:
        gov = {}
    consent = gov.get('consent') or {}
    if consent.get('notice_status') == 'declined_must_purge':
        raise PermissionError('cannot promote declined_must_purge scene')
    if consent.get('capture_context') == 'regulated_restricted':
        raise PermissionError('cannot promote regulated_restricted scene')
    if gov.get('local_private_lock'):
        raise PermissionError('cannot promote scene with local_private_lock=True')

    l2_row = con.execute(
        "SELECT * FROM l2_extractions WHERE scene_id = ? AND is_active = 1 "
        "AND extraction_status IN ('ok','commentary_only') LIMIT 1",
        (scene_id,),
    ).fetchone()
    if l2_row is None:
        raise RuntimeError(f'no eligible active L2 extraction for scene {scene_id}')

    t_now = _now_ms()
    gov['privacy_class'] = 'L2_shareable_derivative'
    consent['notice_status'] = notice_status
    consent['updated_at_ms'] = t_now
    gov['consent'] = consent

    try:
        payload = json.loads(l2_row['payload_json'] or '{}')
    except ValueError:
        payload = {}
    clean_payload = _clear_quotes_in_l2(payload)
    clean_payload['title'] = _scrub_export_text(clean_payload.get('title'))
    for b in clean_payload.get('summary_bullets') or []:
        b['text'] = _scrub_export_text(b.get('text'))
    for d in clean_payload.get('decisions') or []:
        d['statement'] = _scrub_export_text(d.get('statement'))
        if d.get('rationale'):
            d['rationale'] = _scrub_export_text(d.get('rationale'))
    for c in clean_payload.get('commitments') or []:
        c['what'] = _scrub_export_text(c.get('what'))
    for a in clean_payload.get('action_items') or []:
        a['title'] = _scrub_export_text(a.get('title'))
    clean_payload['governance'] = gov
    deriv_hash = 'sha256:' + hashlib.sha256(
        json.dumps(clean_payload, sort_keys=True, ensure_ascii=False).encode('utf-8')
    ).hexdigest()
    clean_payload['l3_handoff'] = {
        'exportable': True,
        'blocked_reasons': [],
        'derivative_ready': True,
        'derivative_hash': deriv_hash,
    }

    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        con.execute(
            "UPDATE l1_scenes SET governance_json=?, lifecycle='edited', updated_at_ms=? WHERE scene_id=?",
            (json.dumps(gov, ensure_ascii=False), t_now, scene_id),
        )
        con.execute(
            'UPDATE l2_extractions SET payload_json=?, l3_exportable=1 WHERE scene_id=? AND l2_cache_key=?',
            (json.dumps(clean_payload, ensure_ascii=False), scene_id, l2_row['l2_cache_key']),
        )
        ovr_id = new_ulid('ovr_', ts_ms=t_now)
        con.execute(
            'INSERT INTO user_overrides (override_id, target_scene_id, op_type, payload_json, origin_device, '
            'created_at_ms, applied_at_ms, reverted_by) '
            "VALUES (?, ?, 'override_governance', ?, 'collaboration', ?, ?, NULL)",
            (
                ovr_id,
                scene_id,
                json.dumps(
                    {'privacy_class': 'L2_shareable_derivative', 'notice_status': notice_status}, ensure_ascii=False
                ),
                t_now,
                t_now,
            ),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    return {'ok': True, 'scene_id': scene_id, 'l3_exportable': True, 'derivative_hash': deriv_hash}


def sanitize_scene_for_team_export(
    con: sqlite3.Connection,
    scene_id: str,
    *,
    allow_private_scenes: bool = False,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Produce a sanitized, zero-quote, zero-secret team derivative for one scene."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, _ = rq.resolve_tz(tz_mode, cfg)
    detail = sq.query_scene_detail(con, scene_id, include_utterances=False, tz_mode=tz_mode, cfg=cfg)
    if not detail.get('ok'):
        return {'ok': False, 'scene_id': scene_id, 'blocked': True, 'blocked_reasons': ['scene_not_found']}

    sc = detail['scene']
    l2_proj = detail.get('l2')
    gov = sc.get('governance') or {}
    consent = gov.get('consent') or {}
    privacy_class = str(gov.get('privacy_class') or 'L2_private_structured')
    st = str(sc.get('scene_type') or '')

    blocked: list[str] = []
    if consent.get('notice_status') == 'declined_must_purge':
        blocked.append('consent_declined_must_purge')
    if consent.get('capture_context') == 'regulated_restricted':
        blocked.append('regulated_restricted')
    if gov.get('local_private_lock'):
        blocked.append('local_private_lock')
    if st in ('ambient_noise', 'media_consumption'):
        blocked.append(f'scene_type_{st}')
    elif (
        st in ('in_person_chat', 'solo_memo')
        and not allow_private_scenes
        and privacy_class != 'L2_shareable_derivative'
    ):
        blocked.append(f'private_scene_{st}')
    if l2_proj is None:
        blocked.append('missing_l2_extraction')

    if blocked:
        return {
            'ok': False,
            'scene_id': detail['scene_id'],
            'blocked': True,
            'blocked_reasons': blocked,
        }

    title = _scrub_export_text(l2_proj.get('title') or sc.get('scene_type'))
    topics = [
        _scrub_export_text(t)
        for t in (l2_proj.get('topics') or [])
        if _scrub_export_text(t) and not _is_personal_complaint(t)
    ]

    bullets: list[dict[str, Any]] = []
    for b in l2_proj.get('summary_bullets') or []:
        txt = b.get('text') or ''
        if _is_personal_complaint(txt):
            continue
        clean_t = _scrub_export_text(txt)
        if clean_t:
            bullets.append({'text': clean_t, 'anchors': _sanitize_evidence_anchors(b.get('evidence_refs') or [], tz)})

    decisions: list[dict[str, Any]] = []
    for d in l2_proj.get('decisions') or []:
        if d.get('display_tier') == 'suppressed' or _is_personal_complaint(d.get('statement')):
            continue
        clean_s = _scrub_export_text(d.get('statement'))
        if clean_s:
            decisions.append({
                'statement': clean_s,
                'rationale': _scrub_export_text(d.get('rationale')) or None,
                'scope': _scrub_export_text(d.get('scope')) or None,
                'anchors': _sanitize_evidence_anchors(d.get('evidence_refs') or [], tz),
            })

    commitments: list[dict[str, Any]] = []
    for c in l2_proj.get('commitments') or []:
        if c.get('status') in ('dismissed', 'superseded') or c.get('display_tier') == 'suppressed':
            continue
        if _is_personal_complaint(c.get('what')):
            continue
        clean_w = _scrub_export_text(c.get('what'))
        if clean_w:
            commitments.append({
                'promisor': c.get('promisor_name') or c.get('promisor'),
                'promisee': c.get('promisee_name') or c.get('promisee'),
                'what': clean_w,
                'due_iso': c.get('due_iso') or c.get('due_raw'),
                'status': c.get('status') or 'open',
                'anchors': _sanitize_evidence_anchors(c.get('evidence_refs') or [], tz),
            })

    action_items: list[dict[str, Any]] = []
    for a in l2_proj.get('action_items') or []:
        if a.get('status') in ('dismissed', 'superseded') or a.get('display_tier') == 'suppressed':
            continue
        if _is_personal_complaint(a.get('title')):
            continue
        clean_a = _scrub_export_text(a.get('title'))
        if clean_a:
            action_items.append({
                'title': clean_a,
                'owner': a.get('owner_name') or a.get('owner_ref'),
                'due_iso': a.get('due_iso') or a.get('due_raw'),
                'priority': a.get('priority_hint') or 'normal',
                'status': a.get('status') or 'open',
                'anchors': _sanitize_evidence_anchors(a.get('evidence_refs') or [], tz),
            })

    open_questions: list[dict[str, Any]] = []
    for q in l2_proj.get('open_questions') or []:
        if _is_personal_complaint(q.get('question')):
            continue
        clean_q = _scrub_export_text(q.get('question'))
        if clean_q:
            open_questions.append({
                'question': clean_q,
                'anchors': _sanitize_evidence_anchors(q.get('evidence_refs') or [], tz),
            })

    participants = [
        {
            'name': p.get('display_name') or p.get('speaker_ref'),
            'role_hint': p.get('role_hint'),
        }
        for p in (l2_proj.get('participants') or [])
        if (p.get('display_name') or p.get('speaker_ref')) not in ('spk:unknown', '说话人待定')
    ]

    return {
        'ok': True,
        'blocked': False,
        'scene_id': detail['scene_id'],
        'primary_date': sc['primary_date'],
        'start_iso': sc['start_iso'],
        'end_iso': sc['end_iso'],
        'tz_label': tz_label,
        'scene_type': st,
        'derived_privacy_class': 'L2_shareable_derivative',
        'title': title,
        'topics': topics,
        'participants': participants,
        'summary_bullets': bullets,
        'decisions': decisions,
        'commitments': commitments,
        'action_items': action_items,
        'open_questions': open_questions,
    }


def _render_minutes_markdown(items: list[dict[str, Any]]) -> str:
    if not items:
        return '# 团队脱敏会议纪要\n\n（无可导出场景）\n'
    parts: list[str] = ['# 团队脱敏会议纪要\n']
    for it in items:
        parts.append(f"## {it['title']}")
        parts.append(f"- 时间：{it['start_iso']} ~ {it['end_iso']}（{it['tz_label']}） | 类型：`{it['scene_type']}`")
        if it['participants']:
            pnames = '、'.join(str(p['name']) for p in it['participants'])
            parts.append(f'- 参会：{pnames}')
        if it['topics']:
            parts.append(f"- 议题：{' / '.join(it['topics'])}")
        if it['summary_bullets']:
            parts.append('\n### 核心摘要')
            for b in it['summary_bullets']:
                parts.append(f"- {b['text']}")
        if it['decisions']:
            parts.append('\n### 关键决定')
            for d in it['decisions']:
                parts.append(f"- {d['statement']}")
        if it['commitments'] or it['action_items']:
            parts.append('\n### 待办与承诺')
            for c in it['commitments']:
                due = f"（截止：{c['due_iso']}）" if c.get('due_iso') else ''
                parts.append(
                    f"- [{c['status']}] **{c['promisor'] or '未指明'}** → {c.get('promisee') or '团队'}："
                    f"{c['what']}{due}"
                )
            for a in it['action_items']:
                due = f"（截止：{a['due_iso']}）" if a.get('due_iso') else ''
                parts.append(f"- [{a['status']}] 负责人 **{a.get('owner') or '待定'}**：{a['title']}{due}")
        if it['open_questions']:
            parts.append('\n### 待确认问题')
            for q in it['open_questions']:
                parts.append(f"- {q['question']}")
        parts.append('')
    return '\n'.join(parts).strip() + '\n'


def export_team_minutes(
    con: sqlite3.Connection,
    *,
    scene_ids: list[str] | None = None,
    date: str | None = None,
    fmt: str = 'markdown',
    allow_private_scenes: bool = False,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export sanitized, zero-leak meeting minutes in Markdown or DingTalk Doc format."""
    if not rfts.has_table(con, 'l1_scenes'):
        return {'ok': True, 'exported_count': 0, 'blocked_count': 0, 'minutes': [], 'blocked': [], 'markdown': ''}

    target_ids: list[str] = []
    if scene_ids:
        target_ids = list(scene_ids)
    else:
        where = ["lifecycle IN ('sealed', 'edited')"]
        params: list[Any] = []
        if date:
            where.append('primary_date = ?')
            params.append(date)
        rows = con.execute(
            f"SELECT scene_id FROM l1_scenes WHERE {' AND '.join(where)} ORDER BY start_ms ASC",
            params,
        ).fetchall()
        target_ids = [str(r[0]) for r in rows]

    minutes: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for sid in target_ids:
        res = sanitize_scene_for_team_export(
            con, sid, allow_private_scenes=allow_private_scenes, tz_mode=tz_mode, cfg=cfg,
        )
        if res.get('blocked'):
            blocked.append({'scene_id': res['scene_id'], 'reasons': res.get('blocked_reasons') or []})
        else:
            minutes.append(res)

    md_text = _render_minutes_markdown(minutes)
    out: dict[str, Any] = {
        'ok': True,
        'format': fmt,
        'exported_count': len(minutes),
        'blocked_count': len(blocked),
        'minutes': minutes,
        'blocked': blocked,
        'markdown': md_text,
    }
    if fmt == 'dingtalk_doc':
        out['dingtalk_doc'] = {
            'doc_title': f"团队会议纪要（{date or (minutes[0]['primary_date'] if minutes else '最新')}）",
            'body_markdown': md_text,
            'sections': [
                {
                    'heading': m['title'],
                    'time_window': f"{m['start_iso']} ~ {m['end_iso']}",
                    'decisions_count': len(m['decisions']),
                    'todos_count': len(m['action_items']) + len(m['commitments']),
                }
                for m in minutes
            ],
        }
    return out


# ---------------------------------------------------------------------------
# Three Evidence-Backed Briefings (?mode=ro Safe)
# ---------------------------------------------------------------------------


# The reports put `markdown` first: a client with a size limit gets the result in pages, in the order of the keys


def commitment_text(commitment: dict[str, Any]) -> str:
    """One line: who promised whom what, and the deadline when there is one."""
    promisor = commitment.get('promisor_name') or '未指明'
    promisee = commitment.get('promisee_name') or ('我' if commitment.get('direction') == 'owed_to_me' else '未指明')
    due = commitment.get('due_iso') or commitment.get('due_raw')
    return f"{promisor} → {promisee}：{commitment['what']}" + (f' · 截止 {due}' if due else '')


def _fact_text(fact: dict[str, Any]) -> str:
    """The fact, with the person it is about when that is known and the text does not name them."""
    ref, name, text = fact['subject_ref'], fact['subject_name'], fact['object_value']
    named = not ref.startswith('spk:') or ref == 'spk:unknown' or name in text
    return text if named else f'{name}：{text}'


def generate_pre_meeting_brief(
    con: sqlite3.Connection,
    *,
    person: str | None = None,
    project: str | None = None,
    days: int = 30,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Generate a 10-second pre-meeting briefing for a colleague and/or project."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, _ = rq.resolve_tz(tz_mode, cfg)
    ts_now = _now_ms() if now_ms is None else int(now_ms)
    cutoff_ms = ts_now - int(days) * 86_400_000
    date_from = rq.fmt_iso_tz(cutoff_ms, tz)[:10]

    target_label = ' / '.join(x for x in (person, project) if x) or '近期重点'
    active_facts: list[dict[str, Any]] = []
    superseded_changes: list[dict[str, Any]] = []
    open_questions: list[dict[str, Any]] = []

    queries = [x for x in (person, project) if x]
    if not queries:
        queries = [None]
    seen_fids: set[str] = set()
    for q in queries:
        f_res = l3.query_memory_facts(
            con, query=q, include_history=True, include_withdrawn=False, limit=40,
            exclude_scene_ids=exclude_scene_ids, tz_mode=tz_mode, cfg=cfg,
        )
        for f in f_res['facts']:
            if f['fact_id'] in seen_fids:
                continue
            seen_fids.add(f['fact_id'])
            if f['status'] == 'active':
                if f['fact_type'] == 'open_question':
                    open_questions.append(f)
                else:
                    active_facts.append(f)
            elif f['status'] == 'superseded':
                superseded_changes.append(f)

    radar = sq.query_commitments_radar(
        con, person=person, about=None if person else project, status='open', date_from=date_from, limit=25,
        exclude_scene_ids=exclude_scene_ids, tz_mode=tz_mode, cfg=cfg,
    )

    md_lines = [f'# 会前 10 秒简报：{target_label}\n']
    md_lines.append(f'## 未结承诺（共 {len(radar["commitments"])} 条）')
    for c in radar['commitments'][:10]:
        md_lines.append(f"- [{c['direction']}] {commitment_text(c)}（{c['primary_date']}）")

    md_lines.append(f'\n## 现行事实与历史结论（有效 {len(active_facts)} / 已变更 {len(superseded_changes)}）')
    for f in active_facts[:10]:
        md_lines.append(f"- [{f['fact_type']}] {_fact_text(f)}（自 {f['valid_from_iso'][:10]}）")
    for sf in superseded_changes[:5]:
        md_lines.append(
            f"- [已更新旧结论] ~~{sf['object_value']}~~（截至 "
            f"{sf['valid_to_iso'][:10] if sf.get('valid_to_iso') else '已变更'}）"
        )

    if open_questions:
        md_lines.append(f'\n## 待决争议与开放问题（{len(open_questions)} 条）')
        for oq in open_questions[:8]:
            md_lines.append(f"- {oq['object_value']}（{oq['valid_from_iso'][:10]}）")

    return {
        'ok': True,
        'target': target_label,
        'days': days,
        'tz_label': tz_label,
        'markdown': '\n'.join(md_lines).strip() + '\n',
        'open_commitments': radar['commitments'],
        'open_action_items': radar['action_items'],
        'active_facts': active_facts,
        'superseded_changes': superseded_changes,
        'open_questions': open_questions,
    }


# Hardly any promise is ever ticked off, so the overdue ones pile up: after this many days they are only counted
_OVERDUE_LISTED_DAYS = 14


def generate_morning_radar(
    con: sqlite3.Connection,
    *,
    date: str | None = None,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate morning commitments radar (overdue, due today, upcoming 7d + pending reviews)."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, _ = rq.resolve_tz(tz_mode, cfg)
    target_date = date or dt.datetime.fromtimestamp(_now_ms() / 1000.0, tz=tz).strftime('%Y-%m-%d')
    d_today = dt.date.fromisoformat(target_date)
    d_week = (d_today + dt.timedelta(days=7)).isoformat()
    d_listed = (d_today - dt.timedelta(days=_OVERDUE_LISTED_DAYS)).isoformat()

    # No limit: what is overdue sits in the oldest scenes, which a newest-first limit cuts off
    radar = sq.query_commitments_radar(
        con, status='open', limit=None, exclude_scene_ids=exclude_scene_ids, tz_mode=tz_mode, cfg=cfg,
    )
    overdue: list[dict[str, Any]] = []
    due_today: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    undated: list[dict[str, Any]] = []
    long_overdue = 0

    for c in radar['commitments']:
        diso = (c.get('due_iso') or '')[:10]
        if len(diso) == 10 and diso[4] == '-':
            if diso < d_listed:
                long_overdue += 1
            elif diso < target_date:
                overdue.append(c)
            elif diso == target_date:
                due_today.append(c)
            elif diso <= d_week:
                upcoming.append(c)
        else:
            undated.append(c)

    claims_pending = int(
        con.execute("SELECT COUNT(*) FROM speaker_claim_candidates WHERE status = 'pending'").fetchone()[0]
    ) if rfts.has_table(con, 'speaker_claim_candidates') else 0
    vocab_pending = (
        int(
            con.execute(
                "SELECT COUNT(*) FROM vocab_candidates WHERE status IN ('candidate', 'pending_review')"
            ).fetchone()[0]
        )
        if rfts.has_table(con, 'vocab_candidates')
        else 0
    )

    lines = [f'# 晨间承诺雷达 · {target_date}（{tz_label}）\n']
    collapsed = f'（超过 {_OVERDUE_LISTED_DAYS} 天的 {long_overdue} 条已收起）' if long_overdue else ''
    lines.append(
        f'- 已逾期：{len(overdue)}{collapsed} | 今日到期：{len(due_today)} | 近7日待办：{len(upcoming)} | '
        f'无明确截止日：{len(undated)}'
    )
    lines.append(f'- 待认领说话人候选：{claims_pending} | 待审核热词候选：{vocab_pending}\n')
    for label, bucket in (('已逾期', overdue), ('今日到期', due_today), ('近7日即将到期', upcoming)):
        if bucket:
            lines.append(f'## {label}')
            for c in bucket[:15]:
                lines.append(f"- [{c['direction']}] {commitment_text(c)}")

    return {
        'ok': True,
        'date': target_date,
        'tz_label': tz_label,
        'markdown': '\n'.join(lines).strip() + '\n',
        'overdue': overdue,
        'long_overdue_total': long_overdue,
        'due_today': due_today,
        'upcoming_7d': upcoming,
        # The newest of what has no date: the radar is about what is due, and the rest is in the commitments radar
        'undated': undated[:20],
        'undated_total': len(undated),
        'open_action_items': radar['action_items'][:20],
        'open_action_items_total': len(radar['action_items']),
        'pending_speaker_claims': claims_pending,
        'pending_vocab_candidates': vocab_pending,
    }


# What a day decided and promised goes before its open questions, which are half of the facts
_FACT_ORDER = {'decision': 0, 'commitment': 1, 'action_item': 2, 'open_question': 4}


def generate_daily_report(
    con: sqlite3.Connection,
    *,
    date: str | None = None,
    days: int = 1,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    include_screen: bool = True,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate an evidence-backed daily/weekly work report combining scenes, L3 facts, and screen activity."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, _ = rq.resolve_tz(tz_mode, cfg)
    end_date = date or dt.datetime.fromtimestamp(_now_ms() / 1000.0, tz=tz).strftime('%Y-%m-%d')
    d_end = dt.date.fromisoformat(end_date)
    dates = [(d_end - dt.timedelta(days=offset)).isoformat() for offset in range(max(1, int(days)) - 1, -1, -1)]
    excluded = exclude_scene_ids or frozenset()

    work_scenes: list[dict[str, Any]] = []
    screen_apps: list[dict[str, Any]] = []
    for dstr in dates:
        day_res = (
            sq.query_day_scenes(con, dstr, hide_media_noise=True, tz_mode=tz_mode, cfg=cfg)
            if rfts.has_table(con, 'l1_scenes')
            else {'scenes': []}
        )
        for s in day_res.get('scenes') or []:
            if s['scene_id'] not in excluded and s['extraction_status'] != 'skipped_noise':
                work_scenes.append(s)
        if include_screen:
            scr_res = (
                rq.query_screen_summary(con, dstr, tz_mode=tz_mode, cfg=cfg)
                if rfts.has_table(con, 'l0_screen_spans')
                else {'apps': []}
            )
            screen_apps.extend(scr_res.get('apps') or [])

    d0_ms = int(dt.datetime.strptime(dates[0], '%Y-%m-%d').replace(tzinfo=tz).timestamp() * 1000)
    d1_ms = int(
        (dt.datetime.strptime(dates[-1], '%Y-%m-%d').replace(tzinfo=tz) + dt.timedelta(days=1)).timestamp() * 1000
    )
    facts = l3.query_memory_facts(
        con, status='all', from_ms=d0_ms, to_ms=d1_ms, include_withdrawn=False, limit=100_000,
        exclude_scene_ids=exclude_scene_ids, tz_mode=tz_mode, cfg=cfg,
    )['facts']
    facts.sort(key=lambda f: _FACT_ORDER.get(f['fact_type'], 3))
    radar = sq.query_commitments_radar(
        con, status='open', date_from=dates[0], date_to=dates[-1], limit=None,
        exclude_scene_ids=exclude_scene_ids, tz_mode=tz_mode, cfg=cfg,
    )

    app_totals: dict[str, int] = {}
    for a in screen_apps:
        app_totals[a['app_name']] = app_totals.get(a['app_name'], 0) + int(a['span_count'])
    top_apps = sorted(app_totals.items(), key=lambda x: x[1], reverse=True)[:8]

    label = end_date if len(dates) == 1 else f'{dates[0]} ~ {dates[-1]}'
    lines = [f'# 有据工作{"日报" if len(dates) == 1 else "周报"} · {label}（{tz_label}）\n']
    lines.append(
        f'- 有效工作场景：{len(work_scenes)} | 沉淀记忆事实：{len(facts)} | 新增未结承诺：{len(radar["commitments"])}\n'
    )
    lines.append('## 会议与沟通进展')
    for s in work_scenes:
        counts = (('决定', s['decisions_count']), ('承诺', s['commitments_count']), ('待办', s['action_items_count']))
        found = ' · '.join(f'{word} {n}' for word, n in counts if n)
        lines.append(
            f"- `{s['start_iso'][11:16]}-{s['end_iso'][11:16]}` **{s['title'] or s['scene_type']}**"
            f"（{found + ' | ' if found else ''}`{s['scene_id']}`）"
        )
    if facts:
        lines.append('\n## 关键事实与变更')
        for f in facts[:15]:
            tag = '已更新旧版' if f['status'] == 'superseded' else f['status']
            lines.append(f"- [{f['fact_type']}/{tag}] {_fact_text(f)}")
    if top_apps:
        lines.append('\n## 桌面工作轨迹（已脱敏统计）')
        lines.append('- ' + '、'.join(f'{app} ({cnt}段)' for app, cnt in top_apps))

    return {
        'ok': True,
        'period': label,
        'dates': dates,
        'tz_label': tz_label,
        'markdown': '\n'.join(lines).strip() + '\n',
        'open_commitments': radar['commitments'][:40],
        'open_commitments_total': len(radar['commitments']),
        'open_action_items': radar['action_items'][:40],
        'open_action_items_total': len(radar['action_items']),
        'work_scenes': work_scenes,
        'top_screen_apps': [{'app_name': a, 'spans': c} for a, c in top_apps],
        'recent_facts': facts[:80],
        'facts_total': len(facts),
    }


# ---------------------------------------------------------------------------
# Vocab Feedback Loop (approve/reject/pin -> L2 & ASR hotwords)
# ---------------------------------------------------------------------------


def load_approved_hotwords(con: sqlite3.Connection, *, limit: int = 30) -> dict[str, Any]:
    """Load approved/pinned terms and replacement rules cleanly (?mode=ro safe)."""
    if not rfts.has_table(con, 'vocab_candidates'):
        return {'bias_terms': [], 'replace_rules': []}
    rows = con.execute(
        "SELECT canonical_term, kind, rule_mode, surface_variant, status, score "
        "FROM vocab_candidates WHERE status IN ('approved', 'pinned') "
        "ORDER BY CASE status WHEN 'pinned' THEN 0 ELSE 1 END, score DESC, occurrence_count DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    bias_terms: list[str] = []
    replace_rules: list[dict[str, str]] = []
    for r in rows:
        term = str(r['canonical_term'] or '').strip()
        surf = str(r['surface_variant'] or '').strip()
        if term and term not in bias_terms:
            bias_terms.append(term)
        if r['rule_mode'] == 'replace_rule' and surf and term and surf != term:
            replace_rules.append({'surface': surf, 'canonical': term})
    return {'bias_terms': bias_terms, 'replace_rules': replace_rules}


def review_vocab_candidate(
    con: sqlite3.Connection,
    candidate_id_or_term: str,
    *,
    action: str,
    canonical_term: str | None = None,
    surface_variant: str | None = None,
) -> dict[str, Any]:
    """Approve, reject, pin, or archive a vocab_candidates row."""
    status_map = {
        'approve': 'approved',
        'approved': 'approved',
        'reject': 'rejected',
        'rejected': 'rejected',
        'pin': 'pinned',
        'pinned': 'pinned',
        'archive': 'archived',
        'archived': 'archived',
    }
    if action not in status_map:
        raise ValueError(f'unsupported vocab review action: {action!r}')
    sem_schema.ensure_semantic_schema(con)
    target_status = status_map[action]
    t_now = _now_ms()

    row = con.execute(
        'SELECT * FROM vocab_candidates WHERE candidate_id = ? OR canonical_term = ? ORDER BY score DESC LIMIT 1',
        (candidate_id_or_term, candidate_id_or_term),
    ).fetchone()
    if row is None:
        raise KeyError(f'vocab candidate not found: {candidate_id_or_term}')

    new_term = canonical_term.strip() if canonical_term else row['canonical_term']
    new_surf = surface_variant.strip() if surface_variant is not None else row['surface_variant']
    new_mode = 'replace_rule' if new_surf else row['rule_mode']

    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        con.execute(
            "UPDATE vocab_candidates SET status=?, canonical_term=?, surface_variant=?, rule_mode=?, "
            "sync_state='pending_restart', updated_at_ms=? WHERE candidate_id=?",
            (target_status, new_term, new_surf, new_mode, t_now, row['candidate_id']),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    return {
        'ok': True,
        'candidate_id': row['candidate_id'],
        'canonical_term': new_term,
        'rule_mode': new_mode,
        'surface_variant': new_surf,
        'status': target_status,
    }


def export_approved_hotwords(
    con: sqlite3.Connection,
    *,
    output_path: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Export approved/pinned hotwords & ASR replace_rules atomically to JSON and mark synced."""
    sem_schema.ensure_semantic_schema(con)
    hw = load_approved_hotwords(con, limit=limit)
    payload = {
        'schema_version': 'hotwords.v1',
        'generated_at_ms': _now_ms(),
        **hw,
    }
    if output_path:
        parent = os.path.dirname(os.path.abspath(output_path))
        os.makedirs(parent, exist_ok=True)
        fd, tmp_p = tempfile.mkstemp(prefix='.hw_', suffix='.json', dir=parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_p, output_path)
        finally:
            if os.path.exists(tmp_p):
                os.remove(tmp_p)

    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        cur = con.execute(
            "UPDATE vocab_candidates SET sync_state='synced', updated_at_ms=? "
            "WHERE status IN ('approved', 'pinned') AND sync_state != 'synced'",
            (_now_ms(),),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    return {
        'ok': True,
        'bias_terms_count': len(hw['bias_terms']),
        'replace_rules_count': len(hw['replace_rules']),
        'marked_synced': cur.rowcount,
        'output_path': output_path,
        **hw,
    }
