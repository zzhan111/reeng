"""semantic_db.py — repository layer for reeng.db L1/L2/overrides/vocab/job_queue.

Bridges l0_utterances & l0_screen_spans into pure-function L1 inputs, persists L1/L2
results atomically, manages idempotent user_overrides, speaker_registry, and vocab_candidates.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import time
from typing import Any

import reeng_fts as rfts

from . import l1_engine as l1
from . import l2_engine as l2
from . import schema as sem_schema
from .ulid import new_ulid


def _now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------
# Screen Span Bridge (l0_screen_spans + l1_screen_spans -> ScreenSpanBundle)
# ---------------------------------------------------------------------------


def _map_l0_screen_row(row: sqlite3.Row) -> tuple[dict[str, Any], dict[str, Any] | None]:
    app = str(row['app_name'] or '')
    title = str(row['window_title'] or '')
    dom = row['domain']
    cat = str(row['category'] or 'other')

    is_mtg = l1._is_meeting_window(app, title, dom, cat)
    is_med, _, plat = l1._classify_media_span(app, title, dom, cat)
    eff_cat = (
        'meeting_active'
        if is_mtg
        else ('media_edu' if is_med and cat == 'media_edu' else ('media_ent' if is_med else cat))
    )

    focused = {
        'span_id': str(row['span_id']),
        'device_id': str(row['device_id']),
        'start_ms': int(row['start_ms']),
        'end_ms': int(row['end_ms']),
        'app_name': app,
        'window_title': title,
        'domain': dom,
        'category': eff_cat,
        'platform': plat,
        'redacted': bool(row['redacted']),
    }
    alive = None
    if is_mtg or is_med:
        alive = {**focused, 'span_kind': 'alive_special'}
    return focused, alive


def load_window_inputs(
    con: sqlite3.Connection,
    start_ms: int,
    end_ms: int,
    target_date: str,
    *,
    tz_offset_min: int = 480,
    pad_ms: int = 1_800_000,
) -> dict[str, Any]:
    """Load padded utterances, screen spans, speaker registry, prev_scenes, and active overrides."""
    sem_schema.ensure_semantic_schema(con)
    load_start = int(start_ms) - pad_ms
    load_end = int(end_ms) + pad_ms

    # Extend backward up to 6h if an existing midnight-spanning scene overlaps our window
    max_back = int(start_ms) - 6 * 3_600_000
    prev_rows = con.execute(
        "SELECT * FROM l1_scenes WHERE lifecycle != 'tombstoned' AND end_ms >= ? AND start_ms <= ? "
        "ORDER BY start_ms ASC",
        (load_start, load_end),
    ).fetchall()
    for r in prev_rows:
        if int(r['start_ms']) < load_start:
            load_start = max(max_back, int(r['start_ms']))

    if load_start < int(start_ms) - pad_ms:
        prev_rows = con.execute(
            "SELECT * FROM l1_scenes WHERE lifecycle != 'tombstoned' AND end_ms >= ? AND start_ms <= ? "
            "ORDER BY start_ms ASC",
            (load_start, load_end),
        ).fetchall()

    utt_rows = con.execute(
        'SELECT * FROM l0_utterances WHERE end_ms >= ? AND start_ms <= ? ORDER BY start_ms ASC, utterance_id ASC',
        (load_start, load_end),
    ).fetchall()
    utterances = [dict(r) for r in utt_rows]

    # Screen spans: combine l1_screen_spans and Phase 0's l0_screen_spans (non-redacted)
    focused_spans: list[dict[str, Any]] = []
    alive_special_spans: list[dict[str, Any]] = []
    if rfts.has_table(con, 'l1_screen_spans'):
        for r in con.execute(
            'SELECT * FROM l1_screen_spans WHERE redacted = 0 AND end_ms >= ? AND start_ms <= ? ORDER BY start_ms ASC',
            (load_start, load_end),
        ):
            d = dict(r)
            if d['span_kind'] == 'alive_special':
                alive_special_spans.append(d)
            else:
                focused_spans.append(d)
    if rfts.has_table(con, 'l0_screen_spans'):
        for r in con.execute(
            'SELECT span_id, device_id, capture_kind, start_ms, end_ms, app_name, window_title, domain, category, '
            'redacted '
            'FROM l0_screen_spans WHERE redacted = 0 AND end_ms >= ? AND start_ms <= ? ORDER BY start_ms ASC',
            (load_start, load_end),
        ):
            foc, alv = _map_l0_screen_row(r)
            focused_spans.append(foc)
            if alv is not None:
                alive_special_spans.append(alv)

    spk_dir: dict[str, dict[str, Any]] = {}
    for r in con.execute('SELECT * FROM speaker_registry'):
        spk_dir[r['speaker_ref']] = {
            'display_name': r['display_name'],
            'is_self': bool(r['is_self']),
            'name_source': r['name_source'],
            'calibration_state': r['calibration_state'],
        }
    aliases = {
        r['raw_speaker_key']: r['speaker_ref']
        for r in con.execute('SELECT raw_speaker_key, speaker_ref FROM speaker_aliases')
    }

    prev_scenes: list[dict[str, Any]] = []
    prev_ids: list[str] = []
    for r in prev_rows:
        sid = str(r['scene_id'])
        prev_ids.append(sid)
        uids = [
            ur['utterance_id']
            for ur in con.execute(
                'SELECT utterance_id FROM l1_scene_utterances WHERE scene_id=? ORDER BY local_idx ASC', (sid,)
            )
        ]
        prev_scenes.append({
            'scene_id': sid,
            'primary_date': r['primary_date'],
            'start_ms': int(r['start_ms']),
            'end_ms': int(r['end_ms']),
            'speech_ms': int(r['speech_ms']),
            'lifecycle': r['lifecycle'],
            'l1_content_hash': r['l1_content_hash'],
            'l1_rule_ver': r['l1_rule_ver'],
            'utterance_ids': uids,
        })

    # Active user_overrides targeting loaded scenes or created near this window
    ov_rows = con.execute(
        'SELECT * FROM user_overrides WHERE reverted_by IS NULL ORDER BY created_at_ms ASC'
    ).fetchall()
    prev_id_set = set(prev_ids)
    utt_id_set = {u['utterance_id'] for u in utterances}
    user_overrides: list[dict[str, Any]] = []
    for r in ov_rows:
        d = dict(r)
        try:
            payload = json.loads(d.get('payload_json') or '{}')
        except ValueError:
            payload = {}
        d['payload'] = payload
        tgt = str(d.get('target_scene_id') or '')
        op = d.get('op_type')
        if tgt in prev_id_set or op in ('split_scene', 'merge_scenes', 'revert_override'):
            if op == 'split_scene':
                uid = payload.get('split_before_utterance_id')
                fb = payload.get('fallback_start_ms')
                if (
                    (uid and uid in utt_id_set)
                    or (fb is not None and load_start <= int(fb) <= load_end)
                    or tgt in prev_id_set
                ):
                    user_overrides.append(d)
            elif op == 'merge_scenes':
                sids = {str(x) for x in (payload.get('scene_ids') or [])}
                if (
                    (sids & prev_id_set)
                    or tgt in prev_id_set
                    or (
                        payload.get('start_ms') is not None
                        and int(payload['start_ms']) <= load_end
                        and int(payload.get('end_ms') or 0) >= load_start
                    )
                ):
                    user_overrides.append(d)
            else:
                user_overrides.append(d)

    media_overlaps: list[dict[str, Any]] = []
    if rfts.has_table(con, 'media_overlaps') and rfts.has_table(con, 'media'):
        for r in con.execute(
            'SELECT mo.media_id, m.device_id, mo.other_source, mo.overlap_start_ms, mo.overlap_end_ms, mo.lag_ms, '
            'mo.score '
            'FROM media_overlaps mo JOIN media m ON m.media_id = mo.media_id '
            'WHERE mo.overlap_end_ms >= ? AND mo.overlap_start_ms <= ? ORDER BY mo.overlap_start_ms ASC',
            (load_start, load_end),
        ):
            other_src = str(r['other_source'] or '')
            other_dev = 'win' if 'win' in other_src.lower() else (other_src.split(':')[0] if other_src else '')
            media_overlaps.append({
                'media_id': str(r['media_id']),
                'device_id': str(r['device_id']),
                'other_source': other_src,
                'other_device_id': other_dev,
                'overlap_start_ms': int(r['overlap_start_ms']),
                'overlap_end_ms': int(r['overlap_end_ms']),
                'lag_ms': int(r['lag_ms'] or 0),
                'score': float(r['score'] or 0.0),
            })

    return {
        'window_bounds': {'start_ms': int(start_ms), 'end_ms': int(end_ms), 'target_date': target_date},
        'utterances': utterances,
        'screen_spans': {'focused_spans': focused_spans, 'alive_special_spans': alive_special_spans},
        'speaker_reg': {'directory': spk_dir, 'aliases': aliases},
        'prev_scenes': prev_scenes,
        'user_overrides': user_overrides,
        'media_overlaps': media_overlaps,
        'tz_offset_min': tz_offset_min,
    }


# ---------------------------------------------------------------------------
# Persistence & Job Enqueueing
# ---------------------------------------------------------------------------


def enqueue_job(
    con: sqlite3.Connection,
    *,
    job_type: str,
    target_key: str,
    priority: int = 50,
    payload: dict[str, Any] | None = None,
    not_before_ms: int = 0,
) -> str | None:
    """Enqueue an idempotent job into job_queue (deduped by active partial unique index)."""
    t_now = _now_ms()
    jid = new_ulid('job_', ts_ms=t_now)
    cur = con.execute(
        'INSERT OR IGNORE INTO job_queue '
        '(job_id, job_type, target_key, priority, status, attempts, not_before_ms, last_error, payload_json, '
        'created_at_ms, updated_at_ms) '
        "VALUES (?, ?, ?, ?, 'queued', 0, ?, NULL, ?, ?, ?)",
        (
            jid, job_type, target_key, int(priority), int(not_before_ms), json.dumps(payload or {}, ensure_ascii=False),
            t_now, t_now,
        ),
    )
    if cur.rowcount > 0:
        return jid
    con.execute(
        "UPDATE job_queue SET priority = MIN(priority, ?), updated_at_ms = ? "
        "WHERE job_type = ? AND target_key = ? AND status IN ('queued', 'deferred')",
        (int(priority), t_now, job_type, target_key),
    )
    row = con.execute(
        "SELECT job_id FROM job_queue WHERE job_type = ? AND target_key = ? "
        "AND status IN ('queued', 'running', 'deferred')",
        (job_type, target_key),
    ).fetchone()
    return str(row[0]) if row else None


L2_RETRY_BASE_MS = 3_600_000
L2_RETRY_MAX_MS = 12 * 3_600_000


def l2_retry_after_ms(con: sqlite3.Connection, scene_id: str, l2_cache_key: str) -> int:
    """When L2 may be queued again for this exact input after failed jobs; 0 when it never failed.

    A failed job already used up its own retries. L1 re-reads recent days on every tick, so without a pause an input
    the model cannot process is queued again for as long as its day stays in the window. The pause grows 1 h, 4 h,
    then 12 h, so an LLM outage still heals by itself. Changed content or a new prompt has a new key and starts clean.
    """
    failures = [
        int(r['updated_at_ms'])
        for r in con.execute(
            "SELECT payload_json, updated_at_ms FROM job_queue "
            "WHERE job_type = 'l2_extract' AND target_key = ? AND status = 'failed'",
            (scene_id,),
        )
        if json.loads(r['payload_json'] or '{}').get('l2_cache_key') == l2_cache_key
    ]
    if not failures:
        return 0
    return max(failures) + min(L2_RETRY_MAX_MS, L2_RETRY_BASE_MS * 4 ** (len(failures) - 1))


def compute_l2_priority(scn: dict[str, Any], *, now_ms: int | None = None, extraction_mode: str = 'default') -> int:
    """Compute layered priority for L2 jobs (lower number = higher priority).

    5  : zero-LLM rule fastpath (ambient_noise, non-commentary media, declined, trivial fragments)
    15 : recent (<=36h) short/medium meeting / call (<600 utts)
    20 : recent (<=36h) mega meeting / call (>=600 utts) so marathons don't starve short meetings
    22 : recent (<=36h) substantial in_person_chat (>=10 utts)
    25 : older short/medium meeting / call
    30 : older mega meeting / call (>=600 utts)
    38 : recent short in_person_chat
    42 : recent solo_memo
    45 : older in_person_chat
    60 : older solo_memo / mixed_uncertain
    """
    ts_now = _now_ms() if now_ms is None else int(now_ms)
    st = str(scn.get('scene_type') or 'mixed_uncertain')
    gov = scn.get('governance') or {}
    notice = str((gov.get('consent') or {}).get('notice_status') or 'unknown')
    if notice == 'declined_must_purge':
        return 5
    if st == 'ambient_noise' and extraction_mode == 'default':
        return 5
    if st == 'media_consumption' and not bool(scn.get('has_user_commentary')) and extraction_mode == 'default':
        return 5
    if l2.is_trivial_fragment_bundle(scn, extraction_mode=extraction_mode):
        return 5

    end_ms = int(scn.get('end_ms') or scn.get('start_ms') or 0)
    is_recent = (ts_now - end_ms) <= 36 * 3_600_000
    utt_cnt = len(scn.get('utterances') or [])
    if st in ('meeting', 'call'):
        if is_recent:
            return 20 if utt_cnt >= 600 else 15
        return 30 if utt_cnt >= 600 else 25
    if st == 'in_person_chat':
        if is_recent:
            return 22 if utt_cnt >= 10 else 38
        return 45
    if st == 'solo_memo':
        return 42 if is_recent else 60
    return 45 if is_recent else 60


def retire_scene_facts(con: sqlite3.Connection, scene_id: str, *, reason: str, now_ms: int) -> int:
    """Retract every active memory_fact distilled from `scene_id` (the scene was deleted or merged away).

    Retracted facts leave the fact FTS index, so recall and context blocks stop returning them. Facts in other
    scenes that only these superseded become active again in the same transaction.
    """
    if not rfts.has_table(con, 'memory_facts'):
        return 0
    rows = con.execute(
        "SELECT fact_id, fact_type, subject_ref, predicate, object_value, meta_json FROM memory_facts "
        "WHERE source_scene_id = ? AND status = 'active'",
        (scene_id,),
    ).fetchall()
    for r in rows:
        try:
            meta = json.loads(r['meta_json'] or '{}')
        except ValueError:
            meta = {}
        meta['retired_reason'] = reason
        con.execute(
            "UPDATE memory_facts SET status='retracted', valid_to_ms=?, meta_json=?, updated_at_ms=? WHERE fact_id=?",
            (now_ms, json.dumps(meta, ensure_ascii=False), now_ms, r['fact_id']),
        )
        sem_schema.upsert_fact_fts(
            con, r['fact_id'], r['fact_type'], r['subject_ref'], r['predicate'], r['object_value'], status='retracted',
        )
    if rows:
        from . import l3_engine as l3

        l3.restore_superseded_victims(
            con, [str(r['fact_id']) for r in rows], reason=f'superseder_{reason}', now_ms=now_ms,
        )
    return len(rows)


def _tombstone_scene(
    con: sqlite3.Connection,
    scene_id: str,
    *,
    reason: str,
    now_ms: int,
) -> None:
    old_row = con.execute('SELECT primary_date FROM l1_scenes WHERE scene_id = ?', (scene_id,)).fetchone()
    pdate = (
        old_row['primary_date']
        if old_row
        else dt.datetime.fromtimestamp(now_ms / 1000.0, dt.timezone.utc).strftime('%Y-%m-%d')
    )
    con.execute(
        "UPDATE l1_scenes SET lifecycle = 'tombstoned', updated_at_ms = ? WHERE scene_id = ?", (now_ms, scene_id)
    )
    sem_schema.delete_l2_fts_for_scene(con, scene_id)
    retire_scene_facts(con, scene_id, reason=f'scene_tombstoned:{reason}', now_ms=now_ms)
    con.execute(
        'INSERT OR IGNORE INTO tombstones (entity_type, entity_id, primary_date, reason, purged_at_ms) '
        "VALUES ('scene', ?, ?, ?, ?)",
        (scene_id, pdate, reason, now_ms),
    )
    con.execute(
        "UPDATE job_queue SET status = 'done', last_error = ?, updated_at_ms = ? "
        "WHERE target_key = ? AND job_type IN ('l2_extract', 'l2_media_notes', 'l3_distill') "
        "AND status IN ('queued', 'deferred')",
        (f'cancelled_tombstoned:{reason}'[:400], now_ms, scene_id),
    )


def persist_l1_window(
    con: sqlite3.Connection,
    result: dict[str, Any],
    *,
    enqueue_l2: bool = True,
    l2_priority: int | None = None,
) -> dict[str, Any]:
    """Atomically persist L1 scenes, utterance links, redirects, tombstones, and L2 jobs."""
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    now_ms = _now_ms()
    persisted = 0
    l2_queued = 0
    l2_cooling_down = 0
    redirects_written = 0
    orphans_tombstoned = 0
    try:
        sem_schema.ensure_semantic_schema(con)
        for scn in result.get('scenes') or []:
            sid = str(scn['scene_id'])
            # Preserve untouched sealed/edited scene timestamp if content hash unchanged and lifecycle wasn't bumped
            prev_row = con.execute(
                'SELECT l1_content_hash, l1_rule_ver, lifecycle, start_ms, end_ms FROM l1_scenes WHERE scene_id = ?',
                (sid,),
            ).fetchone()
            unchanged = (
                prev_row is not None
                and prev_row['l1_content_hash'] == scn['l1_content_hash']
                and prev_row['l1_rule_ver'] == scn['l1_rule_ver']
                and prev_row['lifecycle'] == scn['lifecycle']
                # the hash covers the words, not their time: a recording can move
                and (prev_row['start_ms'], prev_row['end_ms']) == (int(scn['start_ms']), int(scn['end_ms']))
            )
            if not unchanged:
                con.execute(
                    'INSERT INTO l1_scenes '
                    '(scene_id, primary_date, start_ms, end_ms, speech_ms, spans_midnight, lifecycle, tx_state, '
                    'scene_type, scene_type_confidence, media_subtype, media_ingest_path, has_user_commentary, '
                    'primary_device_id, tracks_json, sub_windows_json, meta_json, governance_json, '
                    'l1_cache_key, l1_content_hash, l1_rule_ver, l1_degraded_no_llm, split_from_scene_id, '
                    'updated_at_ms) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
                    'ON CONFLICT(scene_id) DO UPDATE SET '
                    'primary_date=excluded.primary_date, start_ms=excluded.start_ms, end_ms=excluded.end_ms, '
                    'speech_ms=excluded.speech_ms, spans_midnight=excluded.spans_midnight, '
                    'lifecycle=excluded.lifecycle, '
                    'tx_state=excluded.tx_state, scene_type=excluded.scene_type, '
                    'scene_type_confidence=excluded.scene_type_confidence, media_subtype=excluded.media_subtype, '
                    'media_ingest_path=excluded.media_ingest_path, has_user_commentary=excluded.has_user_commentary, '
                    'primary_device_id=excluded.primary_device_id, tracks_json=excluded.tracks_json, '
                    'sub_windows_json=excluded.sub_windows_json, meta_json=excluded.meta_json, '
                    'governance_json=excluded.governance_json, l1_cache_key=excluded.l1_cache_key, '
                    'l1_content_hash=excluded.l1_content_hash, l1_rule_ver=excluded.l1_rule_ver, '
                    'l1_degraded_no_llm=excluded.l1_degraded_no_llm, split_from_scene_id=excluded.split_from_scene_id, '
                    'updated_at_ms=excluded.updated_at_ms',
                    (
                        sid,
                        scn['primary_date'],
                        int(scn['start_ms']),
                        int(scn['end_ms']),
                        int(scn['speech_ms']),
                        1 if scn.get('spans_midnight') else 0,
                        scn['lifecycle'],
                        scn['tx_state'],
                        scn['scene_type'],
                        float(scn['scene_type_confidence']),
                        scn.get('media_subtype'),
                        scn.get('media_ingest_path'),
                        1 if scn.get('has_user_commentary') else 0,
                        scn['primary_device_id'],
                        json.dumps(scn.get('tracks') or [], ensure_ascii=False),
                        json.dumps(scn.get('sub_windows') or [], ensure_ascii=False),
                        json.dumps(scn.get('meta') or {}, ensure_ascii=False),
                        json.dumps(scn.get('governance') or {}, ensure_ascii=False),
                        scn['l1_cache_key'],
                        scn['l1_content_hash'],
                        scn['l1_rule_ver'],
                        1 if scn.get('l1_degraded_no_llm') else 0,
                        scn.get('split_from_scene_id'),
                        int(scn.get('updated_at_ms') or now_ms),
                    ),
                )
                con.execute('DELETE FROM l1_scene_utterances WHERE scene_id = ?', (sid,))
                utt_links = [
                    (
                        sid,
                        int(u['local_idx']),
                        u['utterance_id'],
                        str(u.get('track_role') or 'primary'),
                        str(u.get('effective_speaker_ref') or 'spk:unknown'),
                        1 if u.get('speaker_interpolated') else 0,
                        u['utterance_id'],
                    )
                    for u in (scn.get('utterances') or [])
                ]
                con.executemany(
                    'INSERT INTO l1_scene_utterances '
                    '(scene_id, local_idx, utterance_id, track_role, effective_speaker_ref, speaker_interpolated) '
                    # an utterance can be gone by now: a retranscribed recording replaces its lines
                    'SELECT ?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM l0_utterances WHERE utterance_id = ?)',
                    utt_links,
                )
                persisted += 1

            # Enqueue L2 if sealed/edited and no matching active L2 extraction for current digest
            if enqueue_l2 and scn['lifecycle'] in ('sealed', 'edited'):
                mode = l2.base_extraction_mode(scn['scene_type'], scn.get('has_user_commentary'))
                expected_llm = l2.compute_l2_cache_key(scn, extraction_mode=mode)
                active_l2 = con.execute(
                    'SELECT l2_cache_key FROM l2_extractions WHERE scene_id = ? AND extraction_mode = ? '
                    'AND is_active = 1',
                    (sid, mode),
                ).fetchone()
                need_l2 = active_l2 is None
                if active_l2 is not None:
                    expected_fast = l2.compute_l2_cache_key(
                        scn, extraction_mode=mode, model_id='rule_fastpath', backend_tag='cpu',
                        prompt_ver=l2.PROMPT_VERSIONS['rule_fastpath'],
                    )
                    if str(active_l2[0]) not in (expected_fast, expected_llm):
                        need_l2 = True
                if need_l2 and l2_retry_after_ms(con, sid, expected_llm) > now_ms:
                    l2_cooling_down += 1
                elif need_l2:
                    eff_prio = (
                        int(l2_priority)
                        if l2_priority is not None
                        else compute_l2_priority(scn, now_ms=now_ms, extraction_mode=mode)
                    )
                    jid = enqueue_job(
                        con, job_type='l2_extract', target_key=sid, priority=eff_prio,
                        payload={'extraction_mode': mode, 'l2_cache_key': expected_llm},
                    )
                    if jid:
                        l2_queued += 1

        # Redirects & tombstones for N-to-1 absorbed or superseded scenes
        redirected_from: set[str] = set()
        for red in result.get('redirects') or []:
            f_sid = str(red['from_scene_id'])
            t_sid = str(red['to_scene_id'])
            reason = str(red.get('reason') or 'auto_merge')
            c_ms = int(red.get('created_at_ms') or now_ms)
            con.execute(
                'INSERT INTO l1_scene_redirects (from_scene_id, to_scene_id, reason, created_at_ms) '
                'VALUES (?, ?, ?, ?) ON CONFLICT(from_scene_id) DO UPDATE '
                'SET to_scene_id=excluded.to_scene_id, reason=excluded.reason',
                (f_sid, t_sid, reason, c_ms),
            )
            _tombstone_scene(con, f_sid, reason='merged_away', now_ms=now_ms)
            redirected_from.add(f_sid)
            redirects_written += 1

        # Tombstone orphaned prev_scenes strictly within recomputed window that vanished without redirect
        for o_sid in result.get('orphaned_scene_ids') or []:
            o_sid_str = str(o_sid)
            if o_sid_str and o_sid_str not in redirected_from:
                _tombstone_scene(con, o_sid_str, reason='recomputed_orphan', now_ms=now_ms)
                orphans_tombstoned += 1

        for oid in result.get('applied_override_ids') or []:
            con.execute(
                'UPDATE user_overrides SET applied_at_ms = COALESCE(applied_at_ms, ?) WHERE override_id = ?',
                (now_ms, oid),
            )

        if started_tx:
            con.commit()
        return {
            'ok': True,
            'persisted_scenes': persisted,
            'l2_queued': l2_queued,
            'l2_cooling_down': l2_cooling_down,
            'redirects': redirects_written,
            'orphans_tombstoned': orphans_tombstoned,
        }
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise


def load_scene_bundle(con: sqlite3.Connection, scene_id: str) -> dict[str, Any] | None:
    """Reconstruct an L1ToL2Bundle from reeng.db for L2 extraction."""
    row = con.execute('SELECT * FROM l1_scenes WHERE scene_id = ?', (scene_id,)).fetchone()
    if row is None:
        return None
    utt_rows = con.execute(
        'SELECT u.*, su.local_idx, su.track_role, su.effective_speaker_ref, su.speaker_interpolated '
        'FROM l1_scene_utterances su '
        'JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
        'WHERE su.scene_id = ? ORDER BY su.local_idx ASC',
        (scene_id,),
    ).fetchall()
    reg_rows = {r['speaker_ref']: dict(r) for r in con.execute('SELECT * FROM speaker_registry')}
    utterances: list[dict[str, Any]] = []
    spk_dir: dict[str, dict[str, Any]] = {}
    for ur in utt_rows:
        ref = str(ur['effective_speaker_ref'] or ur['speaker_ref'] or 'spk:unknown')
        if ref not in spk_dir:
            reg = reg_rows.get(ref) or {}
            disp = reg.get('display_name') or default_speaker_label(ref) or ref
            spk_dir[ref] = {
                'display_name': disp,
                'is_self': bool(reg.get('is_self') or ref == 'spk:self'),
                'confidence': float(ur['speaker_confidence'] or 0.8),
                'provisional': bool(ur['speaker_provisional']),
            }
        utterances.append({
            'local_idx': int(ur['local_idx']),
            'utterance_id': str(ur['utterance_id']),
            'source_adapter': ur['source_adapter'],
            'device_id': ur['device_id'],
            'channel': ur['channel'],
            'start_ms': int(ur['start_ms']),
            'end_ms': int(ur['end_ms']),
            'ts_precision': ur['ts_precision'],
            'text_raw': ur['text_raw'],
            'text_clean': ur['text_clean'],
            'raw_speaker_id': ur['raw_speaker_id'],
            'speaker_ref': ref,
            'effective_speaker_ref': ref,
            'speaker_interpolated': bool(ur['speaker_interpolated']),
            'probable_echo': ur['track_role'] == 'probable_echo',
            'track_role': ur['track_role'],
            'audio_events': json.loads(ur['audio_events_json'] or '[]'),
            'audio_available': bool(ur['audio_available']),
            'audio_chunk_id': l1.audio_chunk_id(dict(ur)),
        })

    hotwords: dict[str, Any] = {'bias_terms': [], 'replace_rules': []}
    if rfts.has_table(con, 'vocab_candidates'):
        for vr in con.execute(
            "SELECT canonical_term, rule_mode, surface_variant FROM vocab_candidates "
            "WHERE status IN ('approved', 'pinned') "
            "ORDER BY CASE status WHEN 'pinned' THEN 0 ELSE 1 END, score DESC LIMIT 30"
        ):
            term = str(vr['canonical_term'] or '').strip()
            surf = str(vr['surface_variant'] or '').strip()
            if term and term not in hotwords['bias_terms']:
                hotwords['bias_terms'].append(term)
            if vr['rule_mode'] == 'replace_rule' and surf and term and surf != term:
                hotwords['replace_rules'].append({'surface': surf, 'canonical': term})

    return {
        'schema_version': 'l1.v1',
        'hotwords': hotwords,
        'scene_id': str(row['scene_id']),
        'primary_date': row['primary_date'],
        'start_ms': int(row['start_ms']),
        'end_ms': int(row['end_ms']),
        'speech_ms': int(row['speech_ms']),
        'spans_midnight': bool(row['spans_midnight']),
        'lifecycle': row['lifecycle'],
        'tx_state': row['tx_state'],
        'scene_type': row['scene_type'],
        'scene_type_confidence': float(row['scene_type_confidence']),
        'media_subtype': row['media_subtype'],
        'media_ingest_path': row['media_ingest_path'],
        'has_user_commentary': bool(row['has_user_commentary']),
        'primary_device_id': row['primary_device_id'],
        'tracks': json.loads(row['tracks_json'] or '[]'),
        'sub_windows': json.loads(row['sub_windows_json'] or '[]'),
        'meta': json.loads(row['meta_json'] or '{}'),
        'governance': json.loads(row['governance_json'] or '{}'),
        'speaker_directory': spk_dir,
        'utterances': utterances,
        'l1_cache_key': row['l1_cache_key'],
        'l1_content_hash': row['l1_content_hash'],
        'l1_rule_ver': row['l1_rule_ver'],
    }


def _upsert_vocab_candidates(
    con: sqlite3.Connection,
    scene_id: str,
    candidates: list[dict[str, Any]],
    now_ms: int,
) -> int:
    count = 0
    for c in candidates:
        term = c['canonical_term']
        kind = c['kind']
        rule_mode = c.get('rule_mode') or 'bias_only'
        variant = c.get('surface_variant') or ''
        occ = max(1, int(c.get('occurrence_count') or 1))
        row = con.execute(
            'SELECT candidate_id, scene_ids_json, occurrence_count, status FROM vocab_candidates '
            'WHERE canonical_term = ? AND rule_mode = ? AND surface_variant = ?',
            (term, rule_mode, variant),
        ).fetchone()
        kind_w = 1.5 if kind in ('person', 'project') else 1.0
        if row is None:
            sids = [scene_id]
            sc_cnt = 1
            score = round(occ * kind_w, 3)
            con.execute(
                'INSERT INTO vocab_candidates '
                '(candidate_id, canonical_term, kind, rule_mode, surface_variant, status, scene_count, '
                'occurrence_count, scene_ids_json, score, first_seen_ms, last_seen_ms, sync_state, updated_at_ms) '
                "VALUES (?, ?, ?, ?, ?, 'candidate', ?, ?, ?, ?, ?, ?, 'local_only', ?)",
                (
                    new_ulid('voc_', ts_ms=now_ms), term, kind, rule_mode, variant, sc_cnt, occ, json.dumps(sids),
                    score, now_ms, now_ms, now_ms,
                ),
            )
        else:
            sids = json.loads(row['scene_ids_json'] or '[]')
            if scene_id not in sids:
                sids.append(scene_id)
                new_occ = int(row['occurrence_count']) + occ
            else:
                new_occ = max(int(row['occurrence_count']), occ)
            sc_cnt = len(sids)
            status = row['status']
            if status == 'candidate' and sc_cnt >= 2:
                status = 'pending_review'
            score = round((new_occ + sc_cnt) * kind_w, 3)
            con.execute(
                'UPDATE vocab_candidates SET status=?, scene_count=?, occurrence_count=?, scene_ids_json=?, '
                'score=?, last_seen_ms=?, updated_at_ms=? WHERE candidate_id=?',
                (status, sc_cnt, new_occ, json.dumps(sids), score, now_ms, now_ms, row['candidate_id']),
            )
        count += 1
    return count


def persist_l2_extraction(
    con: sqlite3.Connection,
    bundle: dict[str, Any],
    extraction: dict[str, Any],
    *,
    is_active: bool = True,
) -> dict[str, Any]:
    """Persist one L2 extraction, update l2_extractions_fts, and update vocab_candidates."""
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    now_ms = _now_ms()
    try:
        sem_schema.ensure_semantic_schema(con)
        sid = str(extraction['scene_id'])
        ck = str(extraction['l2_cache_key'])
        mode = str(extraction['extraction_mode'])
        status = str(extraction['extraction_status'])
        prov = extraction.get('provenance') or {}
        payload_json = json.dumps(extraction, ensure_ascii=False)
        l3_exp = 1 if (extraction.get('l3_handoff') or {}).get('exportable') else 0

        if is_active:
            # The base modes replace each other: a scene that turned from meeting into commented media (or back)
            # must not keep its previous extraction active next to the new one.
            for m in l2.BASE_EXTRACTION_MODES if mode in l2.BASE_EXTRACTION_MODES else (mode,):
                con.execute(
                    'UPDATE l2_extractions SET is_active = 0 '
                    'WHERE scene_id = ? AND extraction_mode = ? AND l2_cache_key != ?',
                    (sid, m, ck),
                )
                sem_schema.delete_l2_fts_for_scene(con, sid, extraction_mode=m)

        con.execute(
            'INSERT INTO l2_extractions '
            '(scene_id, l2_cache_key, extraction_mode, extraction_status, is_active, model_id, '
            'prompt_ver, policy_ver, payload_json, l3_exportable, generated_at_ms) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?) '
            'ON CONFLICT(scene_id, l2_cache_key) DO UPDATE SET '
            'extraction_status=excluded.extraction_status, is_active=excluded.is_active, '
            'model_id=excluded.model_id, prompt_ver=excluded.prompt_ver, policy_ver=excluded.policy_ver, '
            'payload_json=excluded.payload_json, l3_exportable=excluded.l3_exportable, '
            'generated_at_ms=excluded.generated_at_ms',
            (
                sid, ck, mode, status, 1 if is_active else 0,
                str(prov.get('model_id') or 'unknown'),
                str(prov.get('prompt_version') or 'unknown'),
                str(prov.get('policy_version') or l2.POLICY_VERSION),
                payload_json, l3_exp, int(extraction.get('generated_at_ms') or now_ms),
            ),
        )
        sem_schema.upsert_l2_fts(con, sid, ck, mode, payload_json, is_active=is_active)

        vocab_cnt = 0
        if is_active:
            vcands = l2.extract_vocab_candidates(bundle, extraction)
            if vcands:
                vocab_cnt = _upsert_vocab_candidates(con, sid, vcands, now_ms)

        if started_tx:
            con.commit()
        return {'ok': True, 'scene_id': sid, 'l2_cache_key': ck, 'status': status, 'vocab_upserted': vocab_cnt}
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise


def repair_active_l2(
    con: sqlite3.Connection,
    *,
    dry_run: bool = True,
    scene_ids: list[str] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Leave one active base extraction on scenes that have two, and distill their facts again from it.

    The one matching the scene's current type stays. Such scenes date from before `persist_l2_extraction` made the
    base modes replace each other. Dry run by default: check the listed scenes first, because a real meeting that L1
    mistook for media would lose its meeting facts. For those, override the scene type instead.
    """
    report: dict[str, Any] = {'ok': True, 'dry_run': dry_run, 'scenes': [], 'distill': None}
    started_tx = not dry_run and not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        rows = con.execute(
            'SELECT l.*, s.scene_type, s.has_user_commentary, s.primary_date, s.start_ms, s.end_ms '
            'FROM l2_extractions l JOIN l1_scenes s ON s.scene_id = l.scene_id '
            "WHERE l.is_active = 1 AND s.lifecycle != 'tombstoned' "
            "AND l.extraction_mode IN ('default', 'commentary_only') ORDER BY s.start_ms, l.generated_at_ms",
        ).fetchall()
        by_scene: dict[str, list[sqlite3.Row]] = {}
        for r in rows:
            if scene_ids is None or r['scene_id'] in scene_ids:
                by_scene.setdefault(str(r['scene_id']), []).append(r)
        repaired: list[str] = []
        for sid, active in by_scene.items():
            want = l2.base_extraction_mode(active[0]['scene_type'], active[0]['has_user_commentary'])
            keep = next((r for r in reversed(active) if r['extraction_mode'] == want), None)
            if len(active) < 2 or keep is None:
                continue
            drop = [r for r in active if r is not keep]
            report['scenes'].append({
                'scene_id': sid,
                'primary_date': keep['primary_date'],
                'minutes': round((int(keep['end_ms']) - int(keep['start_ms'])) / 60_000, 1),
                'scene_type': keep['scene_type'],
                'keep': {'extraction_mode': want, 'title': json.loads(keep['payload_json']).get('title')},
                'drop': [
                    {'extraction_mode': r['extraction_mode'], 'title': json.loads(r['payload_json']).get('title')}
                    for r in drop
                ],
                'active_facts': dict(con.execute(
                    "SELECT fact_type, COUNT(*) FROM memory_facts WHERE source_scene_id = ? AND status = 'active' "
                    'GROUP BY fact_type', (sid,),
                ).fetchall()),
            })
            if dry_run:
                continue
            for r in drop:
                con.execute(
                    'UPDATE l2_extractions SET is_active = 0 WHERE scene_id = ? AND l2_cache_key = ?',
                    (sid, r['l2_cache_key']),
                )
            sem_schema.delete_l2_fts_for_scene(con, sid)
            for r in con.execute(
                'SELECT * FROM l2_extractions WHERE scene_id = ? AND is_active = 1', (sid,),
            ).fetchall():
                sem_schema.upsert_l2_fts(con, sid, r['l2_cache_key'], r['extraction_mode'], r['payload_json'])
            # Its recorded run distilled the dropped row's content, so L3 must not take the scene for done
            con.execute(
                'DELETE FROM l3_distill_runs WHERE scene_id = ? AND l2_cache_key = ?', (sid, keep['l2_cache_key']),
            )
            repaired.append(sid)
        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise
    if repaired:
        from . import l3_engine as l3

        report['distill'] = l3.distill_l3_memory(con, scene_ids=repaired, llm_client=None, now_ms=now_ms)
    return report


# ---------------------------------------------------------------------------
# Privacy Gate
# ---------------------------------------------------------------------------


def _is_privacy_blocked(governance_json: str | None) -> bool:
    try:
        gov = json.loads(governance_json or '{}')
    except (TypeError, ValueError):
        gov = {}
    if not isinstance(gov, dict):
        return False
    consent = gov.get('consent') if isinstance(gov.get('consent'), dict) else {}
    return bool(
        gov.get('local_private_lock')
        or consent.get('notice_status') == 'declined_must_purge'
        or 'regulated_restricted' in (consent.get('capture_context'), gov.get('capture_context'))
    )


def blocked_scene_info(con: sqlite3.Connection) -> tuple[frozenset[str], list[tuple[int, int]]]:
    """(ids of scenes that must not leave this machine, time ranges of the privacy-blocked ones).

    A tombstoned scene was replaced by re-segmentation and its time belongs to other scenes now, so its range only
    counts when the scene itself was privacy-blocked.
    """
    if not rfts.has_table(con, 'l1_scenes'):
        return frozenset(), []
    blocked: set[str] = set()
    ranges: list[tuple[int, int]] = []
    for row in con.execute('SELECT scene_id, lifecycle, governance_json, start_ms, end_ms FROM l1_scenes'):
        private = _is_privacy_blocked(row['governance_json'])
        if private or str(row['lifecycle'] or '') == 'tombstoned':
            blocked.add(str(row['scene_id']))
        if private and row['start_ms'] is not None and row['end_ms'] is not None:
            ranges.append((int(row['start_ms']), int(row['end_ms'])))
    return frozenset(blocked), ranges


def blocked_scene_ids(con: sqlite3.Connection) -> frozenset[str]:
    return blocked_scene_info(con)[0]


# ---------------------------------------------------------------------------
# User Overrides, Speaker Rename & Read-Time Projection
# ---------------------------------------------------------------------------


def strict_bool(value: Any, name: str) -> bool:
    """A JSON boolean, also when a client sent it as text: `bool('false')` is True."""
    if isinstance(value, bool):
        return value
    text = value.strip().lower() if isinstance(value, str) else None
    if text not in ('true', 'false'):
        raise ValueError(f'{name} must be true or false')
    return text == 'true'


_VALID_OVERRIDE_OPS = frozenset({
    'split_scene', 'merge_scenes', 'override_type', 'override_governance', 'review_l2_item', 'revert_override',
})


def apply_user_override(
    con: sqlite3.Connection,
    *,
    op_type: str,
    target_scene_id: str | None,
    payload: dict[str, Any],
    origin_device: str = 'cli',
    override_id: str | None = None,
) -> dict[str, Any]:
    """Idempotently record a user override and enqueue minimal recompute when needed."""
    if op_type not in _VALID_OVERRIDE_OPS:
        raise ValueError(f'unsupported op_type: {op_type!r}')
    if op_type == 'override_governance':
        flags = {k: strict_bool(payload[k], k) for k in ('legal_hold', 'local_private_lock') if k in payload}
        payload = {**payload, **flags}
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    now_ms = _now_ms()
    oid = override_id or new_ulid('ovr_', ts_ms=now_ms)
    try:
        sem_schema.ensure_semantic_schema(con)
        cur = con.execute(
            'INSERT OR IGNORE INTO user_overrides '
            '(override_id, target_scene_id, op_type, payload_json, origin_device, created_at_ms, applied_at_ms, '
            'reverted_by) '
            'VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
            (oid, target_scene_id, op_type, json.dumps(payload, ensure_ascii=False), origin_device, now_ms),
        )
        inserted = cur.rowcount > 0
        queued_job = None
        if inserted:
            if op_type == 'revert_override':
                rev_id = str(payload.get('revert_override_id') or '')
                if rev_id:
                    con.execute('UPDATE user_overrides SET reverted_by = ? WHERE override_id = ?', (oid, rev_id))
            if op_type in ('split_scene', 'merge_scenes'):
                pdate = None
                if target_scene_id:
                    r = con.execute(
                        'SELECT primary_date FROM l1_scenes WHERE scene_id = ?', (target_scene_id,)
                    ).fetchone()
                    pdate = r['primary_date'] if r else None
                tkey = pdate or dt.datetime.fromtimestamp(now_ms / 1000.0, dt.timezone.utc).strftime('%Y-%m-%d')
                queued_job = enqueue_job(
                    con, job_type='l1_window', target_key=tkey, priority=10, payload={'override_id': oid}
                )
            elif op_type in ('override_type', 'override_governance') and target_scene_id:
                scn = con.execute(
                    'SELECT scene_type, media_subtype, governance_json FROM l1_scenes WHERE scene_id = ?',
                    (target_scene_id,),
                ).fetchone()
                if scn is not None:
                    if op_type == 'override_type' and payload.get('scene_type'):
                        con.execute(
                            "UPDATE l1_scenes SET scene_type=?, media_subtype=?, lifecycle='edited', updated_at_ms=? "
                            "WHERE scene_id=?",
                            (
                                payload['scene_type'], payload.get('media_subtype', scn['media_subtype']), now_ms,
                                target_scene_id,
                            ),
                        )
                    elif op_type == 'override_governance':
                        gov = json.loads(scn['governance_json'] or '{}')
                        if payload.get('notice_status'):
                            gov.setdefault('consent', {})['notice_status'] = payload['notice_status']
                        if 'legal_hold' in payload:
                            gov.setdefault('retention', {})['legal_hold'] = payload['legal_hold']
                        if 'local_private_lock' in payload:
                            gov['local_private_lock'] = payload['local_private_lock']
                        con.execute(
                            "UPDATE l1_scenes SET governance_json=?, lifecycle='edited', updated_at_ms=? "
                            "WHERE scene_id=?",
                            (json.dumps(gov, ensure_ascii=False), now_ms, target_scene_id),
                        )
                    con.execute('UPDATE user_overrides SET applied_at_ms=? WHERE override_id=?', (now_ms, oid))
                    queued_job = enqueue_job(
                        con, job_type='l2_extract', target_key=target_scene_id, priority=10,
                        payload={'override_id': oid},
                    )
            elif op_type == 'review_l2_item':
                # Pure read-overlay: zero L1/L2 recompute
                con.execute('UPDATE user_overrides SET applied_at_ms=? WHERE override_id=?', (now_ms, oid))

        if started_tx:
            con.commit()
        return {'ok': True, 'override_id': oid, 'inserted': inserted, 'queued_job_id': queued_job}
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise


def rename_speaker(
    con: sqlite3.Connection,
    speaker_ref: str,
    display_name: str,
    *,
    bind_raw_keys: list[str] | None = None,
    is_self: bool = False,
) -> dict[str, Any]:
    """Update speaker_registry display_name (zero L1/L2 recompute on rename-only).

    Exception: the first name for an anonymous batch voice cluster (`spk:wincl:<n>`) re-runs the days that carry
    it, because L1 treats anonymous and named clusters differently.
    """
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    now_ms = _now_ms()
    rebound_scenes = 0
    repointed_claims = 0
    try:
        sem_schema.ensure_semantic_schema(con)
        if str(speaker_ref).startswith(('spk:wincl:', 'spk:mobile:')):
            # a ReEng-owned voice already merged into someone is that person now: renaming would split them again
            row = con.execute(
                'SELECT speaker_ref FROM speaker_aliases WHERE raw_speaker_key IN (?, ?) AND speaker_ref != ? LIMIT 1',
                (speaker_ref[4:], speaker_ref, speaker_ref),
            ).fetchone()
            if row is not None and row[0]:
                raise ValueError(f'{speaker_ref} is merged into {row[0]}; rename {row[0]} instead')
        prev_reg = con.execute(
            'SELECT name_source FROM speaker_registry WHERE speaker_ref = ?', (speaker_ref,)
        ).fetchone()
        first_cluster_name = str(speaker_ref).startswith('spk:wincl:') and (
            prev_reg is None or str(prev_reg[0] or 'diarization_label') == 'diarization_label'
        )
        self_flag = 1 if (is_self or speaker_ref == 'spk:self') else 0
        cal = 'confirmed' if self_flag else 'claimed'
        con.execute(
            'INSERT INTO speaker_registry (speaker_ref, display_name, name_source, is_self, calibration_state, '
            'updated_at_ms) '
            "VALUES (?, ?, 'claimed', ?, ?, ?) "
            'ON CONFLICT(speaker_ref) DO UPDATE SET '
            "display_name=excluded.display_name, name_source='claimed', "
            'is_self=MAX(speaker_registry.is_self, excluded.is_self), '
            "calibration_state=CASE WHEN speaker_registry.calibration_state = 'confirmed' THEN 'confirmed' "
            'ELSE excluded.calibration_state END, updated_at_ms=excluded.updated_at_ms',
            (speaker_ref, display_name.strip(), self_flag, cal, now_ms),
        )
        sem_schema.reindex_speaker_facts(con, speaker_ref)
        dates_to_recompute: set[str] = set()
        if first_cluster_name:
            has_l0 = rfts.has_table(con, 'l0_utterances')
            for sr in con.execute(
                'SELECT DISTINCT s.primary_date FROM l1_scene_utterances su '
                'JOIN l1_scenes s ON s.scene_id = su.scene_id '
                + ('LEFT JOIN l0_utterances u ON u.utterance_id = su.utterance_id ' if has_l0 else '')
                + "WHERE s.lifecycle != 'tombstoned' AND (su.effective_speaker_ref = ?"
                + (' OR u.speaker_ref = ?)' if has_l0 else ')'),
                (speaker_ref, speaker_ref) if has_l0 else (speaker_ref,),
            ).fetchall():
                if sr[0]:
                    dates_to_recompute.add(str(sr[0]))
        for rk in bind_raw_keys or []:
            rk_s = str(rk or '').strip()
            if not rk_s:
                continue
            prev = con.execute('SELECT speaker_ref FROM speaker_aliases WHERE raw_speaker_key = ?', (rk_s,)).fetchone()
            con.execute(
                'INSERT INTO speaker_aliases (raw_speaker_key, speaker_ref, bound_at_ms, bound_by) '
                "VALUES (?, ?, ?, 'user') ON CONFLICT(raw_speaker_key) DO UPDATE SET "
                "speaker_ref=excluded.speaker_ref, bound_at_ms=excluded.bound_at_ms, bound_by='user'",
                (rk_s, speaker_ref, now_ms),
            )
            merged_ref = rk_s if rk_s.startswith('spk:') else f'spk:{rk_s}'
            if merged_ref != speaker_ref and merged_ref.startswith(('spk:wincl:', 'spk:mobile:')):
                # the merged voice is `speaker_ref` now, and the merge guard above refuses to rename it: a pending
                # claim still targeting it could never be approved
                repointed_claims += con.execute(
                    'UPDATE speaker_claim_candidates SET suggested_ref = ?, updated_at_ms = ? '
                    "WHERE status = 'pending' AND suggested_ref = ?",
                    (speaker_ref, now_ms, merged_ref),
                ).rowcount
            candidate_refs: set[str] = set()
            if prev is not None and prev[0]:
                candidate_refs.add(str(prev[0]))
            if rk_s.startswith('spk:'):
                candidate_refs.add(rk_s)
            else:
                candidate_refs.add(f'spk:{rk_s}')
                if rk_s.startswith('sp:'):
                    candidate_refs.add(f'spk:win:{rk_s[3:]}')
                elif not rk_s.startswith(('win:', 'wincl:', 'mobile:')):
                    candidate_refs.add(f'spk:win:{rk_s}')
            l0_refs = sorted(candidate_refs)  # keep the target itself: L0 may carry it while L1 shows an old label
            candidate_refs.discard(speaker_ref)

            clauses = ['u.raw_speaker_id = ?']
            params: list[Any] = [speaker_ref, rk_s]
            if candidate_refs:
                ph = ','.join('?' * len(candidate_refs))
                clauses.append(f'su.effective_speaker_ref IN ({ph})')
                params.extend(sorted(candidate_refs))
            if l0_refs:
                # L0 may already carry the ref while L1 still shows an older label (e.g. a batch-clustered day)
                clauses.append(f"u.speaker_ref IN ({','.join('?' * len(l0_refs))})")
                params.extend(l0_refs)
            for sr in con.execute(
                f"SELECT DISTINCT s.primary_date FROM l1_scene_utterances su "
                f"JOIN l1_scenes s ON s.scene_id = su.scene_id "
                f"LEFT JOIN l0_utterances u ON u.utterance_id = su.utterance_id "
                f"WHERE s.lifecycle != 'tombstoned' AND su.effective_speaker_ref != ? "
                f"AND ({' OR '.join(clauses)})",
                params,
            ).fetchall():
                if sr[0]:
                    dates_to_recompute.add(str(sr[0]))

        for pdate in sorted(dates_to_recompute):
            if enqueue_job(
                con, job_type='l1_window', target_key=pdate, priority=15, payload={'reason': 'speaker_rebind'}
            ):
                rebound_scenes += 1

        if started_tx:
            con.commit()
        return {
            'ok': True, 'speaker_ref': speaker_ref, 'display_name': display_name.strip(),
            'rebound_jobs': rebound_scenes, 'repointed_claims': repointed_claims,
        }
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise


def _alias_raw_ids(base_key: str) -> list[str]:
    """L0 `raw_speaker_id` spellings that an alias keyed `base_key` (`win:<n>`, `mobile:<dev>:<n>`) applies to."""
    if base_key.startswith('win:'):
        return [base_key, f'sp:{base_key[4:]}', base_key[4:]]
    if base_key.startswith('mobile:'):
        return [base_key]
    return []  # wincl:<n> lives in L0 speaker_ref


def enqueue_speaker_recompute(con: sqlite3.Connection, raw_speaker_key: str, *, reason: str) -> dict[str, Any]:
    """Queue `l1_window` for every live-scene date whose L0 carries the voice behind an alias key.

    That is the key's own ref (`wincl:25` -> `spk:wincl:25`) or, for screen-source buckets and phone voices, its
    `raw_speaker_id` spellings. A `vp:<ref>` key only steers the voiceprint gallery: nothing to re-run.
    """
    base = raw_speaker_key[4:] if raw_speaker_key.startswith('spk:') else raw_speaker_key
    if base.startswith('vp:') or not rfts.has_table(con, 'l0_utterances'):
        return {'rebound_jobs': 0, 'dates': []}
    raw_ids = _alias_raw_ids(base)
    clauses = ['u.speaker_ref = ?']
    params: list[Any] = [f'spk:{base}']
    if raw_ids:
        clauses.append(f"u.raw_speaker_id IN ({','.join('?' * len(raw_ids))})")
        params.extend(raw_ids)
    dates = sorted(
        str(r[0]) for r in con.execute(
            'SELECT DISTINCT s.primary_date FROM l1_scene_utterances su '
            'JOIN l1_scenes s ON s.scene_id = su.scene_id '
            'JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
            f"WHERE s.lifecycle != 'tombstoned' AND ({' OR '.join(clauses)})",
            params,
        ) if r[0]
    )
    jobs = sum(
        1 for d in dates
        if enqueue_job(con, job_type='l1_window', target_key=d, priority=15, payload={'reason': reason})
    )
    return {'rebound_jobs': jobs, 'dates': dates}


def unbind_speaker_alias(
    con: sqlite3.Connection,
    raw_speaker_key: str,
    *,
    expected_ref: str | None = None,
) -> dict[str, Any]:
    """Remove one `speaker_aliases` binding (an approved claim or a merge) and re-run the days it touched.

    Phone utterances carry the alias target in L0 (`diarize_utterances` writes the resolved ref), so those rows go
    back to their own `spk:mobile:<dev>:<n>`. Voiceprints are left alone: without the alias, a bound
    `spk:wincl:<n>` centroid simply stops being one of that person's gallery prototypes.
    """
    rk = str(raw_speaker_key or '').strip()
    if not rk:
        raise ValueError('raw_speaker_key is required')
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    now_ms = _now_ms()
    try:
        sem_schema.ensure_semantic_schema(con)
        row = con.execute(
            'SELECT speaker_ref, bound_by, bound_at_ms FROM speaker_aliases WHERE raw_speaker_key = ?', (rk,)
        ).fetchone()
        if row is None:
            if started_tx:
                con.commit()
            return {'ok': True, 'raw_speaker_key': rk, 'removed': False}
        old_ref = str(row[0])
        if expected_ref is not None and old_ref != expected_ref:
            raise ValueError(f'{rk} is bound to {old_ref}, not {expected_ref}')
        con.execute('DELETE FROM speaker_aliases WHERE raw_speaker_key = ?', (rk,))
        base = rk[4:] if rk.startswith('spk:') else rk
        own_ref = f'spk:{base}'
        l0_restored = 0
        if base.startswith('mobile:') and old_ref != own_ref and rfts.has_table(con, 'l0_utterances'):
            dev = base[len('mobile:'):].rsplit(':', 1)[0]
            l0_restored = con.execute(
                'UPDATE l0_utterances SET speaker_ref = ?, updated_at_ms = ? '
                'WHERE device_id = ? AND raw_speaker_id = ? AND speaker_ref = ?',
                (own_ref, now_ms, dev, base, old_ref),
            ).rowcount
        rec = enqueue_speaker_recompute(con, base, reason='speaker_unbind')
        if started_tx:
            con.commit()
        return {
            'ok': True, 'raw_speaker_key': rk, 'removed': True, 'was_bound_to': old_ref,
            'bound_by': str(row[1] or ''), 'bound_at_ms': int(row[2] or 0), 'l0_restored': l0_restored, **rec,
        }
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise


def enqueue_media_notes_job(con: sqlite3.Connection, scene_id: str) -> dict[str, Any]:
    """Queue on-demand educational media notes extraction without overwriting commentary_only."""
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        sem_schema.ensure_semantic_schema(con)
        row = con.execute('SELECT scene_id, scene_type FROM l1_scenes WHERE scene_id = ?', (scene_id,)).fetchone()
        if row is None:
            raise KeyError(f'scene not found: {scene_id}')
        jid = enqueue_job(
            con, job_type='l2_media_notes', target_key=scene_id, priority=10,
            payload={'extraction_mode': 'media_notes_on_demand'},
        )
        if started_tx:
            con.commit()
        return {'ok': True, 'scene_id': scene_id, 'job_id': jid}
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise


_ANONYMOUS_LABELS = (('spk:wincl:', '电脑说话人 '), ('spk:mobile:', '手机说话人 '), ('spk:win:', '说话人 '))


def default_speaker_label(speaker_ref: str) -> str | None:
    """What a voice without a name is called (the same words as diarization uses); None for a person's ref."""
    for prefix, label in _ANONYMOUS_LABELS:
        if speaker_ref.startswith(prefix):
            return label + speaker_ref.rsplit(':', 1)[-1]
    return {'spk:self': '我', 'spk:unknown': '说话人待定'}.get(speaker_ref)


def load_speaker_map(con: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    if not rfts.has_table(con, 'speaker_registry'):
        return {}
    return {r['speaker_ref']: dict(r) for r in con.execute('SELECT * FROM speaker_registry')}


def speaker_name(speaker_ref: str, speaker_map: dict[str, dict[str, Any]]) -> str:
    return (speaker_map.get(speaker_ref) or {}).get('display_name') or default_speaker_label(speaker_ref) or speaker_ref


def load_projected_scene(
    con: sqlite3.Connection,
    scene_id: str,
    speaker_map: dict[str, dict[str, Any]],
    l2_rows: list[sqlite3.Row] | None = None,
) -> dict[str, Any] | None:
    """The scene's active L2 (`l2_rows`, loaded when omitted) as the user sees it: names and reviews applied."""
    if l2_rows is None:
        l2_rows = con.execute(
            'SELECT * FROM l2_extractions WHERE scene_id = ? AND is_active = 1', (scene_id,)
        ).fetchall()
    if not l2_rows:
        return None
    reviews = [
        dict(r)
        for r in con.execute(
            "SELECT * FROM user_overrides WHERE target_scene_id = ? AND op_type = 'review_l2_item' "
            'AND reverted_by IS NULL ORDER BY created_at_ms ASC',
            (scene_id,),
        )
    ]
    out = _project_scene_payload(l2_rows, speaker_map, reviews)
    if out is not None:
        _mark_stale_evidence(con, scene_id, list(_items_by_id(out).values()))
    return out


def _items_by_id(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(iid): item
        for key in ('decisions', 'commitments', 'action_items', 'open_questions', 'commentary_notes')
        for item in payload.get(key) or []
        if (iid := item.get('item_id') or item.get('note_id'))
    }


def _mark_stale_evidence(con: sqlite3.Connection, scene_id: str, items: list[dict[str, Any]]) -> None:
    """Flag the items that quote a line of this scene whose text has changed since."""
    cited = {
        ref['utterance_id'] for item in items for ref in item.get('evidence_refs') or [] if ref.get('utterance_id')
    }
    if not cited:
        return
    current = {
        r[0]: l2.quote_hash(r[1])
        for r in con.execute(
            'SELECT u.utterance_id, u.text_clean FROM l0_utterances u '
            'WHERE u.utterance_id IN (SELECT value FROM json_each(?)) AND EXISTS '
            '(SELECT 1 FROM l1_scene_utterances su WHERE su.utterance_id = u.utterance_id AND su.scene_id = ?)',
            (json.dumps(list(cited)), scene_id),
        )
    }
    for item in items:
        if any(
            ref.get('quote_hash') != current[ref['utterance_id']]
            for ref in item.get('evidence_refs') or [] if ref.get('utterance_id') in current
        ):
            item['stale_after_transcript_update'] = True


def _project_scene_payload(
    l2_rows: list[sqlite3.Row],
    speaker_map: dict[str, dict[str, Any]],
    review_overrides: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Merge default/commentary_only + media_notes_on_demand, project speaker names, and overlay review_l2_item."""
    base_payload: dict[str, Any] | None = None
    notes_payload: dict[str, Any] | None = None
    for lr in l2_rows:
        try:
            pj = json.loads(lr['payload_json'])
        except ValueError:
            continue
        if lr['extraction_mode'] == 'media_notes_on_demand':
            notes_payload = pj
        else:
            base_payload = pj

    if base_payload is None:
        base_payload = notes_payload
        notes_payload = None
    if base_payload is None:
        return None

    out = base_payload
    out['title'] = l2.scene_title(out)
    if notes_payload is not None and notes_payload.get('media_notes') is not None:
        out['media_notes'] = notes_payload['media_notes']
        out['has_media_notes'] = True
    else:
        out['has_media_notes'] = out.get('media_notes') is not None

    # Rows extracted before refs were resolved name people by the labels of that time
    labels = {
        str(p['speaker_ref']): str(p.get('display_name') or '')
        for p in out.get('participants') or []
        if p.get('speaker_ref')
    }

    def known_name(ref: str) -> str | None:
        return (speaker_map.get(ref) or {}).get('display_name')

    def fallback_name(ref: str) -> str:
        return labels.get(ref) or default_speaker_label(ref) or ref

    for coll, field, name_field in (
        ('commitments', 'promisor', 'promisor_name'),
        ('commitments', 'promisee', 'promisee_name'),
        ('action_items', 'owner_ref', 'owner_name'),
        ('open_questions', 'owner_ref', 'owner_name'),
    ):
        for item in out.get(coll) or []:
            if item.get(field):
                ref = item[field] = l2.resolve_speaker_ref(item[field], labels)
                item[name_field] = known_name(ref) or item.get(name_field) or fallback_name(ref)
    for dec in out.get('decisions') or []:
        dec['decided_by'] = list(
            dict.fromkeys(l2.resolve_speaker_ref(x, labels) for x in dec.get('decided_by') or [] if x)
        )
        dec['decided_by_names'] = [known_name(x) or fallback_name(x) for x in dec['decided_by']]

    for pt in out.get('participants') or []:
        ref = pt.get('speaker_ref')
        if ref and ref in speaker_map:
            pt['display_name'] = speaker_map[ref]['display_name']
            pt['name_source'] = speaker_map[ref].get('name_source', pt.get('name_source', 'claimed'))

    item_index = _items_by_id(out)
    for ov in review_overrides:
        p = json.loads(ov['payload_json'] or '{}')
        iid = str(p.get('item_id') or '')
        tgt = item_index.get(iid)
        if not tgt:
            continue
        if p.get('review_state'):
            tgt['review_state'] = p['review_state']
        if p.get('status'):
            tgt['status'] = p['status']
        edited = p.get('edited_fields') or {}
        if isinstance(edited, dict):
            for k, v in edited.items():
                if k in (
                    'title', 'statement', 'what', 'question', 'due_raw', 'due_iso', 'due_precision', 'priority_hint',
                    'text',
                ):
                    tgt[k] = v

    return out
