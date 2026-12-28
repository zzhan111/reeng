"""semantic_query.py — strictly read-only queries for L1 scenes, L2 extractions, commitments, and vocab.

Safe to use with SQLite connections opened via reeng_query.open_ro() (`?mode=ro` + `PRAGMA query_only=ON`).
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import unicodedata
from typing import Any

import reeng_fts as rfts
import reeng_query as rq

from . import l2_engine as l2
from . import l3_engine as l3
from . import schema as sem_schema
from . import semantic_db as sdb
from . import semantic_vec as svec


def _has_semantic_tables(con: sqlite3.Connection) -> bool:
    return rfts.has_table(con, 'l1_scenes') and rfts.has_table(con, 'l2_extractions')


def resolve_scene_redirect(con: sqlite3.Connection, scene_id: str) -> str:
    """Follow l1_scene_redirects chain safely (with cycle guard)."""
    if not rfts.has_table(con, 'l1_scene_redirects'):
        return scene_id
    cur_id = str(scene_id)
    seen = {cur_id}
    for _ in range(16):
        row = con.execute('SELECT to_scene_id FROM l1_scene_redirects WHERE from_scene_id = ?', (cur_id,)).fetchone()
        if row is None:
            return cur_id
        nxt = str(row[0])
        if nxt in seen:
            return cur_id
        seen.add(nxt)
        cur_id = nxt
    return cur_id


def query_day_scenes(
    con: sqlite3.Connection,
    date_str: str,
    *,
    hide_media_noise: bool = True,
    tz_mode: str = 'display',
    cfg: dict | None = None,
) -> dict[str, Any]:
    """Return all non-tombstoned scenes intersecting calendar day `date_str`."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    day_start = dt.datetime.strptime(date_str, '%Y-%m-%d').replace(tzinfo=tz)
    day_end = day_start + dt.timedelta(days=1)
    utc_from = int(day_start.timestamp() * 1000)
    utc_to = int(day_end.timestamp() * 1000)

    if not _has_semantic_tables(con):
        return {
            'ok': True, 'date': date_str, 'tz': tz_mode, 'tz_label': tz_label, 'tz_offset_min': off_min,
            'count': 0, 'hidden_media_noise_count': 0, 'scenes': [],
        }

    speaker_map = sdb.load_speaker_map(con)
    rows = con.execute(
        "SELECT * FROM l1_scenes WHERE lifecycle != 'tombstoned' AND end_ms >= ? AND start_ms < ? "
        "ORDER BY start_ms ASC",
        (utc_from, utc_to),
    ).fetchall()

    scenes: list[dict[str, Any]] = []
    hidden_cnt = 0
    for r in rows:
        sd = dict(r)
        l2_proj = sdb.load_projected_scene(con, sd['scene_id'], speaker_map)
        has_notes = bool(l2_proj and l2_proj.get('has_media_notes'))
        is_exempt_media = bool(sd['has_user_commentary']) or has_notes
        is_noise_or_plain_media = (
            sd['scene_type'] == 'ambient_noise'
            or (sd['scene_type'] == 'media_consumption' and not is_exempt_media)
        )
        if hide_media_noise and is_noise_or_plain_media:
            hidden_cnt += 1
            continue

        s_ms, e_ms = int(sd['start_ms']), int(sd['end_ms'])
        scenes.append({
            'scene_id': sd['scene_id'],
            'primary_date': sd['primary_date'],
            'start_ms': s_ms,
            'end_ms': e_ms,
            'start_iso': rq.fmt_iso_tz(s_ms, tz),
            'end_iso': rq.fmt_iso_tz(e_ms, tz),
            'speech_ms': int(sd['speech_ms']),
            'spans_midnight': bool(sd['spans_midnight']),
            'lifecycle': sd['lifecycle'],
            'tx_state': sd['tx_state'],
            'scene_type': sd['scene_type'],
            'scene_type_confidence': float(sd['scene_type_confidence']),
            'media_subtype': sd['media_subtype'],
            'has_user_commentary': bool(sd['has_user_commentary']),
            'has_media_notes': has_notes,
            'title': l2_proj.get('title') if l2_proj else None,
            'topics': l2_proj.get('topics') if l2_proj else [],
            'extraction_status': l2_proj.get('extraction_status') if l2_proj else None,
            'summary_bullets_count': len(l2_proj.get('summary_bullets') or []) if l2_proj else 0,
            'decisions_count': len(l2_proj.get('decisions') or []) if l2_proj else 0,
            'commitments_count': len(l2_proj.get('commitments') or []) if l2_proj else 0,
            'action_items_count': len(l2_proj.get('action_items') or []) if l2_proj else 0,
            'open_questions_count': len(l2_proj.get('open_questions') or []) if l2_proj else 0,
            'commentary_notes_count': len(l2_proj.get('commentary_notes') or []) if l2_proj else 0,
        })

    return {
        'ok': True,
        'date': date_str,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'hide_media_noise': hide_media_noise,
        'hidden_media_noise_count': hidden_cnt,
        'count': len(scenes),
        'scenes': scenes,
    }


def query_scene_detail(
    con: sqlite3.Connection,
    scene_id: str,
    *,
    include_utterances: bool = True,
    tz_mode: str = 'display',
    cfg: dict | None = None,
) -> dict[str, Any]:
    """Return full L1 + L2 projected detail for a scene (transparently following l1_scene_redirects)."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    if not _has_semantic_tables(con):
        return {'ok': False, 'error': 'semantic schema not initialized'}

    resolved_id = resolve_scene_redirect(con, scene_id)
    row = con.execute('SELECT * FROM l1_scenes WHERE scene_id = ?', (resolved_id,)).fetchone()
    if row is None:
        return {'ok': False, 'error': f'scene not found: {scene_id}'}

    sd = dict(row)
    speaker_map = sdb.load_speaker_map(con)
    l2_proj = sdb.load_projected_scene(con, resolved_id, speaker_map)

    utts_out: list[dict[str, Any]] = []
    if include_utterances:
        for ur in con.execute(
            'SELECT u.utterance_id, u.device_id, u.channel, u.start_ms, u.end_ms, u.ts_precision, '
            'u.text_clean, u.audio_events_json, su.local_idx, su.track_role, su.effective_speaker_ref, '
            'su.speaker_interpolated '
            'FROM l1_scene_utterances su JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
            'WHERE su.scene_id = ? ORDER BY su.local_idx ASC',
            (resolved_id,),
        ):
            ref = str(ur['effective_speaker_ref'] or 'spk:unknown')
            disp = (speaker_map.get(ref) or {}).get('display_name') or sdb.default_speaker_label(ref) or ref
            utts_out.append({
                'local_idx': int(ur['local_idx']),
                'utterance_id': ur['utterance_id'],
                'device_id': ur['device_id'],
                'channel': ur['channel'],
                'track_role': ur['track_role'],
                'start_ms': int(ur['start_ms']),
                'end_ms': int(ur['end_ms']),
                'start_iso': rq.fmt_iso_tz(int(ur['start_ms']), tz),
                'speaker_ref': ref,
                'speaker_name': disp,
                'speaker_interpolated': bool(ur['speaker_interpolated']),
                'text': ur['text_clean'],
            })

    s_ms, e_ms = int(sd['start_ms']), int(sd['end_ms'])
    return {
        'ok': True,
        'requested_scene_id': scene_id,
        'scene_id': resolved_id,
        'redirected': resolved_id != scene_id,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'scene': {
            'scene_id': resolved_id,
            'primary_date': sd['primary_date'],
            'start_ms': s_ms,
            'end_ms': e_ms,
            'start_iso': rq.fmt_iso_tz(s_ms, tz),
            'end_iso': rq.fmt_iso_tz(e_ms, tz),
            'speech_ms': int(sd['speech_ms']),
            'spans_midnight': bool(sd['spans_midnight']),
            'lifecycle': sd['lifecycle'],
            'tx_state': sd['tx_state'],
            'scene_type': sd['scene_type'],
            'scene_type_confidence': float(sd['scene_type_confidence']),
            'media_subtype': sd['media_subtype'],
            'media_ingest_path': sd['media_ingest_path'],
            'has_user_commentary': bool(sd['has_user_commentary']),
            'meta': json.loads(sd['meta_json'] or '{}'),
            'governance': json.loads(sd['governance_json'] or '{}'),
            'sub_windows': json.loads(sd['sub_windows_json'] or '[]'),
        },
        'l2': l2_proj,
        'utterances': utts_out,
    }


def query_commitments_radar(
    con: sqlite3.Connection,
    *,
    direction: str = 'all',
    status: str = 'open',
    person: str | None = None,
    about: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    include_action_items: bool = True,
    limit: int | None = 50,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    tz_mode: str = 'display',
    cfg: dict | None = None,
) -> dict[str, Any]:
    """Query commitments & action items across scenes ('who owes me / what I owe'), newest scene first.

    `about` keeps the items whose text, scene title or scene topics contain it. `limit` caps each of the two lists;
    None returns everything.
    """
    cfg = cfg or rq.load_ro_config()
    _, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    if not _has_semantic_tables(con):
        return {'ok': True, 'count': 0, 'commitments': [], 'action_items': []}

    sql = "SELECT * FROM l1_scenes WHERE lifecycle != 'tombstoned'"
    params: list[Any] = []
    if date_from:
        sql += ' AND primary_date >= ?'
        params.append(date_from)
    if date_to:
        sql += ' AND primary_date <= ?'
        params.append(date_to)
    sql += ' ORDER BY start_ms DESC'

    speaker_map = sdb.load_speaker_map(con)
    cmts: list[dict[str, Any]] = []
    acts: list[dict[str, Any]] = []
    p_low = person.strip().lower() if person else None
    a_low = about.strip().lower() if about else ''

    for sd in con.execute(sql, params):
        if limit is not None and len(cmts) >= limit and (len(acts) >= limit or not include_action_items):
            break
        if exclude_scene_ids and sd['scene_id'] in exclude_scene_ids:
            continue
        l2_proj = sdb.load_projected_scene(con, sd['scene_id'], speaker_map)
        if not l2_proj:
            continue
        scn_title = l2_proj.get('title')
        about_scene = a_low in ' '.join([str(scn_title), *map(str, l2_proj.get('topics') or [])]).lower()
        for c in l2_proj.get('commitments') or []:
            if not about_scene and a_low not in str(c.get('what')).lower():
                continue
            if status != 'all' and c.get('status') != status:
                continue
            if direction != 'all' and c.get('direction') != direction:
                continue
            if p_low:
                hay = ' '.join(
                    str(x or '')
                    for x in (c.get('promisor'), c.get('promisee'), c.get('promisor_name'), c.get('promisee_name'))
                ).lower()
                if p_low not in hay:
                    continue
            cmts.append({
                **c,
                'scene_id': sd['scene_id'],
                'primary_date': sd['primary_date'],
                'scene_title': scn_title,
                'scene_type': sd['scene_type'],
            })
        if include_action_items:
            for a in l2_proj.get('action_items') or []:
                if not about_scene and a_low not in str(a.get('title')).lower():
                    continue
                if status != 'all' and a.get('status') != status:
                    continue
                if direction == 'i_owe' and not a.get('owner_is_self'):
                    continue
                if direction == 'owed_to_me' and a.get('owner_is_self'):
                    continue
                if p_low:
                    hay = ' '.join(str(x or '') for x in (a.get('owner_ref'), a.get('owner_name'))).lower()
                    if p_low not in hay:
                        continue
                acts.append({
                    **a,
                    'scene_id': sd['scene_id'],
                    'primary_date': sd['primary_date'],
                    'scene_title': scn_title,
                    'scene_type': sd['scene_type'],
                })

    return {
        'ok': True,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'direction': direction,
        'status': status,
        'commitments_count': len(cmts[:limit]),
        'action_items_count': len(acts[:limit]),
        'commitments': cmts[:limit],
        'action_items': acts[:limit],
    }


_L2_TEXTS = (
    ('summary_bullets', 'text'), ('decisions', 'statement'), ('commitments', 'what'), ('action_items', 'title'),
    ('open_questions', 'question'), ('commentary_notes', 'text'),
)


def _excerpt(payload: dict[str, Any], terms: list[str]) -> list[str]:
    """Two lines of an extraction: those with a search term, else the head of its summary."""
    lines = [str(it[key]) for field, key in _L2_TEXTS for it in payload.get(field) or [] if it.get(key)]
    hits = [ln for ln in lines if any(t in ln.lower() for t in terms)]
    return [ln[:120] for ln in (hits or lines)[:2]]


def query_search_l2(
    con: sqlite3.Connection,
    search_text: str,
    *,
    utc_from: int | None = None,
    utc_to: int | None = None,
    limit: int = 50,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    embedder: Any = None,
    min_vec_score: float = svec.DEFAULT_MIN_SCORE,
    tz_mode: str = 'display',
    cfg: dict | None = None,
) -> dict[str, Any]:
    """Search L2 titles/bullets/decisions/commitments/todos/entities via hybrid CJK FTS5 + CPU vector RRF.

    `utc_from` / `utc_to` keep the scenes that overlap the window.
    """
    if not search_text or not search_text.strip():
        raise ValueError('search query must not be empty')
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    if not _has_semantic_tables(con):
        return {'ok': True, 'scope': 'semantic', 'query': search_text, 'count': 0, 'items': []}

    scope_sql = ''
    scope_params: list[Any] = []
    if utc_from is not None:
        scope_sql += ' AND s.end_ms >= ?'
        scope_params.append(int(utc_from))
    if utc_to is not None:
        scope_sql += ' AND s.start_ms < ?'
        scope_params.append(int(utc_to))
    in_window: set[str] | None = None
    if scope_sql:
        in_window = {
            str(r[0])
            for r in con.execute(
                f"SELECT s.scene_id FROM l1_scenes s WHERE s.lifecycle != 'tombstoned'{scope_sql}", scope_params
            )
        }
    if exclude_scene_ids:
        scope_sql += ' AND s.scene_id NOT IN (SELECT value FROM json_each(?))'
        scope_params.append(json.dumps(sorted(exclude_scene_ids)))

    has_unindexed = rfts.query_has_unindexed_chars(search_text)
    fts_expr, like_terms = rfts.build_fts_query(search_text)
    excerpt_terms = [t.lower() for t in like_terms]
    use_fts = not has_unindexed and fts_expr is not None and sem_schema.l2_fts_is_ready(con)

    if use_fts:
        sql = (
            'SELECT s.scene_id, s.primary_date, s.start_ms, s.end_ms, s.scene_type, '
            'l.extraction_mode, l.extraction_status, l.payload_json, bm25(l2_extractions_fts) AS rank '
            'FROM l2_extractions_fts f '
            'JOIN l2_extractions l ON l.rowid = f.rowid '
            'JOIN l1_scenes s ON s.scene_id = l.scene_id '
            f"WHERE f.tokens MATCH ? AND l.is_active = 1 AND s.lifecycle != 'tombstoned'{scope_sql}"
        )
        params: list[Any] = [fts_expr, *scope_params]
        for term in like_terms:
            if rfts.is_single_cjk_token(term):
                sql += ' AND l.payload_json LIKE ?'
                params.append(f'%{term}%')
        sql += ' ORDER BY rank ASC, s.start_ms DESC LIMIT ?'
        params.append(max(int(limit), 20))
    else:
        sql = (
            'SELECT s.scene_id, s.primary_date, s.start_ms, s.end_ms, s.scene_type, '
            'l.extraction_mode, l.extraction_status, l.payload_json, 0.0 AS rank '
            'FROM l2_extractions l '
            'JOIN l1_scenes s ON s.scene_id = l.scene_id '
            f"WHERE l.is_active = 1 AND s.lifecycle != 'tombstoned'{scope_sql}"
        )
        params = [*scope_params]
        q_norm = rfts.normalize_cjk_text(unicodedata.normalize('NFKC', search_text))
        terms = [t for t in q_norm.split() if t] if (has_unindexed or not like_terms) else like_terms
        for term in terms:
            pat = term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            sql += " AND lower(l.payload_json) LIKE lower(?) ESCAPE '\\'"
            params.append(f'%{pat}%')
        sql += ' ORDER BY s.start_ms DESC LIMIT ?'
        params.append(max(int(limit), 20))

    def _row_to_item(
        r: sqlite3.Row, *, fts_score: float = 0.0, vec_score: float | None = None, match_via: str = 'fts'
    ) -> dict[str, Any]:
        try:
            pj = json.loads(r['payload_json'])
        except ValueError:
            pj = {}
        s_ms, e_ms = int(r['start_ms']), int(r['end_ms'])
        it: dict[str, Any] = {
            'item_kind': 'semantic',
            'scene_id': str(r['scene_id']),
            'primary_date': r['primary_date'],
            'start_ms': s_ms,
            'end_ms': e_ms,
            'start_iso': rq.fmt_iso_tz(s_ms, tz),
            'end_iso': rq.fmt_iso_tz(e_ms, tz),
            'scene_type': r['scene_type'],
            'extraction_mode': r['extraction_mode'],
            'extraction_status': r['extraction_status'],
            'title': l2.scene_title(pj),
            'topics': pj.get('topics') or [],
            'excerpt': _excerpt(pj, excerpt_terms),
            'score': round(fts_score, 4),
            'match_via': match_via,
        }
        if vec_score is not None:
            it['vec_score'] = round(vec_score, 4)
        return it

    fts_by_sid: dict[str, dict[str, Any]] = {}
    fts_order: list[str] = []
    for r in con.execute(sql, params):
        sid = str(r['scene_id'])
        if sid in fts_by_sid:
            continue
        fts_by_sid[sid] = _row_to_item(r, fts_score=-float(r['rank']) if use_fts else 1.0, match_via='fts')
        fts_order.append(sid)

    vec_hits = svec.search_vectors(
        con,
        search_text,
        entity_type='l2_scene',
        limit=max(int(limit), 20),
        min_score=min_vec_score,
        exclude_scene_ids=exclude_scene_ids,
        only_scene_ids=in_window,
        embedder=embedder,
        cfg=cfg,
    )
    vec_order: list[str] = []
    vec_scores: dict[str, float] = {}
    missing_sids: list[str] = []
    for vh in vec_hits:
        sid = str(vh['entity_id'])
        vec_order.append(sid)
        vec_scores[sid] = float(vh['score'])
        if sid not in fts_by_sid:
            missing_sids.append(sid)

    hydrated_vec: dict[str, dict[str, Any]] = {}
    if missing_sids:
        ph = ','.join('?' * len(missing_sids))
        for r in con.execute(
            'SELECT s.scene_id, s.primary_date, s.start_ms, s.end_ms, s.scene_type, '
            'l.extraction_mode, l.extraction_status, l.payload_json '
            'FROM l2_extractions l JOIN l1_scenes s ON s.scene_id = l.scene_id '
            f"WHERE l.is_active = 1 AND s.lifecycle != 'tombstoned' AND s.scene_id IN ({ph})",
            missing_sids,
        ):
            sid = str(r['scene_id'])
            hydrated_vec[sid] = _row_to_item(
                r, fts_score=vec_scores.get(sid, 0.0), vec_score=vec_scores.get(sid), match_via='vector'
            )

    rrf_k = 60.0
    fused_scores: dict[str, float] = {}
    for rank_i, sid in enumerate(fts_order, start=1):
        fused_scores[sid] = fused_scores.get(sid, 0.0) + (1.15 / (rrf_k + rank_i))
    for rank_i, sid in enumerate(vec_order, start=1):
        if sid in fts_by_sid or sid in hydrated_vec:
            fused_scores[sid] = fused_scores.get(sid, 0.0) + (1.10 / (rrf_k + rank_i))

    items: list[dict[str, Any]] = []
    for sid, rrf_sc in sorted(fused_scores.items(), key=lambda kv: -kv[1])[: int(limit)]:
        if sid in fts_by_sid:
            it = dict(fts_by_sid[sid])
            if sid in vec_scores:
                it['vec_score'] = round(vec_scores[sid], 4)
                it['match_via'] = 'hybrid'
            it['rrf_score'] = round(rrf_sc, 6)
            items.append(it)
        elif sid in hydrated_vec:
            it = dict(hydrated_vec[sid])
            it['rrf_score'] = round(rrf_sc, 6)
            items.append(it)

    return {
        'ok': True,
        'scope': 'semantic',
        'query': search_text,
        'vector_used': bool(vec_hits),
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'count': len(items),
        'items': items,
    }


def query_scene_speaker_samples(
    con: sqlite3.Connection,
    scene_id: str,
    *,
    samples_per_speaker: int = 4,
    max_chars_per_sample: int = 120,
    max_speakers: int = 10,
    only_unnamed: bool = False,
    filter_complaints: bool = False,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a bounded, representative set of short utterance samples per speaker for identity disambiguation."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    if not _has_semantic_tables(con):
        return {'ok': False, 'error': 'semantic schema not initialized'}

    resolved_id = resolve_scene_redirect(con, scene_id)
    row = con.execute('SELECT * FROM l1_scenes WHERE scene_id = ?', (resolved_id,)).fetchone()
    if row is None:
        return {'ok': False, 'error': f'scene not found: {scene_id}'}

    sd = dict(row)
    speaker_map = sdb.load_speaker_map(con)
    l2_proj = sdb.load_projected_scene(con, resolved_id, speaker_map)

    from . import collaboration as collab

    rows_u = con.execute(
        'SELECT u.start_ms, u.end_ms, u.text_clean, su.local_idx, su.track_role, su.effective_speaker_ref '
        'FROM l1_scene_utterances su JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
        'WHERE su.scene_id = ? ORDER BY su.local_idx ASC',
        (resolved_id,),
    ).fetchall()

    by_spk: dict[str, list[dict[str, Any]]] = {}
    for ur in rows_u:
        if str(ur['track_role'] or '') in ('secondary', 'probable_echo', 'media'):
            continue
        ref = str(ur['effective_speaker_ref'] or 'spk:unknown').strip()
        if not ref or ref == 'spk:unknown':
            continue
        txt = str(ur['text_clean'] or '').strip()
        if not txt:
            continue
        if filter_complaints and collab._is_personal_complaint(txt):
            continue
        by_spk.setdefault(ref, []).append({
            'local_idx': int(ur['local_idx']),
            'start_ms': int(ur['start_ms']),
            'end_ms': int(ur['end_ms']),
            'text': txt,
        })

    clue_tokens = (
        '我', '负责', '这边', '团队', '项目', '觉得', '建议', '确认', '方案', '目标', 'KPI', 'OKR', '绩效', '客户',
        '安排', '计划',
    )
    k_samples = max(1, min(10, int(samples_per_speaker)))
    char_cap = max(40, min(200, int(max_chars_per_sample)))
    spk_cap = max(1, min(20, int(max_speakers)))

    def _score_utt(u: dict[str, Any]) -> float:
        t = u['text']
        n = len(t)
        if n < 4:
            return -10.0 + n * 0.1
        # Prefer concise substantive turns (15..110 chars) with role/context clues
        len_score = min(n, 90) / 30.0
        clue_bonus = sum(0.8 for tok in clue_tokens if tok in t)
        return len_score + min(clue_bonus, 3.2)

    speakers_out: list[dict[str, Any]] = []
    for ref, utts in sorted(by_spk.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        reg = speaker_map.get(ref) or {}
        dname = str(reg.get('display_name') or '').strip() or ('我' if ref == 'spk:self' else None)
        nsrc = str(reg.get('name_source') or ('claimed' if ref == 'spk:self' else 'unregistered'))
        is_self = bool(reg.get('is_self')) or ref == 'spk:self'
        named = bool(dname and (nsrc in ('claimed', 'context_inferred') or is_self))
        if only_unnamed and named:
            continue

        # Spread selection across timeline buckets (early / mid / late) so agent sees role across the whole meeting
        substantive = [u for u in utts if len(u['text']) >= 4] or utts
        n_sub = len(substantive)
        chosen: list[dict[str, Any]] = []
        chosen_idxs: set[int] = set()
        if n_sub <= k_samples:
            chosen = list(substantive)
        else:
            bucket_cnt = min(k_samples, n_sub)
            for b in range(bucket_cnt):
                lo = (b * n_sub) // bucket_cnt
                hi = ((b + 1) * n_sub) // bucket_cnt
                seg = substantive[lo:hi]
                if not seg:
                    continue
                best = max(seg, key=_score_utt)
                chosen.append(best)
                chosen_idxs.add(best['local_idx'])
            if len(chosen) < k_samples:
                rem = sorted(
                    (u for u in substantive if u['local_idx'] not in chosen_idxs),
                    key=_score_utt,
                    reverse=True,
                )
                chosen.extend(rem[: k_samples - len(chosen)])
            chosen.sort(key=lambda u: u['start_ms'])

        speech_ms = sum(max(0, u['end_ms'] - u['start_ms']) for u in utts)
        speakers_out.append({
            'speaker_ref': ref,
            'display_name': dname,
            'named': named,
            'is_self': is_self,
            'utterance_count': len(utts),
            'speech_ms': speech_ms,
            'first_iso': rq.fmt_iso_tz(utts[0]['start_ms'], tz),
            'last_iso': rq.fmt_iso_tz(utts[-1]['end_ms'], tz),
            'samples': [
                {
                    'start_iso': rq.fmt_iso_tz(u['start_ms'], tz),
                    'text': (u['text'][:char_cap] + '…') if len(u['text']) > char_cap else u['text'],
                }
                for u in chosen[:k_samples]
            ],
        })
        if len(speakers_out) >= spk_cap:
            break

    return {
        'ok': True,
        'requested_scene_id': scene_id,
        'scene_id': resolved_id,
        'primary_date': sd['primary_date'],
        'start_iso': rq.fmt_iso_tz(int(sd['start_ms']), tz),
        'end_iso': rq.fmt_iso_tz(int(sd['end_ms']), tz),
        'scene_type': sd['scene_type'],
        'title': l2_proj.get('title') if l2_proj else None,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'samples_per_speaker': k_samples,
        'speakers_count': len(speakers_out),
        'speakers': speakers_out,
    }


def query_evidence_context(
    con: sqlite3.Connection,
    *,
    fact_id: str | None = None,
    scene_id: str | None = None,
    utterance_id: str | None = None,
    window_ms: int = 45_000,
    max_chars_per_utterance: int = 300,
    max_bytes: int | None = None,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    filter_complaints: bool = False,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return one scene's L0 utterances within ±window_ms of a fact's evidence or of one utterance.

    Lets a reader check the original wording and context behind an L2/L3 claim. Only utterances of the
    anchor's own scene are returned; scenes in `exclude_scene_ids` are refused before any text is read.
    With `max_bytes`, utterances farthest from the anchors are dropped first; anchors are always kept.
    """
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    if not _has_semantic_tables(con):
        return {'ok': False, 'error': 'semantic schema not initialized'}
    excluded = set(exclude_scene_ids or ())

    fact_out: dict[str, Any] | None = None
    anchor_ids: list[str] = []
    evidence_spans: list[tuple[int, int]] = []
    if fact_id:
        fr = None
        if rfts.has_table(con, 'memory_facts'):
            fr = con.execute('SELECT * FROM memory_facts WHERE fact_id = ?', (str(fact_id),)).fetchone()
        if fr is None:
            raise KeyError(f'fact not found: {fact_id}')
        if not fr['source_scene_id']:
            return {'ok': False, 'fact_id': fr['fact_id'], 'error': 'fact_has_no_scene_evidence'}
        try:
            evidence = json.loads(fr['evidence_json'] or '[]')
        except ValueError:
            evidence = []
        for ev in evidence if isinstance(evidence, list) else []:
            if not isinstance(ev, dict):
                continue
            if ev.get('utterance_id'):
                anchor_ids.append(str(ev['utterance_id']))
            if ev.get('start_ms'):
                evidence_spans.append((int(ev['start_ms']), int(ev.get('end_ms') or ev['start_ms'])))
        fact_out = {
            'fact_id': fr['fact_id'],
            'fact_type': fr['fact_type'],
            'subject_ref': fr['subject_ref'],
            'predicate': fr['predicate'],
            'object_value': fr['object_value'],
            'status': fr['status'],
            'confidence': float(fr['confidence']),
            **l3.fact_trust(fr['confidence'], l3._load_meta(fr['meta_json'])),
        }
        scene_id = str(fr['source_scene_id'])
    elif not (scene_id and utterance_id):
        raise ValueError('reeng_evidence_context needs fact_id, or scene_id together with utterance_id')
    else:
        anchor_ids = [str(utterance_id)]

    resolved_id = resolve_scene_redirect(con, str(scene_id))
    if resolved_id in excluded:
        return {'ok': False, 'blocked': True, 'scene_id': resolved_id, 'error': 'scene_blocked_by_privacy_policy'}
    srow = con.execute(
        'SELECT scene_id, primary_date, start_ms, end_ms, scene_type FROM l1_scenes WHERE scene_id = ?', (resolved_id,),
    ).fetchone()
    if srow is None:
        raise KeyError(f'scene not found: {scene_id}')

    rows = con.execute(
        'SELECT su.local_idx, su.utterance_id, su.track_role, su.effective_speaker_ref, su.speaker_interpolated, '
        'u.start_ms, u.end_ms, u.ts_precision, u.text_clean '
        'FROM l1_scene_utterances su JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
        'WHERE su.scene_id = ? ORDER BY u.start_ms ASC, su.local_idx ASC',
        (resolved_id,),
    ).fetchall()
    anchor_set = set(anchor_ids) & {str(r['utterance_id']) for r in rows}
    if anchor_set:
        spans = [(int(r['start_ms']), int(r['end_ms'])) for r in rows if str(r['utterance_id']) in anchor_set]
        anchor_source = 'utterance'
    elif fact_out is not None and evidence_spans:
        # Evidence utterances were re-segmented since distillation: fall back to their recorded timestamps
        spans = evidence_spans
        anchor_source = 'evidence_timestamps'
    elif fact_out is not None:
        return {'ok': False, 'scene_id': resolved_id, 'fact': fact_out, 'error': 'fact_evidence_not_found_in_scene'}
    else:
        raise KeyError(f'utterance {utterance_id} not found in scene {resolved_id}')

    # Gap to the previous utterance of the scene, so 0 ms hard cuts stay visible after filtering
    prev_end: dict[str, int | None] = {}
    last_end: int | None = None
    for r in rows:
        prev_end[str(r['utterance_id'])] = last_end
        last_end = int(r['end_ms'])

    win = max(0, int(window_ms))
    in_window = [
        r for r in rows
        if str(r['track_role'] or '') != 'probable_echo'
        and any(int(r['end_ms']) >= s - win and int(r['start_ms']) <= e + win for s, e in spans)
    ]
    if excluded and in_window:
        # An utterance shared with a locked scene stays private even inside an open scene
        ph = ','.join('?' * len(in_window))
        shared = {
            str(r[0]) for r in con.execute(
                f'SELECT utterance_id, scene_id FROM l1_scene_utterances WHERE utterance_id IN ({ph})',
                [r['utterance_id'] for r in in_window],
            )
            if str(r[1]) in excluded
        }
        in_window = [r for r in in_window if str(r['utterance_id']) not in shared]

    speaker_map = sdb.load_speaker_map(con)
    from . import collaboration as collab

    anchor_start = min(s for s, _ in spans)
    char_cap = max(1, int(max_chars_per_utterance))
    items: list[dict[str, Any]] = []
    distance: list[int] = []
    for r in in_window:
        s_ms, e_ms = int(r['start_ms']), int(r['end_ms'])
        ref = str(r['effective_speaker_ref'] or 'spk:unknown')
        txt = str(r['text_clean'] or '').strip()
        p_end = prev_end[str(r['utterance_id'])]
        item: dict[str, Any] = {
            'utterance_id': r['utterance_id'],
            'local_idx': int(r['local_idx']),
            'start_iso': rq.fmt_iso_tz(s_ms, tz),
            'end_iso': rq.fmt_iso_tz(e_ms, tz),
            'offset_ms': s_ms - anchor_start,
            'gap_ms_from_prev': None if p_end is None else s_ms - p_end,
            'speaker_ref': ref,
            'speaker_name': (speaker_map.get(ref) or {}).get('display_name'),
            'speaker_interpolated': bool(r['speaker_interpolated']),
            'track_role': r['track_role'],
            'ts_precision': r['ts_precision'],
            'is_anchor': str(r['utterance_id']) in anchor_set,
            'text': txt,
        }
        if filter_complaints and collab._is_personal_complaint(txt):
            item['text'] = None
            item['redacted'] = 'personal_complaint'
        elif len(txt) > char_cap:
            item['text'] = txt[:char_cap] + '…'
            item['text_truncated'] = True
        items.append(item)
        distance.append(0 if item['is_anchor'] else min(max(s - e_ms, s_ms - e, 0) for s, e in spans))

    out: dict[str, Any] = {
        'ok': True,
        'requested_scene_id': scene_id,
        'scene_id': resolved_id,
        'primary_date': srow['primary_date'],
        'scene_type': srow['scene_type'],
        'scene_start_iso': rq.fmt_iso_tz(int(srow['start_ms']), tz),
        'scene_end_iso': rq.fmt_iso_tz(int(srow['end_ms']), tz),
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'fact': fact_out,
        'anchor_source': anchor_source,
        'anchor_utterance_ids': sorted(anchor_set),
        'window_ms': win,
        'window_start_iso': rq.fmt_iso_tz(min(s for s, _ in spans) - win, tz),
        'window_end_iso': rq.fmt_iso_tz(max(e for _, e in spans) + win, tz),
        'notice': 'L0 ASR transcript: may contain recognition errors, sentence cuts, and speaker drift.',
        'truncated': False,
        'dropped_utterances': 0,
        'count': len(items),
        'utterances': items,
    }
    if max_bytes is not None:
        def _size(obj: Any) -> int:
            return len(json.dumps(obj, ensure_ascii=False).encode('utf-8'))

        total = _size(out) + 64  # headroom for the truncated/dropped counters
        drop_order = sorted((i for i, it in enumerate(items) if not it['is_anchor']), key=lambda i: -distance[i])
        dropped: set[int] = set()
        for i in drop_order:
            if total <= int(max_bytes):
                break
            total -= _size(items[i]) + 1
            dropped.add(i)
        if dropped:
            out['utterances'] = [it for i, it in enumerate(items) if i not in dropped]
            out['count'] = len(out['utterances'])
            out['truncated'] = True
            out['dropped_utterances'] = len(dropped)
    return out


def query_speakers(
    con: sqlite3.Connection,
    *,
    only_unnamed: bool = False,
    query: str | None = None,
    limit: int = 50,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """List known & observed speakers (from speaker_registry, l1_scene_utterances, and pending claims)."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    excluded = set(exclude_scene_ids) if exclude_scene_ids else set()

    entries: dict[str, dict[str, Any]] = {}

    if rfts.has_table(con, 'speaker_registry'):
        for r in con.execute(
            'SELECT speaker_ref, display_name, name_source, is_self, calibration_state, updated_at_ms '
            'FROM speaker_registry'
        ):
            ref = str(r['speaker_ref'] or '').strip()
            if not ref or ref == 'spk:unknown':
                continue
            dname = str(r['display_name'] or '').strip() or None
            nsrc = str(r['name_source'] or 'diarization_label')
            named = bool(dname and nsrc in ('claimed', 'context_inferred'))
            entries[ref] = {
                'speaker_ref': ref,
                'display_name': dname,
                'named': named,
                'name_source': nsrc,
                'is_self': bool(r['is_self']) or ref == 'spk:self',
                'calibration_state': str(r['calibration_state'] or 'uncalibrated'),
                'scene_count': 0,
                'utterance_count': 0,
                'last_seen_ms': int(r['updated_at_ms'] or 0),
                'pending_claims_count': 0,
            }

    if rfts.has_table(con, 'l1_scene_utterances') and rfts.has_table(con, 'l1_scenes'):
        scene_sets: dict[str, set[str]] = {}
        for r in con.execute(
            'SELECT su.effective_speaker_ref, su.scene_id, s.end_ms, COUNT(*) AS cnt '
            'FROM l1_scene_utterances su '
            'JOIN l1_scenes s ON s.scene_id = su.scene_id '
            "WHERE s.lifecycle != 'tombstoned' "
            'GROUP BY su.effective_speaker_ref, su.scene_id'
        ):
            ref = str(r['effective_speaker_ref'] or '').strip()
            sid = str(r['scene_id'] or '')
            if not ref or ref == 'spk:unknown' or (excluded and sid in excluded):
                continue
            item = entries.get(ref)
            if item is None:
                item = {
                    'speaker_ref': ref,
                    'display_name': '我' if ref == 'spk:self' else None,
                    'named': ref == 'spk:self',
                    'name_source': 'claimed' if ref == 'spk:self' else 'unregistered',
                    'is_self': ref == 'spk:self',
                    'calibration_state': 'confirmed' if ref == 'spk:self' else 'uncalibrated',
                    'scene_count': 0,
                    'utterance_count': 0,
                    'last_seen_ms': 0,
                    'pending_claims_count': 0,
                }
                entries[ref] = item
            scene_sets.setdefault(ref, set()).add(sid)
            item['utterance_count'] += int(r['cnt'] or 0)
            end_ms = int(r['end_ms'] or 0)
            if end_ms > item['last_seen_ms']:
                item['last_seen_ms'] = end_ms
        for ref, sids in scene_sets.items():
            entries[ref]['scene_count'] = len(sids)

    if rfts.has_table(con, 'speaker_claim_candidates'):
        for r in con.execute(
            "SELECT speaker_ref, COUNT(*) AS cnt FROM speaker_claim_candidates WHERE status = 'pending' "
            "GROUP BY speaker_ref"
        ):
            ref = str(r['speaker_ref'] or '').strip()
            if not ref or ref == 'spk:unknown':
                continue
            item = entries.get(ref)
            if item is None:
                item = {
                    'speaker_ref': ref,
                    'display_name': None,
                    'named': False,
                    'name_source': 'unregistered',
                    'is_self': ref == 'spk:self',
                    'calibration_state': 'uncalibrated',
                    'scene_count': 0,
                    'utterance_count': 0,
                    'last_seen_ms': 0,
                    'pending_claims_count': 0,
                }
                entries[ref] = item
            item['pending_claims_count'] = int(r['cnt'] or 0)

    # A ReEng-owned ref (spk:wincl:<n> / spk:mobile:...) whose alias already redirects it to someone else
    # (e.g. an approved voice claim) is not a separate speaker any more: hide it.
    redirected: set[str] = set()
    if rfts.has_table(con, 'speaker_aliases'):
        for r in con.execute('SELECT raw_speaker_key, speaker_ref FROM speaker_aliases'):
            rk, tgt = str(r[0] or ''), str(r[1] or '')
            src = rk if rk.startswith('spk:') else f'spk:{rk}'
            if src.startswith(('spk:wincl:', 'spk:mobile:')) and tgt and tgt != src:
                redirected.add(src)

    q_low = query.strip().lower() if query and query.strip() else None
    filtered: list[dict[str, Any]] = []
    for item in entries.values():
        if only_unnamed and item['named']:
            continue
        if item['speaker_ref'] in redirected:
            continue
        if q_low:
            hay = f"{item['speaker_ref']} {item.get('display_name') or ''}".lower()
            if q_low not in hay:
                continue
        last_ms = int(item.pop('last_seen_ms', 0) or 0)
        item['last_seen_iso'] = rq.fmt_iso_tz(last_ms, tz) if last_ms > 0 else None
        item['_sort_ts'] = last_ms
        filtered.append(item)

    filtered.sort(
        key=lambda x: (
            -int(x['pending_claims_count']),
            -int(x['scene_count']),
            -int(x['_sort_ts']),
            str(x['speaker_ref']),
        )
    )
    cap = max(1, int(limit))
    out_items = filtered[:cap]
    for it in out_items:
        it.pop('_sort_ts', None)

    return {
        'ok': True,
        'only_unnamed': bool(only_unnamed),
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'total_matching': len(filtered),
        'count': len(out_items),
        'speakers': out_items,
    }


def query_vocab_candidates(
    con: sqlite3.Connection,
    *,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    if not rfts.has_table(con, 'vocab_candidates'):
        return {'ok': True, 'count': 0, 'candidates': []}
    sql = 'SELECT * FROM vocab_candidates'
    params: list[Any] = []
    if status:
        sql += ' WHERE status = ?'
        params.append(status)
    sql += ' ORDER BY score DESC, last_seen_ms DESC LIMIT ?'
    params.append(int(limit))
    rows = [dict(r) for r in con.execute(sql, params)]
    return {'ok': True, 'count': len(rows), 'candidates': rows}


def query_semantic_status(con: sqlite3.Connection) -> dict[str, Any]:
    if not _has_semantic_tables(con):
        return {'ok': True, 'initialized': False}

    def q(s: str) -> int:
        return int(con.execute(s).fetchone()[0])

    by_type = {
        r[0]: int(r[1])
        for r in con.execute(
            "SELECT scene_type, COUNT(*) FROM l1_scenes WHERE lifecycle != 'tombstoned' GROUP BY scene_type"
        )
    }
    by_life = {r[0]: int(r[1]) for r in con.execute('SELECT lifecycle, COUNT(*) FROM l1_scenes GROUP BY lifecycle')}
    jobs = {r[0]: int(r[1]) for r in con.execute('SELECT status, COUNT(*) FROM job_queue GROUP BY status')}
    l2_by_status = {
        r[0]: int(r[1])
        for r in con.execute(
            'SELECT extraction_status, COUNT(*) FROM l2_extractions WHERE is_active = 1 GROUP BY extraction_status'
        )
    }
    emb_by_type = (
        {
            r[0]: int(r[1])
            for r in con.execute('SELECT entity_type, COUNT(*) FROM semantic_embeddings GROUP BY entity_type')
        }
        if rfts.has_table(con, 'semantic_embeddings')
        else {}
    )
    return {
        'ok': True,
        'initialized': True,
        'scenes_total': q("SELECT COUNT(*) FROM l1_scenes WHERE lifecycle != 'tombstoned'"),
        'scenes_by_type': by_type,
        'scenes_by_lifecycle': by_life,
        'l2_active_total': q('SELECT COUNT(*) FROM l2_extractions WHERE is_active = 1'),
        'l2_by_status': l2_by_status,
        'l2_fts_count': q('SELECT COUNT(*) FROM l2_extractions_fts')
        if rfts.has_table(con, 'l2_extractions_fts')
        else 0,
        'jobs_by_status': jobs,
        'user_overrides': q('SELECT COUNT(*) FROM user_overrides'),
        'vocab_candidates': q('SELECT COUNT(*) FROM vocab_candidates')
        if rfts.has_table(con, 'vocab_candidates')
        else 0,
        'vocab_approved': q("SELECT COUNT(*) FROM vocab_candidates WHERE status IN ('approved', 'pinned')")
        if rfts.has_table(con, 'vocab_candidates')
        else 0,
        'l3_eligible': q('SELECT COUNT(*) FROM v_l3_eligible_scenes')
        if rfts.has_table(con, 'v_l3_eligible_scenes')
        else 0,
        'memory_facts_active': q("SELECT COUNT(*) FROM memory_facts WHERE status = 'active'")
        if rfts.has_table(con, 'memory_facts')
        else 0,
        'memory_facts_superseded': q("SELECT COUNT(*) FROM memory_facts WHERE status = 'superseded'")
        if rfts.has_table(con, 'memory_facts')
        else 0,
        'memory_facts_fts_count': q('SELECT COUNT(*) FROM memory_facts_fts')
        if rfts.has_table(con, 'memory_facts_fts')
        else 0,
        'memory_edges': q('SELECT COUNT(*) FROM memory_edges') if rfts.has_table(con, 'memory_edges') else 0,
        'speaker_claims_pending': q("SELECT COUNT(*) FROM speaker_claim_candidates WHERE status = 'pending'")
        if rfts.has_table(con, 'speaker_claim_candidates')
        else 0,
        'embeddings_total': sum(emb_by_type.values()),
        'embeddings_by_type': emb_by_type,
    }
