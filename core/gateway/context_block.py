"""context_block.py — Sub-250ms ?mode=ro CJK token-budgeted Context Block Bus with 4-table RRF recall.

Fuses hits from `memory_facts_fts`, `l2_extractions_fts`, `l0_utterances_fts`, and `l0_screen_fts`
using Reciprocal Rank Fusion (RRF), plus persona & open commitments anchors, packing strictly within
`budget_tokens` using CJK-aware token estimation.
"""
from __future__ import annotations

import json
import sqlite3
import time
import unicodedata
from typing import Any

import reeng_fts as rfts
import reeng_query as rq
from semantic import collaboration as collab
from semantic import digital_twin as twin
from semantic import l2_engine as l2
from semantic import l3_engine as l3
from semantic import schema as sem_schema
from semantic import semantic_db as sdb
from semantic import semantic_query as sq
from semantic import semantic_vec as svec

_RRF_K = 60.0
_SOURCE_WEIGHTS = {
    'memory_fact': 1.25,
    'vec_memory_fact': 1.20,
    'l2_scene': 1.15,
    'vec_l2_scene': 1.10,
    'l0_utterance': 1.00,
    'vec_l0_utterance': 0.90,
    'l0_screen': 0.85,
}
# Unverified L3 facts (confirm tier, never reviewed) rank below reviewed/auto facts and L2/L0 evidence
_UNVERIFIED_FACT_FACTOR = 0.5
_VEC_BASE_SOURCE = {
    'vec_memory_fact': 'memory_fact',
    'vec_l2_scene': 'l2_scene',
    'vec_l0_utterance': 'l0_utterance',
}


def _safe_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _table_nonempty(con: sqlite3.Connection, table_name: str) -> bool:
    if not rfts.has_table(con, table_name):
        return False
    return con.execute(f'SELECT 1 FROM {table_name} LIMIT 1').fetchone() is not None


def _like_terms_from_query(query: str, like_terms: list[str], has_unindexed: bool) -> list[str]:
    if not has_unindexed and like_terms:
        return [t for t in like_terms if t]
    q_norm = rfts.normalize_cjk_text(unicodedata.normalize('NFKC', twin._sanitize_query_text(query)))
    return [t for t in q_norm.split() if t]


def _run_two_stage_fts(
    con: sqlite3.Connection,
    fts_sql_builder: Any,
    exact_expr: str | None,
    relaxed_expr: str | None,
    limit: int,
) -> list[sqlite3.Row]:
    if exact_expr:
        sql, params = fts_sql_builder(exact_expr, True)
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()
        if rows:
            return rows
    if relaxed_expr:
        sql, params = fts_sql_builder(relaxed_expr, False)
        params.append(int(limit))
        return con.execute(sql, params).fetchall()
    return []


_FACT_COLUMNS = (
    'mf.fact_id, mf.fact_type, mf.predicate, mf.object_value, mf.valid_from_ms, mf.source_scene_id, mf.confidence, '
    'mf.meta_json, COALESCE((SELECT sr.display_name FROM speaker_registry sr WHERE sr.speaker_ref = mf.subject_ref), '
    'mf.subject_ref) AS subject'
)


def _recall_memory_facts(
    con: sqlite3.Connection,
    query: str,
    exact_expr: str | None,
    relaxed_expr: str | None,
    like_terms: list[str],
    has_unindexed: bool,
    limit: int,
    tz: Any,
) -> list[dict[str, Any]]:
    if not _table_nonempty(con, 'memory_facts'):
        return []
    use_fts = (
        not has_unindexed
        and (exact_expr is not None or relaxed_expr is not None)
        and _table_nonempty(con, 'memory_facts_fts')
    )
    if use_fts:
        def _build(expr: str, apply_likes: bool) -> tuple[str, list[Any]]:
            sql = (
                f'SELECT {_FACT_COLUMNS}, bm25(memory_facts_fts) AS rank '
                'FROM memory_facts_fts f '
                'JOIN memory_facts mf ON mf.rowid = f.rowid '
                "WHERE f.tokens MATCH ? AND mf.status = 'active'"
            )
            params: list[Any] = [expr]
            if apply_likes:
                for t in like_terms:
                    if rfts.is_single_cjk_token(t):
                        sql += f' AND {sem_schema.FACT_TEXT_SQL} LIKE lower(?)'
                        params.append(f'%{t}%')
            sql += ' ORDER BY rank ASC, mf.valid_from_ms DESC LIMIT ?'
            return sql, params

        rows = _run_two_stage_fts(con, _build, exact_expr, relaxed_expr, limit)
    else:
        params = []
        sql = (
            f'SELECT {_FACT_COLUMNS}, 0.0 AS rank '
            'FROM memory_facts mf '
            "WHERE mf.status = 'active'"
        )
        for t in _like_terms_from_query(query, like_terms, has_unindexed):
            pat = t.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            sql += f" AND {sem_schema.FACT_TEXT_SQL} LIKE lower(?) ESCAPE '\\'"
            params.append(f'%{pat}%')
        sql += ' ORDER BY mf.valid_from_ms DESC LIMIT ?'
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()

    return [_fact_item(r, tz) for r in rows]


def _fact_item(r: sqlite3.Row, tz: Any) -> dict[str, Any]:
    """Recall item for one memory_fact; its text carries the trust tag so readers can tell candidates from facts."""
    ts_ms = int(r['valid_from_ms'] or 0)
    conf = float(r['confidence'] or 0.0)
    trust = l3.fact_trust(conf, _safe_json(r['meta_json'], {}))
    tag = l3.fact_trust_tag(trust, conf)
    subject = sdb.default_speaker_label(r['subject']) or r['subject']
    return {
        'source': 'memory_fact',
        'id': str(r['fact_id']),
        'scene_id': r['source_scene_id'],
        'ts_ms': ts_ms,
        'ts_iso': rq.fmt_iso_tz(ts_ms, tz) if ts_ms else '',
        'title': f"{r['fact_type']}:{r['predicate']}",
        'text': f"[{r['fact_type']}|{tag}] {subject} {r['predicate']}: {r['object_value']}",
        'confidence': conf,
        **trust,
    }


def _recall_l2_scenes(
    con: sqlite3.Connection,
    query: str,
    exact_expr: str | None,
    relaxed_expr: str | None,
    like_terms: list[str],
    has_unindexed: bool,
    limit: int,
    tz: Any,
    scene_id: str | None = None,
) -> list[dict[str, Any]]:
    if not _table_nonempty(con, 'l2_extractions'):
        return []
    use_fts = (
        not has_unindexed and (exact_expr is not None or relaxed_expr is not None) and sem_schema.l2_fts_is_ready(con)
    )
    scene_filter = ' AND s.scene_id = ?' if scene_id else ''
    if use_fts:
        def _build(expr: str, apply_likes: bool) -> tuple[str, list[Any]]:
            sql = (
                'SELECT s.scene_id, s.start_ms, s.scene_type, l.payload_json, bm25(l2_extractions_fts) AS rank '
                'FROM l2_extractions_fts f '
                'JOIN l2_extractions l ON l.rowid = f.rowid '
                'JOIN l1_scenes s ON s.scene_id = l.scene_id '
                "WHERE f.tokens MATCH ? AND l.is_active = 1 AND s.lifecycle != 'tombstoned'" + scene_filter
            )
            params: list[Any] = [expr]
            if scene_id:
                params.append(scene_id)
            if apply_likes:
                for t in like_terms:
                    if rfts.is_single_cjk_token(t):
                        sql += ' AND l.payload_json LIKE ?'
                        params.append(f'%{t}%')
            sql += ' ORDER BY rank ASC, s.start_ms DESC LIMIT ?'
            return sql, params

        rows = _run_two_stage_fts(con, _build, exact_expr, relaxed_expr, limit)
    else:
        params = []
        sql = (
            'SELECT s.scene_id, s.start_ms, s.scene_type, l.payload_json, 0.0 AS rank '
            'FROM l2_extractions l '
            'JOIN l1_scenes s ON s.scene_id = l.scene_id '
            "WHERE l.is_active = 1 AND s.lifecycle != 'tombstoned'" + scene_filter
        )
        if scene_id:
            params.append(scene_id)
        for t in _like_terms_from_query(query, like_terms, has_unindexed):
            pat = t.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            sql += " AND lower(l.payload_json) LIKE lower(?) ESCAPE '\\'"
            params.append(f'%{pat}%')
        sql += ' ORDER BY s.start_ms DESC LIMIT ?'
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in rows:
        sid = str(r['scene_id'])
        if sid in seen:
            continue
        seen.add(sid)
        pj = _safe_json(r['payload_json'], {})
        title = l2.scene_title(pj) or f"{r['scene_type']} scene"
        bullets = [str(b.get('text') or '') for b in (pj.get('summary_bullets') or [])[:2] if b.get('text')]
        summary = ' ; '.join(bullets) if bullets else ', '.join(str(t) for t in (pj.get('topics') or [])[:4])
        ts_ms = int(r['start_ms'] or 0)
        out.append({
            'source': 'l2_scene',
            'id': sid,
            'scene_id': sid,
            'ts_ms': ts_ms,
            'ts_iso': rq.fmt_iso_tz(ts_ms, tz) if ts_ms else '',
            'title': title,
            'text': f"{title}: {summary}" if summary else title,
        })
    return out


def _recall_utterances(
    con: sqlite3.Connection,
    query: str,
    exact_expr: str | None,
    relaxed_expr: str | None,
    like_terms: list[str],
    has_unindexed: bool,
    limit: int,
    tz: Any,
    scene_id: str | None = None,
) -> list[dict[str, Any]]:
    if not _table_nonempty(con, 'l0_utterances'):
        return []
    use_fts = (
        not has_unindexed
        and (exact_expr is not None or relaxed_expr is not None)
        and _table_nonempty(con, 'l0_utterances_fts')
    )
    scene_join = (
        'JOIN l1_scene_utterances su ON su.utterance_id = u.utterance_id '
        if (scene_id and rfts.has_table(con, 'l1_scene_utterances'))
        else ''
    )
    scene_where = ' AND su.scene_id = ?' if scene_join else ''
    if use_fts:
        def _build(expr: str, apply_likes: bool) -> tuple[str, list[Any]]:
            sql = (
                'SELECT u.utterance_id, u.start_ms, u.speaker_ref, u.raw_speaker_id, '
                'coalesce(u.text_clean, u.text_raw, \'\') AS body, bm25(l0_utterances_fts) AS rank '
                'FROM l0_utterances_fts f '
                'JOIN l0_utterances u ON u.utterance_id = f.utterance_id '
                f'{scene_join}'
                'WHERE f.tokens MATCH ?' + scene_where
            )
            params: list[Any] = [expr]
            if scene_join:
                params.append(scene_id)
            if apply_likes:
                for t in like_terms:
                    if rfts.is_single_cjk_token(t):
                        sql += " AND coalesce(u.text_clean, u.text_raw, '') LIKE ?"
                        params.append(f'%{t}%')
            sql += ' ORDER BY rank ASC, u.start_ms DESC LIMIT ?'
            return sql, params

        rows = _run_two_stage_fts(con, _build, exact_expr, relaxed_expr, limit)
    else:
        params = []
        sql = (
            'SELECT u.utterance_id, u.start_ms, u.speaker_ref, u.raw_speaker_id, '
            'coalesce(u.text_clean, u.text_raw, \'\') AS body, 0.0 AS rank '
            f'FROM l0_utterances u {scene_join}'
            'WHERE 1=1' + scene_where
        )
        if scene_join:
            params.append(scene_id)
        for t in _like_terms_from_query(query, like_terms, has_unindexed):
            pat = t.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            sql += " AND lower(coalesce(u.text_clean, u.text_raw, '')) LIKE lower(?) ESCAPE '\\'"
            params.append(f'%{pat}%')
        sql += ' ORDER BY u.start_ms DESC LIMIT ?'
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()

    out: list[dict[str, Any]] = []
    speaker_map = sdb.load_speaker_map(con) if rows else {}
    for r in rows:
        ts_ms = int(r['start_ms'] or 0)
        spk = sdb.speaker_name(str(r['speaker_ref'] or r['raw_speaker_id'] or 'spk:unknown'), speaker_map)
        body = str(r['body'] or '').strip()
        if not body:
            continue
        out.append({
            'source': 'l0_utterance',
            'id': str(r['utterance_id']),
            'scene_id': scene_id,
            'ts_ms': ts_ms,
            'ts_iso': rq.fmt_iso_tz(ts_ms, tz) if ts_ms else '',
            'title': spk,
            'text': f"{spk}: {body[:220]}",
        })
    return out


def _recall_screen(
    con: sqlite3.Connection,
    query: str,
    exact_expr: str | None,
    relaxed_expr: str | None,
    like_terms: list[str],
    has_unindexed: bool,
    limit: int,
    tz: Any,
    app_name: str | None = None,
) -> list[dict[str, Any]]:
    if not _table_nonempty(con, 'l0_screen_spans'):
        return []
    use_fts = (
        not has_unindexed
        and (exact_expr is not None or relaxed_expr is not None)
        and _table_nonempty(con, 'l0_screen_fts')
    )
    app_clause = ' AND lower(sp.app_name) = lower(?)' if app_name else ''
    if use_fts:
        def _build(expr: str, apply_likes: bool) -> tuple[str, list[Any]]:
            # Rank first and read the long texts only for the rows that stay
            sql = (
                'SELECT sp.span_id, sp.start_ms, sp.app_name, sp.window_title, '
                "coalesce(sp.text_clean, sp.text_raw, '') AS body, top.rank "
                'FROM (SELECT sp.rowid AS id, bm25(l0_screen_fts) AS rank '
                'FROM l0_screen_fts f JOIN l0_screen_spans sp ON sp.rowid = f.rowid '
                'WHERE f.tokens MATCH ? AND sp.redacted = 0' + app_clause
            )
            params: list[Any] = [expr]
            if app_name:
                params.append(app_name)
            if apply_likes:
                for t in like_terms:
                    if rfts.is_single_cjk_token(t):
                        sql += " AND (sp.window_title LIKE ? OR coalesce(sp.text_clean, sp.text_raw, '') LIKE ?)"
                        params.extend([f'%{t}%', f'%{t}%'])
            sql += (
                ' ORDER BY rank ASC, sp.start_ms DESC LIMIT ?) top '
                'JOIN l0_screen_spans sp ON sp.rowid = top.id ORDER BY top.rank ASC, sp.start_ms DESC'
            )
            return sql, params

        rows = _run_two_stage_fts(con, _build, exact_expr, relaxed_expr, limit)
    else:
        params = []
        sql = (
            'SELECT sp.span_id, sp.start_ms, sp.app_name, sp.window_title, '
            'coalesce(sp.text_clean, sp.text_raw, \'\') AS body, 0.0 AS rank '
            'FROM l0_screen_spans sp WHERE sp.redacted = 0' + app_clause
        )
        if app_name:
            params.append(app_name)
        for t in _like_terms_from_query(query, like_terms, has_unindexed):
            pat = t.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            sql += (
                " AND lower(sp.window_title || ' ' || coalesce(sp.text_clean, sp.text_raw, "
                "'')) LIKE lower(?) ESCAPE '\\'"
            )
            params.append(f'%{pat}%')
        sql += ' ORDER BY sp.start_ms DESC LIMIT ?'
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        ts_ms = int(r['start_ms'] or 0)
        body = str(r['body'] or '').strip()
        wt = str(r['window_title'] or '').strip()
        snippet = f"[{r['app_name']}] {wt} — {body[:160]}".strip(' —')
        out.append({
            'source': 'l0_screen',
            'id': str(r['span_id']),
            'scene_id': None,
            'ts_ms': ts_ms,
            'ts_iso': rq.fmt_iso_tz(ts_ms, tz) if ts_ms else '',
            'title': str(r['app_name'] or ''),
            'text': snippet,
        })
    return out


def _recall_vec_items(
    con: sqlite3.Connection,
    query: str,
    *,
    entity_type: str,
    limit: int,
    min_score: float,
    exclude_scene_ids: set[str] | frozenset[str] | None,
    scene_id: str | None,
    tz: Any,
    embedder: Any = None,
    cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    hits = svec.search_vectors(
        con,
        query,
        entity_type=entity_type,
        limit=limit,
        min_score=min_score,
        exclude_scene_ids=exclude_scene_ids,
        only_scene_ids={scene_id} if scene_id else None,
        embedder=embedder,
        cfg=cfg,
    )
    if not hits:
        return []
    out: list[dict[str, Any]] = []
    if entity_type == 'memory_fact':
        by_id: dict[str, sqlite3.Row] = {}
        ids = [h['entity_id'] for h in hits]
        ph = ','.join('?' * len(ids))
        for r in con.execute(
            f'SELECT {_FACT_COLUMNS} '
            f"FROM memory_facts mf WHERE mf.status = 'active' AND mf.fact_id IN ({ph})",
            ids,
        ):
            by_id[str(r['fact_id'])] = r
        for h in hits:
            r = by_id.get(h['entity_id'])
            if r is None:
                continue
            out.append({**_fact_item(r, tz), 'vec_score': h['score']})
        return out

    if entity_type == 'l2_scene':
        by_id = {}
        ids = [h['entity_id'] for h in hits]
        ph = ','.join('?' * len(ids))
        for r in con.execute(
            f'SELECT s.scene_id, s.start_ms, s.scene_type, l.payload_json '
            f'FROM l2_extractions l JOIN l1_scenes s ON s.scene_id = l.scene_id '
            f"WHERE l.is_active = 1 AND s.lifecycle != 'tombstoned' AND s.scene_id IN ({ph})",
            ids,
        ):
            by_id[str(r['scene_id'])] = r
        for h in hits:
            r = by_id.get(h['entity_id'])
            if r is None:
                continue
            pj = _safe_json(r['payload_json'], {})
            title = l2.scene_title(pj) or str(r['scene_type'] or 'scene')
            bullets = [str(b.get('text') or '') for b in (pj.get('summary_bullets') or [])[:2] if b.get('text')]
            decs = [str(d.get('statement') or '') for d in (pj.get('decisions') or [])[:2] if d.get('statement')]
            summary = '；'.join(bullets + decs)[:220] or title
            ts_ms = int(r['start_ms'] or 0)
            out.append({
                'source': 'l2_scene',
                'id': str(r['scene_id']),
                'scene_id': str(r['scene_id']),
                'ts_ms': ts_ms,
                'ts_iso': rq.fmt_iso_tz(ts_ms, tz) if ts_ms else '',
                'title': title,
                'text': f"{title}：{summary}",
                'vec_score': h['score'],
            })
        return out

    if entity_type == 'l0_utterance':
        by_id = {}
        ids = [h['entity_id'] for h in hits]
        ph = ','.join('?' * len(ids))
        for r in con.execute(
            f'SELECT utterance_id, start_ms, speaker_ref, text_clean FROM l0_utterances WHERE utterance_id IN ({ph})',
            ids,
        ):
            by_id[str(r['utterance_id'])] = r
        speaker_map = sdb.load_speaker_map(con)
        for h in hits:
            r = by_id.get(h['entity_id'])
            if r is None:
                continue
            ts_ms = int(r['start_ms'] or 0)
            spk = sdb.speaker_name(str(r['speaker_ref'] or 'spk:unknown'), speaker_map)
            out.append({
                'source': 'l0_utterance',
                'id': str(r['utterance_id']),
                'scene_id': h.get('scene_id'),
                'ts_ms': ts_ms,
                'ts_iso': rq.fmt_iso_tz(ts_ms, tz) if ts_ms else '',
                'title': spk,
                'text': f"{spk}: {str(r['text_clean'] or '')[:180]}",
                'vec_score': h['score'],
            })
        return out
    return []


def build_context_block(
    con: sqlite3.Connection,
    query: str = '',
    *,
    budget_tokens: int = 1200,
    app_name: str | None = None,
    scene_id: str | None = None,
    max_items_per_source: int = 12,
    include_l0: bool = True,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    embedder: Any = None,
    min_vec_score: float = svec.DEFAULT_MIN_SCORE,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a CJK-token-budgeted RRF context block from ReEng's 4 FTS5 tables on RO connections."""
    t0_perf = time.perf_counter()
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    budget = int(budget_tokens)
    if budget < 1:
        raise ValueError('budget_tokens must be >= 1')
    q = twin._sanitize_query_text(query)
    excluded = set(exclude_scene_ids) if exclude_scene_ids else set()

    # 1. Persona + Open commitments header (bounded)
    persona = twin.load_persona_profile(con, profile_key='default', tz_mode=tz_mode, cfg=cfg)
    pref_vals = [str(p.get('value') or '') for p in (persona.get('decision_prefs') or [])[:4] if p.get('value')]
    topic_vals = [str(t.get('topic') or '') for t in (persona.get('active_topics') or [])[:5] if t.get('topic')]
    persona_line = f"Persona({persona.get('display_name') or 'self'}): topics=[{', '.join(topic_vals)}]"
    if pref_vals:
        persona_line += f"; prefs=[{' | '.join(pref_vals[:3])}]"

    cmts = sq.query_commitments_radar(
        con, status='open', include_action_items=False, limit=4, exclude_scene_ids=excluded, tz_mode=tz_mode, cfg=cfg,
    )['commitments']
    cmt_lines = [f"- ({c['direction']}) {collab.commitment_text(c)[:160]}（{c['primary_date']}）" for c in cmts]

    # 2. Multi-source recall (FTS5 + CPU semantic vectors) + RRF fusion
    source_lists: dict[str, list[dict[str, Any]]] = {
        'memory_fact': [],
        'vec_memory_fact': [],
        'l2_scene': [],
        'vec_l2_scene': [],
        'l0_utterance': [],
        'vec_l0_utterance': [],
        'l0_screen': [],
    }
    scene_blocked = bool(scene_id and scene_id in excluded)
    if q:
        has_unindexed = rfts.query_has_unindexed_chars(q)
        exact_expr, relaxed_expr, like_terms = twin.build_context_fts_queries(q)
        source_lists['memory_fact'] = _recall_memory_facts(
            con, q, exact_expr, relaxed_expr, like_terms, has_unindexed, max_items_per_source, tz
        )
        source_lists['vec_memory_fact'] = _recall_vec_items(
            con, q, entity_type='memory_fact', limit=max_items_per_source, min_score=min_vec_score,
            exclude_scene_ids=excluded, scene_id=None, tz=tz, embedder=embedder, cfg=cfg,
        )
        if not scene_blocked:
            source_lists['l2_scene'] = _recall_l2_scenes(
                con, q, exact_expr, relaxed_expr, like_terms, has_unindexed, max_items_per_source, tz, scene_id=scene_id
            )
            source_lists['vec_l2_scene'] = _recall_vec_items(
                con, q, entity_type='l2_scene', limit=max_items_per_source, min_score=min_vec_score,
                exclude_scene_ids=excluded, scene_id=scene_id, tz=tz, embedder=embedder, cfg=cfg,
            )
        if include_l0:
            if not scene_blocked:
                source_lists['l0_utterance'] = _recall_utterances(
                    con, q, exact_expr, relaxed_expr, like_terms, has_unindexed, max_items_per_source, tz,
                    scene_id=scene_id,
                )
                source_lists['vec_l0_utterance'] = _recall_vec_items(
                    con, q, entity_type='l0_utterance', limit=max_items_per_source, min_score=min_vec_score,
                    exclude_scene_ids=excluded, scene_id=scene_id, tz=tz, embedder=embedder, cfg=cfg,
                )
            source_lists['l0_screen'] = _recall_screen(
                con, q, exact_expr, relaxed_expr, like_terms, has_unindexed, max_items_per_source, tz, app_name=app_name
            )
    else:
        # Recent-anchor mode when query is empty
        source_lists['memory_fact'] = _recall_memory_facts(
            con, '', None, None, [], False, min(6, max_items_per_source), tz
        )
        if not scene_blocked:
            source_lists['l2_scene'] = _recall_l2_scenes(
                con, '', None, None, [], False, min(6, max_items_per_source), tz, scene_id=scene_id
            )

    if excluded:
        for src_key in (
            'memory_fact', 'vec_memory_fact', 'l2_scene', 'vec_l2_scene', 'l0_utterance', 'vec_l0_utterance',
        ):
            source_lists[src_key] = [
                it for it in source_lists[src_key]
                if not (it.get('scene_id') and str(it['scene_id']) in excluded)
            ]

    fused: dict[tuple[str, str], dict[str, Any]] = {}
    max_ts = 1
    for lst in source_lists.values():
        for it in lst:
            if int(it.get('ts_ms') or 0) > max_ts:
                max_ts = int(it['ts_ms'])

    for src_name, lst in source_lists.items():
        w = _SOURCE_WEIGHTS.get(src_name, 1.0)
        base_src = _VEC_BASE_SOURCE.get(src_name, src_name)
        for rank_idx, it in enumerate(lst, start=1):
            key = (base_src, str(it['id']))
            recency_bonus = 0.002 * (float(it.get('ts_ms') or 0) / float(max_ts)) if max_ts > 0 else 0.0
            item_w = w * _UNVERIFIED_FACT_FACTOR if it.get('trust') == 'unverified' else w
            score = (item_w / (_RRF_K + rank_idx)) + recency_bonus
            if key in fused:
                fused[key]['rrf_score'] = round(fused[key]['rrf_score'] + score, 6)
                if 'vec_score' in it and 'vec_score' not in fused[key]:
                    fused[key]['vec_score'] = it['vec_score']
            else:
                fused[key] = {**it, 'source': base_src, 'rrf_score': round(score, 6)}

    ranked_items = sorted(fused.values(), key=lambda x: (-x['rrf_score'], -int(x.get('ts_ms') or 0)))

    # 3. Pack strictly within budget_tokens
    lines: list[str] = ['[REENG CONTEXT BLOCK]', persona_line]
    used_tokens = twin.estimate_tokens('\n'.join(lines))

    # Reserve at most ~25% of budget for open commitments
    cmt_cap = max(0, int(budget * 0.25))
    if cmt_lines:
        cmt_block = '[OPEN COMMITMENTS]\n' + '\n'.join(cmt_lines)
        cmt_tok = twin.estimate_tokens(cmt_block)
        if used_tokens + cmt_tok <= budget and cmt_tok <= cmt_cap:
            lines.append(cmt_block)
            used_tokens += cmt_tok
        else:
            avail = min(cmt_cap, max(0, budget - used_tokens))
            if avail >= 24:
                trimmed = twin.truncate_text_to_tokens(cmt_block, avail)
                if trimmed:
                    lines.append(trimmed)
                    used_tokens = twin.estimate_tokens('\n'.join(lines))

    packed_items: list[dict[str, Any]] = []
    header_added = False
    for it in ranked_items:
        if used_tokens >= budget:
            break
        prefix = f"[{it['source']}|{it['id']}|{it['ts_iso'] or 'na'}]"
        entry_line = f"- {prefix} {it['text']}"
        candidate_lines = list(lines)
        if not header_added:
            candidate_lines.append('[RECALLED MEMORY]')
        candidate_lines.append(entry_line)
        cand_tok = twin.estimate_tokens('\n'.join(candidate_lines))
        if cand_tok <= budget:
            if not header_added:
                lines.append('[RECALLED MEMORY]')
                header_added = True
            lines.append(entry_line)
            used_tokens = cand_tok
            item_tok = twin.estimate_tokens(entry_line)
            packed_items.append({**it, 'tokens': item_tok})
        else:
            # Try fitting a truncated entry if significant room remains (>= 28 tokens)
            rem = budget - used_tokens - (6 if not header_added else 0)
            if rem >= 28:
                trunc = twin.truncate_text_to_tokens(entry_line, rem)
                if trunc:
                    cand_lines2 = list(lines)
                    if not header_added:
                        cand_lines2.append('[RECALLED MEMORY]')
                    cand_lines2.append(trunc)
                    cand_tok2 = twin.estimate_tokens('\n'.join(cand_lines2))
                    if cand_tok2 <= budget:
                        if not header_added:
                            lines.append('[RECALLED MEMORY]')
                            header_added = True
                        lines.append(trunc)
                        used_tokens = cand_tok2
                        packed_items.append({**it, 'text': trunc, 'tokens': twin.estimate_tokens(trunc)})
            break

    block_text = '\n'.join(lines)
    if twin.estimate_tokens(block_text) > budget:
        block_text = twin.truncate_text_to_tokens(block_text, budget)
    used_tokens = twin.estimate_tokens(block_text)
    took_ms = round((time.perf_counter() - t0_perf) * 1000.0, 2)

    return {
        'ok': True,
        'query': q,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'budget_tokens': budget,
        'used_tokens': used_tokens,
        'took_ms': took_ms,
        'rrf_sources': {k: len(v) for k, v in source_lists.items()},
        'persona_exists': bool(persona.get('exists')),
        'open_commitments_count': len(cmts),
        'items_count': len(packed_items),
        'items': packed_items,
        'block_text': block_text,
    }
