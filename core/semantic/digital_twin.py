"""digital_twin.py — Digital Twin v1: 3-layer memory, persona, grounded drafts and fail-closed authorization.

Enforces zero GPU VRAM overhead (CPU/SQLite deterministic distillation + optional CPU LLM client),
read-only (`?mode=ro`) safety on all snapshot/persona-load/draft/audit paths, and strict
fail-closed execution for `T3_EXTERNAL_EXEC` and unapproved `T2_LOCAL_MUTATE` actions.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from collections import Counter
from typing import Any

import reeng_fts as rfts
import reeng_query as rq

from . import collaboration as collab
from . import l2_engine as l2
from . import l3_engine as l3
from . import schema as sem_schema
from . import semantic_db as sdb
from . import semantic_query as sq
from . import speaker_claim as spk_claim
from .ulid import new_ulid

T0_READ = 'T0_READ'
T1_DRAFT_LOCAL = 'T1_DRAFT_LOCAL'
T2_LOCAL_MUTATE = 'T2_LOCAL_MUTATE'
T3_EXTERNAL_EXEC = 'T3_EXTERNAL_EXEC'
VALID_TIERS = (T0_READ, T1_DRAFT_LOCAL, T2_LOCAL_MUTATE, T3_EXTERNAL_EXEC)

_CJK_CHAR_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')
_WORD_CHAR_RE = re.compile(r'[A-Za-z0-9_]+')
_SURROGATE_RE = re.compile(r'[\ud800-\udfff]')
_CLAUSE_SPLIT_RE = re.compile(r'[\s，。！？、；：（）【】《》“”‘’"\'(),.;:!?/\\|]+')
_FILLER_SPLIT_RE = re.compile(
    r'(?:请问|帮我|麻烦|总结|概括|汇报|进展|情况|一下|可以吗|是否|这个|那个|以及|关于|现在|目前|怎么|如何|什么|还有|[的了和与或吗呢啊])+'
)
_STOP_WORDS = frozenset({
    'what', 'how', 'when', 'where', 'who', 'which', 'why', 'the', 'and', 'for',
    'with', 'about', 'from', 'this', 'that', 'summary', 'status', 'please',
    '什么', '怎么', '如何', '请问', '总结', '进展', '情况', '一下', '帮我',
    '可以', '是否', '这个', '那个', '以及', '关于', '现在', '目前',
})


def _sanitize_query_text(text: Any) -> str:
    """Strip lone UTF-16 surrogate code points and surrounding whitespace."""
    return _SURROGATE_RE.sub('', str(text or '')).strip()


def _fts_quote_tok(tok: str) -> str:
    escaped = str(tok).replace('"', '""')
    return f'"{escaped}"'


def extract_content_terms(query: str) -> list[str]:
    """Extract ordered, filler-trimmed content terms for RRF/strict commitment filtering."""
    raw = unicodedata.normalize('NFKC', _sanitize_query_text(query))
    if not raw:
        return []
    raw_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(raw) if c.strip()]
    # Only merge single-char spaced CJK runs (Windows OCR artifact like "调 研 中")
    if len(raw_clauses) >= 2 and all(len(c) == 1 and _CJK_CHAR_RE.match(c) for c in raw_clauses):
        raw_clauses = [rfts.normalize_cjk_text(raw)]

    terms: list[str] = []
    seen: set[str] = set()
    for cl in raw_clauses:
        sub_parts = [p.strip() for p in _FILLER_SPLIT_RE.split(cl) if p.strip()]
        for sp in (sub_parts or [cl]):
            norm_sp = rfts.normalize_cjk_text(sp).strip()
            low = norm_sp.lower()
            if not norm_sp or low in _STOP_WORDS:
                continue
            if low not in seen:
                seen.add(low)
                terms.append(norm_sp)
    return terms


def build_context_fts_queries(query: str) -> tuple[str | None, str | None, list[str]]:
    """Return `(exact_expr, relaxed_expr, like_terms)` without gluing space-separated clauses."""
    raw = unicodedata.normalize('NFKC', _sanitize_query_text(query))
    if not raw:
        return None, None, []

    raw_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(raw) if c.strip()]
    if len(raw_clauses) >= 2 and all(len(c) == 1 and _CJK_CHAR_RE.match(c) for c in raw_clauses):
        raw_clauses = [rfts.normalize_cjk_text(raw)]

    exact_parts: list[str] = []
    like_terms: list[str] = []
    for cl in raw_clauses:
        norm_cl = rfts.normalize_cjk_text(cl)
        toks = [t for t in rfts.tokenize_for_fts(norm_cl).split() if t]
        if not toks:
            continue
        if len(toks) == 1:
            t = toks[0]
            if rfts.is_single_cjk_token(t):
                like_terms.append(t)
            else:
                exact_parts.append(_fts_quote_tok(t))
        else:
            exact_parts.append(_fts_quote_tok(' '.join(toks)))

    exact_expr = ' AND '.join(exact_parts) if exact_parts else None

    # Stage 2: OR-union of non-stopword tokens & bigrams across cleaned content terms
    relaxed_tokens: list[str] = []
    seen_tok: set[str] = set()
    content_terms = extract_content_terms(raw)
    for term in (content_terms or raw_clauses):
        for tok in rfts.tokenize_for_fts(term).split():
            low = tok.lower()
            if low in _STOP_WORDS or rfts.is_single_cjk_token(tok):
                continue
            if low not in seen_tok:
                seen_tok.add(low)
                relaxed_tokens.append(_fts_quote_tok(tok))
            if len(relaxed_tokens) >= 16:
                break
        if len(relaxed_tokens) >= 16:
            break

    relaxed_expr = ' OR '.join(relaxed_tokens) if relaxed_tokens else None
    return exact_expr, relaxed_expr, like_terms


def _now_ms() -> int:
    return int(time.time() * 1000)


def estimate_tokens(text: str) -> int:
    """Estimate token count with CJK-aware calibration (~1.6 chars/tok CJK, ~4 chars/tok Latin)."""
    s = str(text or '')
    if not s:
        return 0
    cjk_count = len(_CJK_CHAR_RE.findall(s))
    non_cjk = _CJK_CHAR_RE.sub(' ', s)
    latin_words = len(_WORD_CHAR_RE.findall(non_cjk))
    rem_chars = max(0, len(s) - cjk_count)
    # CJK tokens average ~0.75-1.15 per hanzi depending on tokenizer; 0.75 + 1.35*words keeps CJK & EN balanced
    est = int(round(cjk_count * 0.78 + max(latin_words * 1.35, rem_chars * 0.28)))
    return max(1, est)


def truncate_text_to_tokens(text: str, max_tokens: int) -> str:
    """Truncate text conservatively so `estimate_tokens(out) <= max_tokens`."""
    s = str(text or '').strip()
    if not s or max_tokens <= 0:
        return ''
    if estimate_tokens(s) <= max_tokens:
        return s
    lo, hi = 0, len(s)
    best = ''
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = s[:mid].rstrip()
        if estimate_tokens(cand) <= max_tokens:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    if len(best) < len(s) and len(best) > 3:
        cand_ell = best[:-1].rstrip() + '…'
        if estimate_tokens(cand_ell) <= max_tokens:
            best = cand_ell
    return best


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == '':
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Persona Profile (?mode=ro Load + Deterministic Refresh)
# ---------------------------------------------------------------------------


def load_persona_profile(
    con: sqlite3.Connection,
    *,
    profile_key: str = 'default',
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load distilled digital twin persona profile cleanly on RO or RW connections."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, _ = rq.resolve_tz(tz_mode, cfg)
    row = con.execute(
        'SELECT * FROM twin_persona_profile WHERE profile_key = ?', (profile_key,)
    ).fetchone() if rfts.has_table(con, 'twin_persona_profile') else None
    if row is None:
        return {
            'ok': True,
            'exists': False,
            'profile_key': profile_key,
            'display_name': 'self',
            'speaking_style': '',
            'decision_prefs': [],
            'active_topics': [],
            'vocab_aliases': [],
            'source_fact_count': 0,
            'updated_at_ms': None,
            'updated_at_iso': None,
            'tz': tz_mode,
            'tz_label': tz_label,
        }
    upd_ms = int(row['updated_at_ms'])
    return {
        'ok': True,
        'exists': True,
        'profile_key': row['profile_key'],
        'display_name': row['display_name'],
        'speaking_style': row['speaking_style'],
        'decision_prefs': _safe_json_loads(row['decision_prefs'], []),
        'active_topics': _safe_json_loads(row['active_topics'], []),
        'vocab_aliases': _safe_json_loads(row['vocab_aliases'], []),
        'source_fact_count': int(row['source_fact_count']),
        'updated_at_ms': upd_ms,
        'updated_at_iso': rq.fmt_iso_tz(upd_ms, tz),
        'tz': tz_mode,
        'tz_label': tz_label,
    }


# Topics the model writes for a scene without content (「无实质主题」, 「ASR噪声较多的短对话」)
_EMPTY_TOPIC_RE = re.compile('噪[声音]|无实质|无明确|不明|未形成|待定')


def refresh_persona_profile(
    con: sqlite3.Connection,
    *,
    profile_key: str = 'default',
    display_name: str | None = None,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically distill `twin_persona_profile` from L3 facts, scenes & approved vocab."""
    t0 = _now_ms()
    cfg = cfg or rq.load_ro_config()
    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        sem_schema.ensure_semantic_schema(con)

        eff_name = (display_name or '').strip()
        if not eff_name and rfts.has_table(con, 'speaker_registry'):
            srow = con.execute(
                "SELECT display_name FROM speaker_registry WHERE is_self = 1 OR speaker_ref = 'spk:self' "
                'ORDER BY is_self DESC LIMIT 1'
            ).fetchone()
            if srow and srow['display_name']:
                eff_name = str(srow['display_name']).strip()
        if not eff_name:
            eff_name = 'self'

        # What the user prefers, decided or promised; preferences first, then the newest
        own_facts = con.execute(
            'SELECT fact_id, fact_type, predicate, object_value, confidence FROM memory_facts mf '
            "WHERE status = 'active' AND fact_type IN ('preference', 'decision', 'commitment') "
            "AND (subject_ref = 'spk:self' "
            "OR EXISTS (SELECT 1 FROM json_each(mf.meta_json, '$.decided_by') WHERE value = 'spk:self')) "
            "ORDER BY fact_type != 'preference', fact_type != 'decision', valid_from_ms DESC"
        ).fetchall() if rfts.has_table(con, 'memory_facts') else []
        decision_prefs = [
            {
                'fact_id': r['fact_id'],
                'fact_type': r['fact_type'],
                'predicate': r['predicate'],
                'value': r['object_value'][:240],
                'confidence': float(r['confidence']),
            }
            for r in own_facts[:16]
        ]

        # Topics of recent scenes; equal weights keep the newest first
        topic_counts: Counter[str] = Counter()
        if rfts.has_table(con, 'l2_extractions'):
            for r in con.execute(
                "SELECT json_extract(l.payload_json, '$.topics') AS topics FROM l1_scenes s "
                "JOIN l2_extractions l ON l.scene_id = s.scene_id AND l.is_active = 1 "
                "AND l.extraction_mode = 'default' "
                "WHERE s.lifecycle != 'tombstoned' AND l.model_id != 'rule_fastpath' ORDER BY s.start_ms DESC LIMIT 60"
            ):
                topic_counts.update(
                    str(t).strip()[:80] for t in _safe_json_loads(r['topics'], [])
                    if str(t).strip() and not _EMPTY_TOPIC_RE.search(str(t))
                )
        active_topics = [{'topic': topic, 'weight': cnt} for topic, cnt in topic_counts.most_common(12)]

        vocab_aliases: list[dict[str, str]] = []
        if rfts.has_table(con, 'vocab_candidates'):
            for r in con.execute(
                "SELECT canonical_term, surface_variant, kind, status FROM vocab_candidates "
                "WHERE status IN ('approved', 'pinned') "
                "ORDER BY CASE status WHEN 'pinned' THEN 0 ELSE 1 END, score DESC LIMIT 30"
            ).fetchall():
                vocab_aliases.append({
                    'canonical': str(r['canonical_term'] or ''),
                    'surface': str(r['surface_variant'] or ''),
                    'kind': str(r['kind'] or ''),
                    'status': str(r['status'] or ''),
                })

        # Compact non-PII style descriptor from the length and language of the user's own lines
        speaking_style = 'concise_bilingual_pragmatic; evidence_grounded'
        if rfts.has_table(con, 'l0_utterances'):
            urows = con.execute(
                'SELECT length(coalesce(text_clean, text_raw, \'\')) AS ch_len, '
                'coalesce(lang, \'\') AS lang '
                "FROM l0_utterances WHERE speaker_ref = 'spk:self' ORDER BY start_ms DESC LIMIT 200"
            ).fetchall()
            if urows:
                avg_len = sum(int(r['ch_len'] or 0) for r in urows) / float(len(urows))
                langs = Counter(str(r['lang'] or 'unk') for r in urows)
                top_langs = ','.join(k for k, _ in langs.most_common(2))
                conciseness = 'terse' if avg_len < 28 else ('balanced' if avg_len < 75 else 'detailed')
                speaking_style = (
                    f'style={conciseness}; avg_utterance_chars={round(avg_len, 1)}; '
                    f'langs={top_langs}; evidence_grounded=true'
                )

        now_ms = _now_ms()
        con.execute(
            'INSERT INTO twin_persona_profile '
            '(profile_key, display_name, speaking_style, decision_prefs, active_topics, vocab_aliases, '
            'source_fact_count, updated_at_ms) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(profile_key) DO UPDATE SET '
            'display_name=excluded.display_name, '
            'speaking_style=excluded.speaking_style, '
            'decision_prefs=excluded.decision_prefs, '
            'active_topics=excluded.active_topics, '
            'vocab_aliases=excluded.vocab_aliases, '
            'source_fact_count=excluded.source_fact_count, '
            'updated_at_ms=excluded.updated_at_ms',
            (
                profile_key,
                eff_name,
                speaking_style,
                json.dumps(decision_prefs, ensure_ascii=False),
                json.dumps(active_topics, ensure_ascii=False),
                json.dumps(vocab_aliases, ensure_ascii=False),
                len(own_facts),
                now_ms,
            ),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    out = load_persona_profile(con, profile_key=profile_key, tz_mode=tz_mode, cfg=cfg)
    out['took_ms'] = _now_ms() - t0
    return out


# ---------------------------------------------------------------------------
# 3-Layer Memory Assembly & Grounded Draft Proxy (?mode=ro Safe)
# ---------------------------------------------------------------------------


def _escape_like(term: str) -> str:
    return str(term).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _effective_like_terms(query: str, like_terms: list[str]) -> list[str]:
    if like_terms and not rfts.query_has_unindexed_chars(query):
        return [t for t in like_terms if t]
    q_norm = rfts.normalize_cjk_text(unicodedata.normalize('NFKC', query))
    return [t for t in q_norm.split() if t]


def _append_like_clauses(sql: str, params: list[Any], expr_sql: str, terms: list[str]) -> str:
    for t in terms:
        sql += f" AND {expr_sql} LIKE lower(?) ESCAPE '\\'"
        params.append(f'%{_escape_like(t)}%')
    return sql


def _run_fts_or_like(
    con: sqlite3.Connection,
    *,
    fts_ok: bool,
    exact_expr: str | None,
    relaxed_expr: str | None,
    like_terms: list[str],
    eff_likes: list[str],
    fts_sql_builder: Any,
    like_sql_builder: Any,
    limit: int,
) -> list[sqlite3.Row]:
    """Run two-stage FTS (exact+like_terms, then relaxed) or LIKE fallback for single-CJK/unindexed queries."""
    if fts_ok and exact_expr:
        sql, params = fts_sql_builder(exact_expr, [t for t in like_terms if rfts.is_single_cjk_token(t)])
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()
        if rows:
            return rows
    if fts_ok and relaxed_expr:
        sql, params = fts_sql_builder(relaxed_expr, [])
        params.append(int(limit))
        rows = con.execute(sql, params).fetchall()
        if rows:
            return rows
    if eff_likes and (not fts_ok or (exact_expr is None and relaxed_expr is None)):
        sql, params = like_sql_builder(eff_likes)
        params.append(int(limit))
        return con.execute(sql, params).fetchall()
    return []


def build_three_layer_memory(
    con: sqlite3.Connection,
    query: str = '',
    *,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
    episodic_limit: int = 8,
    semantic_limit: int = 12,
    procedural_limit: int = 10,
    strict_query: bool = False,
    include_utterances: bool = True,
) -> dict[str, Any]:
    """Assemble episodic + semantic + procedural memory snapshot safely on RO connections.

    `include_utterances=False` leaves out raw transcript lines (the cloud profile must never see them).
    """
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    q = _sanitize_query_text(query)
    exact_expr, relaxed_expr, like_terms = build_context_fts_queries(q) if q else (None, None, [])
    content_terms = extract_content_terms(q) if q else []
    eff_likes = _effective_like_terms(q, like_terms) if q else []
    has_unindexed = rfts.query_has_unindexed_chars(q) if q else False

    # Layer 1: Episodic (two-stage L2 search + optional recent scenes + L0 utterance search)
    episodic: list[dict[str, Any]] = []
    if q and rfts.has_table(con, 'l2_extractions'):
        fts_ok = sem_schema.l2_fts_is_ready(con) and not has_unindexed

        def _l2_fts(expr: str, single_likes: list[str]) -> tuple[str, list[Any]]:
            sql = (
                'SELECT s.scene_id, s.start_ms, s.scene_type, l.payload_json '
                'FROM l2_extractions_fts f '
                'JOIN l2_extractions l ON l.rowid = f.rowid '
                'JOIN l1_scenes s ON s.scene_id = l.scene_id '
                "WHERE f.tokens MATCH ? AND l.is_active = 1 AND s.lifecycle != 'tombstoned'"
            )
            params: list[Any] = [expr]
            sql = _append_like_clauses(sql, params, 'lower(l.payload_json)', single_likes)
            sql += ' ORDER BY bm25(l2_extractions_fts) ASC, s.start_ms DESC LIMIT ?'
            return sql, params

        def _l2_like(terms: list[str]) -> tuple[str, list[Any]]:
            sql = (
                'SELECT s.scene_id, s.start_ms, s.scene_type, l.payload_json '
                'FROM l2_extractions l '
                'JOIN l1_scenes s ON s.scene_id = l.scene_id '
                "WHERE l.is_active = 1 AND s.lifecycle != 'tombstoned'"
            )
            params: list[Any] = []
            sql = _append_like_clauses(sql, params, 'lower(l.payload_json)', terms)
            sql += ' ORDER BY s.start_ms DESC LIMIT ?'
            return sql, params

        l2_items = [
            dict(r) for r in _run_fts_or_like(
                con,
                fts_ok=fts_ok,
                exact_expr=exact_expr,
                relaxed_expr=relaxed_expr,
                like_terms=like_terms,
                eff_likes=eff_likes,
                fts_sql_builder=_l2_fts,
                like_sql_builder=_l2_like,
                limit=episodic_limit,
            )
        ]
        seen_l2: set[str] = set()
        for r in l2_items:
            sid = str(r['scene_id'])
            if sid in seen_l2:
                continue
            seen_l2.add(sid)
            pj = _safe_json_loads(r.get('payload_json'), {})
            topics_s = ', '.join(str(t) for t in (pj.get('topics') or [])[:4])
            title_s = l2.scene_title(pj)
            episodic.append({
                'source_type': 'l2_extraction',
                'scene_id': sid,
                'title': title_s,
                'summary': topics_s or title_s,
                'start_iso': rq.fmt_iso_tz(int(r['start_ms']), tz),
                'scene_type': r['scene_type'],
            })

    if (not strict_query or not q) and len(episodic) < episodic_limit and rfts.has_table(con, 'l1_scenes'):
        seen_scenes = {e.get('scene_id') for e in episodic if e.get('scene_id')}
        day_rows = con.execute(
            "SELECT s.scene_id, s.primary_date, s.start_ms, s.end_ms, s.scene_type, "
            "l2.payload_json "
            "FROM l1_scenes s "
            "LEFT JOIN l2_extractions l2 ON l2.scene_id = s.scene_id AND l2.is_active = 1 "
            "WHERE s.lifecycle != 'tombstoned' "
            'ORDER BY s.end_ms DESC LIMIT ?',
            (int(episodic_limit) * 2,),
        ).fetchall()
        for r in day_rows:
            if r['scene_id'] in seen_scenes:
                continue
            payload = _safe_json_loads(r['payload_json'], {})
            bullets = [str(b.get('text') or '') for b in (payload.get('summary_bullets') or [])[:2] if b.get('text')]
            episodic.append({
                'source_type': 'l1_scene',
                'scene_id': r['scene_id'],
                'title': l2.scene_title(payload) or f"{r['scene_type']} ({r['primary_date']})",
                'summary': ' ; '.join(bullets) if bullets else f"{r['scene_type']} scene",
                'start_iso': rq.fmt_iso_tz(int(r['start_ms']), tz),
                'scene_type': r['scene_type'],
            })
            seen_scenes.add(r['scene_id'])
            if len(episodic) >= episodic_limit:
                break

    if include_utterances and q and len(episodic) < episodic_limit and rfts.has_table(con, 'l0_utterances'):
        u_fts_ok = (
            rfts.has_table(con, 'l0_utterances_fts')
            and not has_unindexed
            and con.execute('SELECT 1 FROM l0_utterances_fts LIMIT 1').fetchone() is not None
        )
        u_lim = max(1, episodic_limit - len(episodic))

        def _u_fts(expr: str, single_likes: list[str]) -> tuple[str, list[Any]]:
            sql = (
                'SELECT u.utterance_id, u.start_ms, u.speaker_ref, u.raw_speaker_id, '
                "coalesce(u.text_clean, u.text_raw, '') AS body "
                'FROM l0_utterances_fts f JOIN l0_utterances u ON u.utterance_id = f.utterance_id '
                'WHERE f.tokens MATCH ?'
            )
            params: list[Any] = [expr]
            sql = _append_like_clauses(sql, params, "lower(coalesce(u.text_clean, u.text_raw, ''))", single_likes)
            sql += ' ORDER BY bm25(l0_utterances_fts) ASC, u.start_ms DESC LIMIT ?'
            return sql, params

        def _u_like(terms: list[str]) -> tuple[str, list[Any]]:
            sql = (
                'SELECT u.utterance_id, u.start_ms, u.speaker_ref, u.raw_speaker_id, '
                "coalesce(u.text_clean, u.text_raw, '') AS body "
                'FROM l0_utterances u WHERE 1=1'
            )
            params: list[Any] = []
            sql = _append_like_clauses(sql, params, "lower(coalesce(u.text_clean, u.text_raw, ''))", terms)
            sql += ' ORDER BY u.start_ms DESC LIMIT ?'
            return sql, params

        u_rows = _run_fts_or_like(
            con,
            fts_ok=u_fts_ok,
            exact_expr=exact_expr,
            relaxed_expr=relaxed_expr,
            like_terms=like_terms,
            eff_likes=eff_likes,
            fts_sql_builder=_u_fts,
            like_sql_builder=_u_like,
            limit=u_lim,
        )
        for u in u_rows:
            u_ms = int(u['start_ms'] or 0)
            episodic.append({
                'source_type': 'l0_utterance',
                'utterance_id': u['utterance_id'],
                'speaker': u['speaker_ref'] or u['raw_speaker_id'] or '',
                'summary': str(u['body'] or '')[:240],
                'start_iso': rq.fmt_iso_tz(u_ms, tz) if u_ms else None,
            })

    # Layer 2: Semantic (two-stage L3 facts + open commitments)
    facts: list[dict[str, Any]] = []
    if q and rfts.has_table(con, 'memory_facts'):
        mf_fts_ok = (
            rfts.has_table(con, 'memory_facts_fts')
            and not has_unindexed
            and con.execute('SELECT 1 FROM memory_facts_fts LIMIT 1').fetchone() is not None
        )

        def _mf_fts(expr: str, single_likes: list[str]) -> tuple[str, list[Any]]:
            sql = (
                'SELECT mf.* FROM memory_facts_fts f JOIN memory_facts mf ON mf.rowid = f.rowid '
                "WHERE f.tokens MATCH ? AND mf.status = 'active'"
            )
            params: list[Any] = [expr]
            sql = _append_like_clauses(
                sql, params, sem_schema.FACT_TEXT_SQL, single_likes,
            )
            sql += ' ORDER BY bm25(memory_facts_fts) ASC, mf.valid_from_ms DESC LIMIT ?'
            return sql, params

        def _mf_like(terms: list[str]) -> tuple[str, list[Any]]:
            sql = "SELECT mf.* FROM memory_facts mf WHERE mf.status = 'active'"
            params: list[Any] = []
            sql = _append_like_clauses(
                sql, params, sem_schema.FACT_TEXT_SQL, terms,
            )
            sql += ' ORDER BY mf.valid_from_ms DESC LIMIT ?'
            return sql, params

        mf_rows = _run_fts_or_like(
            con,
            fts_ok=mf_fts_ok,
            exact_expr=exact_expr,
            relaxed_expr=relaxed_expr,
            like_terms=like_terms,
            eff_likes=eff_likes,
            fts_sql_builder=_mf_fts,
            like_sql_builder=_mf_like,
            limit=semantic_limit,
        )
        speaker_map = sdb.load_speaker_map(con) if mf_rows else {}
        for r in mf_rows:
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
                'source_scene_id': r['source_scene_id'],
                'confidence': float(r['confidence']),
            })
    elif not q:
        facts = (
            l3.query_memory_facts(con, query=None, status='active', limit=semantic_limit, tz_mode=tz_mode, cfg=cfg)
        ).get('facts') or []

    if q and not facts and not strict_query:
        facts = (
            l3.query_memory_facts(
                con, query=None, status='active', limit=min(6, semantic_limit), tz_mode=tz_mode, cfg=cfg
            )
        ).get('facts') or []

    cmts_res = sq.query_commitments_radar(con, status='open', limit=16 if strict_query else 8, tz_mode=tz_mode, cfg=cfg)
    raw_commitments = cmts_res.get('commitments') or []
    if strict_query and q:
        open_commitments = []
        low_terms = [
            t.lower()
            for t in content_terms
            if len(t) >= 2 or (len(t) == 1 and _CJK_CHAR_RE.search(t) is not None)
        ]
        for c in raw_commitments:
            hay = ' '.join(
                str(c.get(k) or '') for k in ('what', 'scene_title', 'promisor_name', 'promisee_name')
            ).lower()
            if any(t in hay for t in low_terms):
                open_commitments.append(c)
        open_commitments = open_commitments[:8]
    else:
        open_commitments = raw_commitments[:8]

    # Layer 3: Procedural (preferences + approved hotwords + distilled persona)
    rules = l3.query_memory_facts(
        con, fact_type='preference', status='active', limit=procedural_limit, tz_mode=tz_mode, cfg=cfg
    )['facts']

    hw = (
        collab.load_approved_hotwords(con, limit=30)
        if rfts.has_table(con, 'vocab_candidates')
        else {'bias_terms': [], 'replace_rules': []}
    )
    persona = load_persona_profile(con, profile_key='default', tz_mode=tz_mode, cfg=cfg)

    return {
        'ok': True,
        'query': q,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'episodic': episodic[:episodic_limit],
        'semantic': {
            'facts': facts,
            'open_commitments': open_commitments,
        },
        'procedural': {
            'rules': rules,
            'hotwords': hw,
            'persona': persona,
        },
    }


def draft_reply_as_twin(
    con: sqlite3.Connection,
    prompt: str,
    *,
    mode: str = 'reply',
    audience: str = 'internal',
    budget_tokens: int = 900,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    include_utterances: bool = True,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a strictly grounded local reply/Q&A draft from the 3-layer twin memory (no external send)."""
    q = _sanitize_query_text(prompt)
    if not q:
        raise ValueError('prompt must be non-empty')
    budget = int(budget_tokens)
    if budget < 1:
        raise ValueError('budget_tokens must be >= 1')
    cfg = cfg or rq.load_ro_config()
    excluded = set(exclude_scene_ids) if exclude_scene_ids else set()
    snapshot = build_three_layer_memory(
        con, query=q, tz_mode=tz_mode, cfg=cfg, episodic_limit=6, semantic_limit=10, procedural_limit=8,
        strict_query=True, include_utterances=include_utterances,
    )

    evidence_refs: list[dict[str, Any]] = []
    bullets: list[str] = []

    for f in snapshot['semantic']['facts']:
        if excluded and f.get('source_scene_id') in excluded:
            continue
        if len(bullets) >= 5:
            break
        fid = f.get('fact_id')
        line = f"[{fid}] {f['subject_name']} {f['predicate']}: {f['object_value']}"
        bullets.append(line)
        evidence_refs.append({'kind': 'memory_fact', 'id': fid, 'scene_id': f.get('source_scene_id')})

    cmt_added = 0
    for c in snapshot['semantic']['open_commitments']:
        if excluded and c.get('scene_id') in excluded:
            continue
        if cmt_added >= 3:
            break
        cid = c.get('item_id') or c.get('scene_id')
        line = f"[{cid}] Commitment ({c.get('direction')}): {collab.commitment_text(c)}"
        bullets.append(line)
        evidence_refs.append({'kind': 'commitment', 'id': cid, 'scene_id': c.get('scene_id')})
        cmt_added += 1

    ep_added = 0
    for e in snapshot['episodic']:
        if excluded and e.get('scene_id') in excluded:
            continue
        if ep_added >= 4:
            break
        eid = e.get('scene_id') or e.get('utterance_id')
        line = f"[{eid}] {e.get('title') or e.get('source_type')}: {e.get('summary')}"
        bullets.append(line)
        evidence_refs.append({'kind': e.get('source_type'), 'id': eid, 'ts': e.get('start_iso')})
        ep_added += 1

    persona = snapshot['procedural']['persona']
    grounded = len(evidence_refs) > 0

    if grounded:
        header = (
            f"[DRAFT:{mode}:{audience}] Grounded on {len(evidence_refs)} ReEng memory refs "
            f"(persona={persona.get('display_name') or 'self'}):"
        )
        draft_text = '\n'.join([header, *(f'- {b}' for b in bullets)])
    else:
        draft_text = (
            f"[DRAFT:{mode}:{audience}] Insufficient grounded evidence in local ReEng memory for query; "
            'no external action proposed. Suggested step: clarify scope or run l3-distill.'
        )

    draft_text = truncate_text_to_tokens(draft_text, budget)
    return {
        'ok': True,
        'mode': mode,
        'audience': audience,
        'grounding_status': 'grounded' if grounded else 'insufficient_evidence',
        'draft_text': draft_text,
        'estimated_tokens': estimate_tokens(draft_text),
        'evidence_refs': evidence_refs,
        'external_executed': False,
    }


# ---------------------------------------------------------------------------
# Fail-Closed Tiered Action Authorization Ledger
# ---------------------------------------------------------------------------


def _exec_t2_vocab_review(con: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    target = str(
        payload.get('candidate_id_or_term') or payload.get('term') or payload.get('candidate_id') or ''
    ).strip()
    action = str(payload.get('action') or 'approve').strip()
    if not target:
        raise ValueError('vocab_review requires candidate_id_or_term/term')
    return collab.review_vocab_candidate(
        con,
        target,
        action=action,
        canonical_term=payload.get('canonical_term'),
        surface_variant=payload.get('surface_variant'),
    )


def _exec_t2_speaker_claim_resolve(con: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    cid = str(payload.get('candidate_id') or '').strip()
    if not cid:
        raise ValueError('speaker_claim_resolve requires candidate_id')
    if 'approve' in payload:
        approve = sdb.strict_bool(payload['approve'], 'approve')
    else:
        approve = str(payload.get('decision') or 'approve').lower() in ('approve', 'approved', 'true', '1')
    return spk_claim.resolve_speaker_claim(
        con,
        cid,
        approve=approve,
        target_speaker_ref=payload.get('target_speaker_ref'),
    )


def _assert_scene_mutable_for_twin(con: sqlite3.Connection, scene_id: str) -> None:
    """Reject twin mutations on tombstoned, locally locked, declined, or regulated scenes."""
    row = con.execute('SELECT lifecycle, governance_json FROM l1_scenes WHERE scene_id = ?', (scene_id,)).fetchone()
    if row is None:
        return
    if row['lifecycle'] == 'tombstoned':
        raise PermissionError(f'cannot override tombstoned scene: {scene_id}')
    gov = _safe_json_loads(row['governance_json'], {})
    if not isinstance(gov, dict):
        gov = {}
    consent = gov.get('consent') if isinstance(gov.get('consent'), dict) else {}
    if gov.get('local_private_lock'):
        raise PermissionError(f'cannot override scene with local_private_lock: {scene_id}')
    if consent.get('notice_status') == 'declined_must_purge':
        raise PermissionError(f'cannot override declined_must_purge scene: {scene_id}')
    if gov.get('capture_context') == 'regulated_restricted' or consent.get('capture_context') == 'regulated_restricted':
        raise PermissionError(f'cannot override regulated_restricted scene: {scene_id}')


def _exec_t2_scene_override(con: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    op_type = str(payload.get('op_type') or '').strip()
    target_scene_id = payload.get('target_scene_id') or payload.get('scene_id')
    ov_payload = payload.get('payload') if isinstance(payload.get('payload'), dict) else {}

    scene_ids: list[str] = []
    if target_scene_id is not None and str(target_scene_id).strip():
        scene_ids.append(str(target_scene_id).strip())
    if op_type == 'merge_scenes' and isinstance(ov_payload.get('scene_ids'), list):
        for sid in ov_payload['scene_ids']:
            s = str(sid or '').strip()
            if s and s not in scene_ids:
                scene_ids.append(s)
    for sid in scene_ids:
        _assert_scene_mutable_for_twin(con, sid)

    if op_type == 'override_governance':
        if 'local_private_lock' in ov_payload and not sdb.strict_bool(
            ov_payload['local_private_lock'], 'local_private_lock',
        ):
            raise PermissionError('T2 override_governance cannot disable local_private_lock')
        if 'notice_status' in ov_payload and ov_payload.get('notice_status') is not None:
            new_notice = str(ov_payload['notice_status']).strip()
            if new_notice != 'declined_must_purge':
                raise PermissionError(
                    f'T2 override_governance cannot weaken or grant consent notice_status={new_notice!r}'
                )

    return sdb.apply_user_override(
        con,
        op_type=op_type,
        target_scene_id=target_scene_id,
        payload=ov_payload,
        origin_device=str(payload.get('origin_device') or 'twin_t2'),
    )


def _exec_t2_speaker_rename(con: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    sref = str(payload.get('speaker_ref') or '').strip()
    dname = str(payload.get('display_name') or '').strip()
    if not sref or not dname:
        raise ValueError('speaker_rename requires speaker_ref and display_name')
    return sdb.rename_speaker(
        con,
        sref,
        dname,
        bind_raw_keys=payload.get('bind_raw_keys'),
        is_self=sdb.strict_bool(payload.get('is_self', False), 'is_self'),
    )


_WHITELISTED_T2_HANDLERS = {
    'vocab_review': _exec_t2_vocab_review,
    'speaker_claim_resolve': _exec_t2_speaker_claim_resolve,
    'scene_override': _exec_t2_scene_override,
    'speaker_rename': _exec_t2_speaker_rename,
}


def propose_action(
    con: sqlite3.Connection,
    *,
    tier: str,
    action_type: str,
    payload: dict[str, Any] | None = None,
    target_scope: str = '',
    reason: str = '',
    requested_by: str = 'twin',
    auto_execute_safe: bool = True,
) -> dict[str, Any]:
    """Record a Digital Twin action proposal under fail-closed tier authorization.

    - `T3_EXTERNAL_EXEC`: ALWAYS fails closed (`status='blocked'`, 0 executions).
    - `T2_LOCAL_MUTATE`: NEVER auto-executes (`status='pending_approval'` if whitelisted, else `'blocked'`).
    - `T0_READ` / `T1_DRAFT_LOCAL`: Safe local read/draft execution only when `auto_execute_safe=True`.
    """
    if tier not in VALID_TIERS:
        raise ValueError(f'invalid tier: {tier!r}; must be one of {VALID_TIERS}')
    act_type = str(action_type or '').strip()
    if not act_type:
        raise ValueError('action_type must be non-empty')

    payload_dict = dict(payload or {})
    now_ms = _now_ms()
    aid = new_ulid('tact_', ts_ms=now_ms)

    status = 'pending_approval'
    eff_reason = str(reason or '').strip()
    decided_ms: int | None = None
    executed_ms: int | None = None
    result_dict: dict[str, Any] = {}
    ok = True
    blocked = False
    executed = False

    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        sem_schema.ensure_semantic_schema(con)

        if tier == T3_EXTERNAL_EXEC:
            status = 'blocked'
            blocked = True
            ok = False
            eff_reason = eff_reason or 'T3_EXTERNAL_EXEC_FAIL_CLOSED: external execution permanently blocked'
            result_dict = {'blocked': True, 'executed': False, 'policy': 'fail_closed'}
        elif tier == T2_LOCAL_MUTATE:
            if act_type not in _WHITELISTED_T2_HANDLERS:
                status = 'blocked'
                blocked = True
                ok = False
                eff_reason = f'T2_UNKNOWN_ACTION_BLOCKED: {act_type}'
                result_dict = {'blocked': True, 'executed': False, 'error': eff_reason}
            else:
                status = 'pending_approval'
                result_dict = {'awaiting_approval': True, 'executed': False}
        elif tier == T1_DRAFT_LOCAL:
            if auto_execute_safe:
                prompt_txt = str(payload_dict.get('prompt') or payload_dict.get('query') or act_type)
                raw_bt = payload_dict.get('budget_tokens')
                draft_res = draft_reply_as_twin(
                    con,
                    prompt_txt,
                    mode=str(payload_dict.get('mode') or 'reply'),
                    audience=str(payload_dict.get('audience') or 'internal'),
                    budget_tokens=700 if raw_bt is None else int(raw_bt),
                )
                status = 'executed'
                decided_ms = now_ms
                executed_ms = now_ms
                executed = True
                result_dict = draft_res
            else:
                status = 'pending_approval'
        elif tier == T0_READ:
            if auto_execute_safe:
                q_txt = str(payload_dict.get('query') or '')
                snap = build_three_layer_memory(
                    con, query=q_txt, episodic_limit=4, semantic_limit=6, procedural_limit=4
                )
                status = 'executed'
                decided_ms = now_ms
                executed_ms = now_ms
                executed = True
                result_dict = {
                    'ok': True,
                    'episodic_count': len(snap['episodic']),
                    'semantic_fact_count': len(snap['semantic']['facts']),
                    'open_commitments_count': len(snap['semantic']['open_commitments']),
                }
            else:
                status = 'pending_approval'

        con.execute(
            'INSERT INTO twin_action_audit '
            '(action_id, tier, action_type, payload_json, target_scope, status, reason, evidence_json, '
            'requested_by, created_at_ms, decided_at_ms, executed_at_ms, result_json) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                aid,
                tier,
                act_type,
                json.dumps(payload_dict, ensure_ascii=False),
                str(target_scope or ''),
                status,
                eff_reason,
                '[]',
                str(requested_by or 'twin'),
                now_ms,
                decided_ms,
                executed_ms,
                json.dumps(result_dict, ensure_ascii=False),
            ),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    return {
        'ok': ok,
        'action_id': aid,
        'tier': tier,
        'action_type': act_type,
        'status': status,
        'blocked': blocked,
        'executed': executed,
        'reason': eff_reason,
        'result': result_dict,
    }


def decide_action(
    con: sqlite3.Connection,
    action_id: str,
    *,
    decision: str,
    reason: str = '',
    actor: str = 'user',
) -> dict[str, Any]:
    """Approve or reject a pending Digital Twin action (fails closed on T3 & non-pending states)."""
    dec_norm = str(decision or '').strip().lower()
    if dec_norm in ('approve', 'approved'):
        is_approve = True
    elif dec_norm in ('reject', 'rejected'):
        is_approve = False
    else:
        raise ValueError(f'invalid decision: {decision!r}; expected approve|reject')

    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        sem_schema.ensure_semantic_schema(con)
        row = con.execute('SELECT * FROM twin_action_audit WHERE action_id = ?', (action_id,)).fetchone()
        if row is None:
            raise KeyError(f'twin action not found: {action_id}')

        tier = str(row['tier'])
        cur_status = str(row['status'])
        now_ms = _now_ms()

        # Fail-closed guard: T3_EXTERNAL_EXEC can NEVER be approved or executed
        if tier == T3_EXTERNAL_EXEC:
            con.execute(
                "UPDATE twin_action_audit SET status='blocked', decided_at_ms=coalesce(decided_at_ms, ?), "
                "executed_at_ms=NULL WHERE action_id=?",
                (now_ms, action_id),
            )
            if not outer_tx:
                con.commit()
            return {
                'ok': False,
                'action_id': action_id,
                'tier': tier,
                'status': 'blocked',
                'blocked': True,
                'executed': False,
                'error': 'T3_EXTERNAL_EXEC is permanently blocked (fail-closed)',
            }

        if cur_status != 'pending_approval':
            if not outer_tx and con.in_transaction:
                con.rollback()
            return {
                'ok': False,
                'action_id': action_id,
                'tier': tier,
                'status': cur_status,
                'blocked': cur_status == 'blocked',
                'executed': False,
                'error': f'invalid_state_transition: action status is {cur_status}',
            }

        if not is_approve:
            eff_reason = reason.strip() or f'rejected_by:{actor}'
            con.execute(
                "UPDATE twin_action_audit SET status='rejected', reason=?, decided_at_ms=?, "
                "result_json=? WHERE action_id=?",
                (eff_reason, now_ms, json.dumps({'rejected': True, 'actor': actor}, ensure_ascii=False), action_id),
            )
            if not outer_tx:
                con.commit()
            return {
                'ok': True,
                'action_id': action_id,
                'tier': tier,
                'action_type': row['action_type'],
                'status': 'rejected',
                'executed': False,
                'reason': eff_reason,
            }

        payload = _safe_json_loads(row['payload_json'], {})
        act_type = str(row['action_type'])

        if tier == T2_LOCAL_MUTATE:
            handler = _WHITELISTED_T2_HANDLERS.get(act_type)
            if handler is None:
                con.execute(
                    "UPDATE twin_action_audit SET status='blocked', reason=?, decided_at_ms=?, executed_at_ms=NULL "
                    "WHERE action_id=?",
                    (f'T2_UNKNOWN_ACTION_BLOCKED:{act_type}', now_ms, action_id),
                )
                if not outer_tx:
                    con.commit()
                return {
                    'ok': False,
                    'action_id': action_id,
                    'tier': tier,
                    'status': 'blocked',
                    'blocked': True,
                    'executed': False,
                    'error': f'unknown T2 action_type: {act_type}',
                }
            try:
                res = handler(con, payload)
            except PermissionError as exc:
                err_msg = str(exc)
                con.execute(
                    "UPDATE twin_action_audit SET status='blocked', reason=?, decided_at_ms=?, "
                    "executed_at_ms=NULL, result_json=? WHERE action_id=?",
                    (
                        err_msg,
                        now_ms,
                        json.dumps({'blocked': True, 'executed': False, 'error': err_msg}, ensure_ascii=False),
                        action_id,
                    ),
                )
                if not outer_tx:
                    con.commit()
                return {
                    'ok': False,
                    'action_id': action_id,
                    'tier': tier,
                    'action_type': act_type,
                    'status': 'blocked',
                    'blocked': True,
                    'executed': False,
                    'error': err_msg,
                }
        elif tier == T1_DRAFT_LOCAL:
            raw_bt = payload.get('budget_tokens')
            res = draft_reply_as_twin(
                con,
                str(payload.get('prompt') or payload.get('query') or act_type),
                mode=str(payload.get('mode') or 'reply'),
                audience=str(payload.get('audience') or 'internal'),
                budget_tokens=900 if raw_bt is None else int(raw_bt),
            )
        else:  # T0_READ
            snap = build_three_layer_memory(con, query=str(payload.get('query') or ''))
            res = {
                'ok': True, 'episodic_count': len(snap['episodic']),
                'semantic_fact_count': len(snap['semantic']['facts']),
            }

        eff_reason = reason.strip() or f'approved_by:{actor}'
        con.execute(
            "UPDATE twin_action_audit SET status='executed', reason=?, decided_at_ms=?, executed_at_ms=?, "
            "result_json=? WHERE action_id=?",
            (eff_reason, now_ms, now_ms, json.dumps(res, ensure_ascii=False), action_id),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    return {
        'ok': True,
        'action_id': action_id,
        'tier': tier,
        'action_type': act_type,
        'status': 'executed',
        'blocked': False,
        'executed': True,
        'reason': eff_reason,
        'result': res,
    }


def query_action_audit(
    con: sqlite3.Connection,
    *,
    status: str | None = None,
    tier: str | None = None,
    limit: int = 50,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Query `twin_action_audit` cleanly on RO or RW connections."""
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, _ = rq.resolve_tz(tz_mode, cfg)
    if not rfts.has_table(con, 'twin_action_audit'):
        return {
            'ok': True,
            'tz': tz_mode,
            'tz_label': tz_label,
            'count': 0,
            'summary': {},
            'actions': [],
        }

    where: list[str] = []
    params: list[Any] = []
    if status and status != 'all':
        where.append('status = ?')
        params.append(status)
    if tier and tier != 'all':
        where.append('tier = ?')
        params.append(tier)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ''
    params.append(int(limit))

    rows = con.execute(
        f'SELECT * FROM twin_action_audit {where_sql} ORDER BY created_at_ms DESC LIMIT ?',
        params,
    ).fetchall()

    counts_rows = con.execute(
        'SELECT tier, status, COUNT(*) AS cnt FROM twin_action_audit GROUP BY tier, status'
    ).fetchall()
    summary: dict[str, int] = {}
    for cr in counts_rows:
        summary[f"{cr['tier']}:{cr['status']}"] = int(cr['cnt'])

    actions: list[dict[str, Any]] = []
    for r in rows:
        actions.append({
            'action_id': r['action_id'],
            'tier': r['tier'],
            'action_type': r['action_type'],
            'target_scope': r['target_scope'],
            'status': r['status'],
            'reason': r['reason'],
            'requested_by': r['requested_by'],
            'payload': _safe_json_loads(r['payload_json'], {}),
            'evidence': _safe_json_loads(r['evidence_json'], []),
            'result': _safe_json_loads(r['result_json'], {}),
            'created_at_ms': int(r['created_at_ms']),
            'created_at_iso': rq.fmt_iso_tz(int(r['created_at_ms']), tz),
            'decided_at_ms': int(r['decided_at_ms']) if r['decided_at_ms'] is not None else None,
            'executed_at_ms': int(r['executed_at_ms']) if r['executed_at_ms'] is not None else None,
        })

    return {
        'ok': True,
        'tz': tz_mode,
        'tz_label': tz_label,
        'count': len(actions),
        'summary': summary,
        'actions': actions,
    }
