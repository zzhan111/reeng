"""semantic_tick.py — Windowless scheduled tick for ReEng L1/L2/L3/SpeakerClaim/Twin pipeline.

Designed for Windows Task Scheduler (`ReEng Semantic Worker`, every 10 min via pythonw.exe):
- Single-instance lock (`semantic_worker.lock`) prevents overlapping runs.
- Lowers process priority to BELOW_NORMAL_PRIORITY_CLASS on Windows.
- Plan A two-channel budgeting:
  * Zero-LLM fastpath (ambient_noise, minimal_media, trivial fragments, tombstoned cleanup)
    drains immediately up to MAX_FAST_JOBS_PER_TICK (500) without consuming LLM quota.
  * Single-slot RTX 5080 LLM jobs run under a wall-clock budget (LLM_BUDGET_SEC=480s,
    capped at MAX_LLM_JOBS_PER_TICK=40) with the screen source's pending-ASR (>=4) backoff.
- Logs numeric metrics only (never writes transcript text to log files).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (
    _HERE,
    os.path.abspath(os.path.join(_HERE, '..', '..', 'core', 'ingest')),
    os.path.abspath(os.path.join(_HERE, '..', '..', 'core')),
):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_ingest as ri
from semantic import digital_twin as sem_twin
from semantic import l3_engine as sem_l3
from semantic import people_sync as sem_people
from semantic import semantic_vec as sem_vec
from semantic import speaker_claim as sem_claim
from semantic import worker as sem_worker

LOG_PATH = os.path.join(ri.ROOT, 'logs', 'semantic_tick.log')
LOCK_PATH = os.path.join(ri.ROOT, 'semantic_worker.lock')
LLM_BUDGET_SEC = float(
    os.environ.get('REENG_SEMANTIC_LLM_BUDGET_SEC')
    or os.environ.get('RECALL_SEMANTIC_LLM_BUDGET_SEC')
    or '480'
)
MAX_LLM_JOBS_PER_TICK = int(
    os.environ.get('REENG_SEMANTIC_MAX_LLM_JOBS')
    or os.environ.get('REENG_SEMANTIC_MAX_JOBS')
    or os.environ.get('RECALL_SEMANTIC_MAX_LLM_JOBS')
    or os.environ.get('RECALL_SEMANTIC_MAX_JOBS')
    or '40'
)
MAX_FAST_JOBS_PER_TICK = int(
    os.environ.get('REENG_SEMANTIC_MAX_FAST_JOBS')
    or os.environ.get('RECALL_SEMANTIC_MAX_FAST_JOBS')
    or '500'
)
WIN_DIARIZE_MAX_CHUNKS = int(
    os.environ.get('REENG_WIN_DIARIZE_MAX_CHUNKS')
    or os.environ.get('RECALL_WIN_DIARIZE_MAX_CHUNKS')
    or '60'
)
RECENT_DAYS = int(
    os.environ.get('REENG_SEMANTIC_DAYS')
    or os.environ.get('RECALL_SEMANTIC_DAYS')
    or '2'
)


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def _write_log(payload: dict) -> None:
    line = f'{_iso_now()} {json.dumps(payload, ensure_ascii=False)}'
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass
    if '--verbose' in sys.argv:
        print(line, flush=True)


WIN_CLUSTER_KEY = 'win_cluster_last_date'
WIN_CLUSTER_AFTER_HOUR = 4  # local hour; lets yesterday's L1 media/noise scenes settle first


WIN_CLUSTER_CATCHUP_DAYS = 7


def _maybe_cluster_yesterday(con) -> dict:
    """Once per day, group still-unknown WIN utterances of each finished day (catching up <= 7 missed days)."""
    try:
        off = int(ri.config(create=False).get('display_utc_offset_min', 480))
        now_local = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=off)
        if now_local.hour < WIN_CLUSTER_AFTER_HOUR:
            return {'skipped': 'too_early'}
        yesterday = now_local.date() - dt.timedelta(days=1)
        last = ri.rdi._get_setting(con, WIN_CLUSTER_KEY)
        try:
            start = dt.date.fromisoformat(last) + dt.timedelta(days=1) if last else yesterday
        except ValueError:
            start = yesterday
        start = max(start, yesterday - dt.timedelta(days=WIN_CLUSTER_CATCHUP_DAYS - 1))
        if start > yesterday:
            return {'skipped': 'done', 'date': yesterday.isoformat()}
        # one day per tick: a long backlog is caught up tick by tick instead of holding the worker lock
        res = ri.run_win_cluster_day(con, start.isoformat())
        if not (res.get('deferred') or res.get('skipped')):
            ri.rdi._set_setting(con, WIN_CLUSTER_KEY, start.isoformat())
            con.commit()
        return {k: res.get(k) for k in ('date', 'new_clusters', 'joined_existing', 'clustered_utterances',
                                        'claims_created', 'l1_enqueued', 'deferred', 'skipped')}
    except Exception as exc:  # noqa: BLE001
        if con.in_transaction:
            con.rollback()
        return {'ok': False, 'error': str(exc)[:200]}


def run_tick(
    *,
    max_jobs: int = MAX_LLM_JOBS_PER_TICK,
    llm_budget_sec: float = LLM_BUDGET_SEC,
    max_fast_jobs: int = MAX_FAST_JOBS_PER_TICK,
    days: int = RECENT_DAYS,
    allow_llm: bool = True,
) -> dict:
    t0 = time.monotonic()
    lock = sem_worker._take_worker_lock(LOCK_PATH)
    if lock is None:
        return {'ok': True, 'skipped': 'lock_held'}
    sem_worker.set_below_normal_priority()
    try:
        cfg = ri.config(create=False)
        con = ri.db()
        try:
            try:
                win_diar_res = ri.rdi.diarize_source_utterances(
                    con,
                    source=ri.screen_source(),
                    max_chunks=WIN_DIARIZE_MAX_CHUNKS,
                    initial_lookback_hours=24.0,
                )
            except Exception as exc:  # noqa: BLE001
                win_diar_res = {'ok': False, 'error': str(exc)[:200]}
            l1_res = sem_worker.schedule_l1_windows(
                con,
                days=days,
                cfg=cfg,
                llm_client=None,
                enqueue_l2=True,
            )
            # after L1 scheduling so yesterday's media/noise scenes exist; skip while WIN matching lags behind
            if win_diar_res.get('ok') is False or win_diar_res.get('deferred') or win_diar_res.get('hit_cap'):
                win_cluster_res = {'skipped': 'win_diarize_pending'}
            else:
                win_cluster_res = _maybe_cluster_yesterday(con)
            w_res = sem_worker.run_worker_once(
                con,
                max_jobs=max_jobs,
                allow_llm=allow_llm,
                pending_dir=ri.screen_source().pending_dir,
                cfg=cfg,
                enqueue_l3=True,
                time_budget_sec=llm_budget_sec,
                max_fast_jobs=max_fast_jobs,
            )
            # Catches scenes whose L3 job is still queued when the budget ran out; the job itself is then a no-op
            l3_res = sem_l3.distill_l3_memory(con, since_days=30, llm_client=None)
            try:  # identity directory from DingTalk OCR; incremental, no LLM, never blocks the rest of the tick
                people_res = sem_people.sync_people(con)
            except Exception as exc:  # noqa: BLE001
                people_res = {'ok': False, 'error': str(exc)[:200]}
            claim_res = sem_claim.discover_speaker_claims(con, days=14, auto_apply=False)
            twin_res = sem_twin.refresh_persona_profile(con, cfg=cfg)
            vec_emb = sem_vec.get_default_embedder(cfg)
            vec_res = (
                sem_vec.sync_embeddings(
                    con,
                    vec_emb,
                    entity_types=('memory_fact', 'l2_scene', 'l0_utterance'),
                    batch_size=64,
                    max_items_per_type=1000,
                )
                if vec_emb is not None
                else {'embedded_total': 0}
            )
        finally:
            con.close()
        return {
            'ok': True,
            'win_diarize_chunks': win_diar_res.get('chunks_processed', 0),
            'win_diarize_assigned': win_diar_res.get('assigned', 0),
            'win_diarize_deferred': bool(win_diar_res.get('deferred', False)),
            'win_cluster': win_cluster_res,
            # optional models that are missing: their steps are skipped, this says which and how to set them
            'models_missing': [m for m in (
                win_diar_res.get('missing'),
                None if vec_emb is not None else 'embedding model not found (set REENG_EMBED_MODEL_DIR)',
            ) if m],
            'l1_dates': len(l1_res.get('dates') or []),
            'l1_scenes': l1_res.get('total_scenes', 0),
            'l1_l2_queued': l1_res.get('total_l2_queued', 0),
            'l1_l2_cooling_down': l1_res.get('total_l2_cooling_down', 0),
            'worker_done': w_res.get('done', 0),
            'worker_llm_done': w_res.get('llm_done', 0),
            'worker_fast_done': w_res.get('fast_done', 0),
            'worker_tombstoned_skipped': w_res.get('skipped_tombstoned', 0),
            'worker_deferred': w_res.get('deferred', 0),
            'worker_failed': w_res.get('failed', 0),
            'budget_exhausted': bool(w_res.get('budget_exhausted', False)),
            'l3_distilled': l3_res.get('scenes_distilled', 0),
            'l3_facts_created': l3_res.get('facts_created', 0),
            'l3_facts_corrected': l3_res.get('facts_corrected', 0),
            'people': people_res.get('people', people_res.get('error')),
            'people_spans': people_res.get('spans', 0),
            'claims_found': claim_res.get('candidates_upserted', 0),
            'claims_pruned': claim_res.get('pruned_invalid', 0),
            'vec_embedded': vec_res.get('embedded_total', 0),
            'twin_facts': twin_res.get('source_fact_count', 0),
            'took_ms': int((time.monotonic() - t0) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': str(exc)[:300], 'took_ms': int((time.monotonic() - t0) * 1000)}
    finally:
        with contextlib.suppress(OSError):
            lock.close()


def main() -> int:
    no_llm = '--no-llm' in sys.argv
    res = run_tick(allow_llm=not no_llm)
    _write_log(res)
    return 0 if res.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
