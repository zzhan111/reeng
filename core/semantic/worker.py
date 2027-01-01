"""worker.py — WIN single-slot BELOW_NORMAL async semantic worker.

Guardrails:
- Hard concurrency = 1 (single-slot LLM semaphore / sequential job execution).
- Sets BELOW_NORMAL_PRIORITY_CLASS on Windows.
- Checks the screen source's pending-transcriptions count >= 4 before any LLM job and puts the job off, so real-time
  recording/ASR never starves. A job that fails is retried after 30 s, 60 s, then 120 s, MAX_ATTEMPTS times in all.
- Zero-LLM scenes (ambient_noise, entertainment, minimal_media) run immediately even offline.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sqlite3
import time
from typing import Any

import reeng_query as rq
import screen_source as ssrc

from . import l1_engine as l1
from . import l2_engine as l2
from . import l3_engine as l3
from . import schema as sem_schema
from . import semantic_db as sdb
from .llm_client import InklingClient

BACKOFF_MS = (30_000, 60_000, 120_000)
MAX_ATTEMPTS = 5


def _now_ms() -> int:
    return int(time.time() * 1000)


def set_below_normal_priority() -> bool:
    """Lower process priority on Windows to BELOW_NORMAL_PRIORITY_CLASS (0x00004000)."""
    if os.name != 'nt':
        return False
    try:
        import ctypes
        from ctypes import wintypes as w

        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype, kernel32.GetCurrentProcess.argtypes = w.HANDLE, []
        kernel32.SetPriorityClass.restype, kernel32.SetPriorityClass.argtypes = w.BOOL, [w.HANDLE, w.DWORD]
        return bool(kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x00004000))
    except Exception:  # noqa: BLE001
        return False


def count_pending_transcriptions(pending_dir: str | None = None) -> int:
    """Count pending audio files waiting for SenseVoice transcription (read-only).

    pending_dir: the queue folder; None: the active screen source's (none: no queue).
    """
    target = pending_dir or ssrc.active().pending_dir
    if not target or not os.path.isdir(target):
        return 0
    try:
        return sum(1 for entry in os.scandir(target) if entry.is_file())
    except OSError:
        return 0


def _is_tombstoned_scene_job(con: sqlite3.Connection, job: sqlite3.Row) -> bool:
    jtype = str(job['job_type'])
    if jtype not in ('l2_extract', 'l2_media_notes', 'l3_distill'):
        return False
    row = con.execute('SELECT lifecycle FROM l1_scenes WHERE scene_id = ?', (job['target_key'],)).fetchone()
    return row is None or str(row['lifecycle']) == 'tombstoned'


def _requires_llm_for_job(con: sqlite3.Connection, job: sqlite3.Row) -> bool:
    jtype = str(job['job_type'])
    if jtype == 'l2_media_notes':
        row = con.execute('SELECT lifecycle FROM l1_scenes WHERE scene_id = ?', (job['target_key'],)).fetchone()
        return row is not None and str(row['lifecycle']) != 'tombstoned'
    if jtype != 'l2_extract':
        return False
    row = con.execute(
        'SELECT lifecycle, scene_type, media_subtype, has_user_commentary, governance_json FROM l1_scenes '
        'WHERE scene_id = ?',
        (job['target_key'],),
    ).fetchone()
    if row is None or str(row['lifecycle']) == 'tombstoned':
        return False
    try:
        gov = json.loads(row['governance_json'] or '{}')
    except ValueError:
        gov = {}
    if (gov.get('consent') or {}).get('notice_status') == 'declined_must_purge':
        return False
    st = str(row['scene_type'])
    if st == 'ambient_noise':
        return False
    if st == 'media_consumption' and not bool(row['has_user_commentary']):
        return False
    if st in l2.TRIVIAL_FRAGMENT_TYPES:
        try:
            pl = json.loads(job['payload_json'] or '{}')
        except ValueError:
            pl = {}
        mode = str(pl.get('extraction_mode') or 'default')
        if mode == 'default':
            u_rows = con.execute(
                'SELECT u.text_clean, u.text_raw, su.track_role '
                'FROM l1_scene_utterances su JOIN l0_utterances u ON u.utterance_id = su.utterance_id '
                'WHERE su.scene_id = ?',
                (job['target_key'],),
            ).fetchall()
            eff_texts = [
                str(r['text_clean'] or r['text_raw'] or '')
                for r in u_rows
                if r['track_role'] not in ('probable_echo', 'secondary')
            ]
            if not eff_texts:
                eff_texts = [str(r['text_clean'] or r['text_raw'] or '') for r in u_rows]
            if l2.is_trivial_fragment_texts(st, eff_texts, extraction_mode=mode):
                return False
    return True


def _date_bounds_ms(date_str: str, tz_offset_min: int) -> tuple[int, int]:
    tz = dt.timezone(dt.timedelta(minutes=tz_offset_min))
    d0 = dt.datetime.strptime(date_str, '%Y-%m-%d').replace(tzinfo=tz)
    d1 = d0 + dt.timedelta(days=1)
    return int(d0.timestamp() * 1000), int(d1.timestamp() * 1000)


def _discover_recent_dates(con: sqlite3.Connection, days: int, tz_offset_min: int) -> list[str]:
    """The last `days` dates with speech; after a longer gap in the sync, all dates since the newest one with scenes."""
    tz = dt.timezone(dt.timedelta(minutes=tz_offset_min))
    newest = con.execute("SELECT MAX(primary_date) FROM l1_scenes WHERE lifecycle != 'tombstoned'").fetchone()[0]
    dates: list[str] = []
    ms = con.execute('SELECT MAX(start_ms) FROM l0_utterances').fetchone()[0]
    while ms is not None:
        date = dt.datetime.fromtimestamp(ms / 1000.0, tz=tz).strftime('%Y-%m-%d')
        if len(dates) >= days and (newest is None or date < newest):
            break
        dates.append(date)
        day_start, _ = _date_bounds_ms(date, tz_offset_min)
        ms = con.execute('SELECT MAX(start_ms) FROM l0_utterances WHERE start_ms < ?', (day_start,)).fetchone()[0]
    return dates[::-1]


def schedule_l1_windows(
    con: sqlite3.Connection,
    *,
    dates: list[str] | None = None,
    days: int = 2,
    now_ms: int | None = None,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
    llm_client: Any = None,
    enqueue_l2: bool = True,
) -> dict[str, Any]:
    """Run L1 window segmentation & persist scenes for given dates or recent N active days."""
    cfg = cfg or rq.load_ro_config()
    _, _, tz_off_min = rq.resolve_tz(tz_mode, cfg)
    sem_schema.ensure_semantic_schema(con)
    target_dates = sorted(set(dates)) if dates else _discover_recent_dates(con, days, tz_off_min)
    t0 = _now_ms()
    per_date: list[dict[str, Any]] = []
    total_scenes = 0
    total_l2_queued = 0
    total_l2_cooling_down = 0

    for date_str in target_dates:
        s_ms, e_ms = _date_bounds_ms(date_str, tz_off_min)
        inputs = sdb.load_window_inputs(con, s_ms, e_ms, date_str, tz_offset_min=tz_off_min)
        res = l1.run_l1_window(
            inputs['window_bounds'],
            inputs['utterances'],
            inputs['screen_spans'],
            inputs['speaker_reg'],
            inputs['prev_scenes'],
            inputs['user_overrides'],
            llm_client=llm_client,
            now_ms=now_ms,
            tz_offset_min=tz_off_min,
            media_overlaps=inputs.get('media_overlaps'),
        )
        pres = sdb.persist_l1_window(con, res, enqueue_l2=enqueue_l2)
        total_scenes += len(res['scenes'])
        total_l2_queued += pres['l2_queued']
        total_l2_cooling_down += pres['l2_cooling_down']
        per_date.append({
            'date': date_str,
            'scenes': len(res['scenes']),
            'persisted': pres['persisted_scenes'],
            'l2_queued': pres['l2_queued'],
            'redirects': pres.get('redirects', 0),
            'orphans_tombstoned': pres.get('orphans_tombstoned', 0),
            'degraded_no_llm': res['degraded_no_llm'],
        })

    return {
        'ok': True,
        'dates': target_dates,
        'total_scenes': total_scenes,
        'total_l2_queued': total_l2_queued,
        'total_l2_cooling_down': total_l2_cooling_down,
        'per_date': per_date,
        'took_ms': _now_ms() - t0,
    }


def _defer_job(
    con: sqlite3.Connection, job_id: str, attempts: int, reason: str, now_ms: int, *, failed: bool = False
) -> int:
    """Put a job off. Only a failure uses up an attempt: a job that had to wait has not been tried."""
    delay = BACKOFF_MS[min(len(BACKOFF_MS) - 1, attempts)]
    con.execute(
        "UPDATE job_queue SET status='deferred', attempts=attempts+?, not_before_ms=?, last_error=?, updated_at_ms=? "
        "WHERE job_id=?",
        (int(failed), now_ms + delay, reason[:400], now_ms, job_id),
    )
    return delay


def _requeue_interrupted(con: sqlite3.Connection, now_ms: int) -> int:
    """Queue the jobs again that a killed process (a reboot, a time limit) left running.

    Nothing else would: a running job also keeps its scene from being queued anew.
    """
    cur = con.execute(
        "UPDATE job_queue SET status=CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE 'queued' END, "
        "attempts=attempts+1, last_error='interrupted', updated_at_ms=? WHERE status='running'",
        (MAX_ATTEMPTS, now_ms),
    )
    con.commit()
    return cur.rowcount


def run_worker_once(
    con: sqlite3.Connection,
    *,
    llm_client: Any = None,
    max_jobs: int = 10,
    allow_llm: bool = True,
    pending_dir: str | None = None,
    pending_limit: int = 4,
    now_ms: int | None = None,
    cfg: dict[str, Any] | None = None,
    tz_mode: str = 'display',
    enqueue_l3: bool = False,
    time_budget_sec: float | None = None,
    max_fast_jobs: int = 500,
) -> dict[str, Any]:
    """Process jobs sequentially (single-slot) with pending-ASR backoff. The caller holds the worker lock.

    When `time_budget_sec` is set (Plan A), zero-LLM fastpath jobs run in a separate
    high-cap channel (`max_fast_jobs`, default 500) without consuming LLM quota, while
    LLM jobs run until `time_budget_sec` or `max_jobs` is reached (allowing at least 1
    in-flight LLM job to finish cleanly).
    """
    cfg = cfg or rq.load_ro_config()
    _, _, tz_off_min = rq.resolve_tz(tz_mode, cfg)
    sem_schema.ensure_semantic_schema(con)
    client = llm_client if llm_client is not None else (InklingClient(cfg=cfg) if allow_llm else None)
    t0 = _now_ms()
    t_mono0 = time.monotonic()
    budget_mode = time_budget_sec is not None
    stats: dict[str, Any] = {
        'done': 0,
        'llm_done': 0,
        'fast_done': 0,
        'skipped_tombstoned': 0,
        'deferred': 0,
        'failed': 0,
        'skipped_no_llm': 0,
        'interrupted': _requeue_interrupted(con, int(now_ms) if now_ms is not None else t0),
        'budget_exhausted': False,
        'jobs': [],
    }

    legacy_steps = 0
    fast_steps = 0
    llm_attempts = 0
    consecutive_llm_defers = 0
    max_total_iters = (max_jobs + max_fast_jobs) if budget_mode else max_jobs

    for _ in range(max_total_iters):
        if not budget_mode and legacy_steps >= max_jobs:
            break
        cur_ms = int(now_ms) if now_ms is not None else _now_ms()
        job = con.execute(
            "SELECT * FROM job_queue WHERE status IN ('queued', 'deferred') AND not_before_ms <= ? "
            'ORDER BY priority ASC, created_at_ms ASC LIMIT 1',
            (cur_ms,),
        ).fetchone()
        if job is None:
            break

        jid = str(job['job_id'])
        jtype = str(job['job_type'])
        tkey = str(job['target_key'])
        attempts = int(job['attempts'])

        # Never waste GPU or worker slots on tombstoned/missing scenes
        if _is_tombstoned_scene_job(con, job):
            con.execute(
                "UPDATE job_queue SET status='done', last_error='skipped_tombstoned', updated_at_ms=? WHERE job_id=?",
                (cur_ms, jid),
            )
            con.commit()
            stats['skipped_tombstoned'] += 1
            stats['jobs'].append(
                {'job_id': jid, 'job_type': jtype, 'target_key': tkey, 'outcome': 'skipped_tombstoned'}
            )
            fast_steps += 1
            if not budget_mode:
                legacy_steps += 1
            continue

        needs_llm = _requires_llm_for_job(con, job)

        if budget_mode:
            if not needs_llm:
                if fast_steps >= max_fast_jobs:
                    break
            else:
                if llm_attempts >= max_jobs:
                    stats['budget_exhausted'] = True
                    break
                if llm_attempts > 0 and (time.monotonic() - t_mono0) >= float(time_budget_sec):
                    stats['budget_exhausted'] = True
                    break
        else:
            legacy_steps += 1

        if needs_llm and (not allow_llm or client is None):
            stats['skipped_no_llm'] += 1
            llm_attempts += 1
            # Leave queued so an LLM-enabled run can process it later; avoid spinning in same loop
            con.execute(
                'UPDATE job_queue SET not_before_ms = ?, updated_at_ms = ? WHERE job_id = ?',
                (cur_ms + 30_000, cur_ms, jid),
            )
            con.commit()
            stats['jobs'].append({'job_id': jid, 'job_type': jtype, 'target_key': tkey, 'outcome': 'deferred_no_llm'})
            if budget_mode:
                consecutive_llm_defers += 1
                if consecutive_llm_defers >= 3:
                    break
            continue

        if needs_llm:
            pending_cnt = count_pending_transcriptions(pending_dir)
            if pending_cnt >= pending_limit:
                delay = _defer_job(con, jid, attempts, f'asr_busy:pending={pending_cnt}', cur_ms)
                con.commit()
                stats['deferred'] += 1
                llm_attempts += 1
                stats['jobs'].append({
                    'job_id': jid, 'job_type': jtype, 'target_key': tkey, 'outcome': 'deferred_asr_busy',
                    'delay_ms': delay,
                })
                if budget_mode:
                    # Yield immediately so real-time ASR keeps full CPU/disk headroom
                    break
                continue
            if hasattr(client, 'is_breaker_open') and client.is_breaker_open():
                delay = _defer_job(con, jid, attempts, 'llm_circuit_breaker_open', cur_ms)
                con.commit()
                stats['deferred'] += 1
                llm_attempts += 1
                stats['jobs'].append({
                    'job_id': jid, 'job_type': jtype, 'target_key': tkey, 'outcome': 'deferred_breaker',
                    'delay_ms': delay,
                })
                if budget_mode:
                    break
                continue
            llm_attempts += 1
        else:
            fast_steps += 1

        con.execute("UPDATE job_queue SET status='running', updated_at_ms=? WHERE job_id=?", (cur_ms, jid))
        con.commit()

        try:
            if jtype == 'l1_window':
                s_ms, e_ms = _date_bounds_ms(tkey, tz_off_min)
                inputs = sdb.load_window_inputs(con, s_ms, e_ms, tkey, tz_offset_min=tz_off_min)
                res = l1.run_l1_window(
                    inputs['window_bounds'], inputs['utterances'], inputs['screen_spans'],
                    inputs['speaker_reg'], inputs['prev_scenes'], inputs['user_overrides'],
                    llm_client=client if allow_llm else None, now_ms=now_ms, tz_offset_min=tz_off_min,
                    media_overlaps=inputs.get('media_overlaps'),
                )
                sdb.persist_l1_window(con, res, enqueue_l2=True)
            elif jtype in ('l2_extract', 'l2_media_notes'):
                bundle = sdb.load_scene_bundle(con, tkey)
                if bundle is not None and bundle.get('lifecycle') != 'tombstoned':
                    # The scene may have changed type since it was queued: extract what it is now, or a late job
                    # would replace the current extraction with one of the wrong kind.
                    mode = 'media_notes_on_demand' if jtype == 'l2_media_notes' else l2.base_extraction_mode(
                        bundle.get('scene_type'), bundle.get('has_user_commentary'),
                    )
                    ext = l2.extract_scene_l2(
                        bundle,
                        llm_client=client if needs_llm else None,
                        extraction_mode=mode,
                        tz_offset_min=tz_off_min,
                        now_ms=cur_ms,
                    )
                    sdb.persist_l2_extraction(con, bundle, ext, is_active=True)
                    if (
                        enqueue_l3
                        and mode != 'media_notes_on_demand'
                        and ext.get('extraction_status') in ('ok', 'commentary_only')
                    ):
                        sdb.enqueue_job(
                            con, job_type='l3_distill', target_key=tkey, priority=65, payload={'extraction_mode': mode}
                        )
            elif jtype == 'l3_distill':
                l3.distill_l3_memory(con, scene_ids=[tkey], now_ms=cur_ms)

            done_ms = int(now_ms) if now_ms is not None else _now_ms()
            con.execute(
                "UPDATE job_queue SET status='done', last_error=NULL, updated_at_ms=? WHERE job_id=?", (done_ms, jid)
            )
            con.commit()
            stats['done'] += 1
            if needs_llm:
                stats['llm_done'] += 1
                consecutive_llm_defers = 0
            else:
                stats['fast_done'] += 1
            stats['jobs'].append(
                {'job_id': jid, 'job_type': jtype, 'target_key': tkey, 'outcome': 'done', 'used_llm': needs_llm}
            )
        except Exception as exc:  # noqa: BLE001
            con.rollback()
            err_ms = int(now_ms) if now_ms is not None else _now_ms()
            if attempts + 1 >= MAX_ATTEMPTS:
                con.execute(
                    "UPDATE job_queue SET status='failed', attempts=attempts+1, last_error=?, updated_at_ms=? "
                    "WHERE job_id=?",
                    (str(exc)[:400], err_ms, jid),
                )
                con.commit()
                stats['failed'] += 1
                stats['jobs'].append(
                    {'job_id': jid, 'job_type': jtype, 'target_key': tkey, 'outcome': 'failed', 'error': str(exc)[:200]}
                )
            else:
                delay = _defer_job(con, jid, attempts, str(exc), err_ms, failed=True)
                con.commit()
                stats['deferred'] += 1
                stats['jobs'].append({
                    'job_id': jid, 'job_type': jtype, 'target_key': tkey, 'outcome': 'deferred_error',
                    'delay_ms': delay,
                })

    stats['ok'] = True
    stats['took_ms'] = _now_ms() - t0
    return stats


def _take_worker_lock(lock_path: str):
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    f = open(lock_path, 'a+')  # noqa: SIM115
    f.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt

            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def run_worker_loop(
    db_factory,
    *,
    lock_path: str,
    once: bool = False,
    max_jobs: int = 10,
    poll_sec: float = 15.0,
    allow_llm: bool = True,
    pending_dir: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run single-instance, BELOW_NORMAL priority worker loop (or single pass when once=True)."""
    lock = _take_worker_lock(lock_path)
    if lock is None:
        return {'ok': True, 'skipped': 'another worker instance is already running'}
    set_below_normal_priority()
    try:
        while True:
            con = db_factory()
            try:
                res = run_worker_once(
                    con, max_jobs=max_jobs, allow_llm=allow_llm, pending_dir=pending_dir, cfg=cfg,
                    enqueue_l3=not once,
                )
            finally:
                con.close()
            if once:
                return res
            time.sleep(max(1.0, float(poll_sec)))
    finally:
        with contextlib.suppress(OSError):
            lock.close()
