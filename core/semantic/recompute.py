"""recompute.py — End-to-end multimodal model hot-swap recomputation & rollback engine.

Architecture C Phase 4 guarantees:
- Swap LLM (`model_id`, `llm_url`, `backend_tag`, `prompt_ver`), L1 rule version, L3 distillation
  version, or plan ASR/OCR/diarization model refreshes without vendor lock-in.
- Non-destructive by design:
  1. Preserves 100% of `user_overrides`, `speaker_registry`, `speaker_aliases`, `tombstones`,
     and `vocab_candidates`.
  2. Previous active `l2_extractions` rows remain intact (`is_active=0`), enabling instant
     lossless `rollback_recompute(con, run_id)`.
  3. Respects RTX 5080 single-slot sequential execution and the screen source's pending-ASR deferral
     (`pending >= 4`) so real-time capture never starves.
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

import reeng_fts as rfts
import reeng_query as rq

from . import digital_twin as twin
from . import l1_engine as l1
from . import l2_engine as l2
from . import l3_engine as l3
from . import schema as sem_schema
from . import semantic_db as sdb
from . import worker as sem_worker
from .llm_client import build_llm_client, resolve_model_profile
from .ulid import new_ulid

DEFAULT_LAYERS = ('l1', 'l2', 'l3', 'twin', 'fts')
# A plan counts what is out of date here; other commands redo it (`ocr-enrich --reprocess`, `diarize-backfill --force`,
# `diarize-win --force`), and nothing transcribes a recording again
PLAN_ONLY_LAYERS = ('asr', 'ocr', 'diarize')
VALID_LAYERS = (*PLAN_ONLY_LAYERS, *DEFAULT_LAYERS)


def _now_ms() -> int:
    return int(time.time() * 1000)


def parse_layers(layers: list[str] | tuple[str, ...] | str | None, *, to_run: bool = False) -> list[str]:
    """The layers asked for, in order. ValueError for an unknown one, and for one that can be planned but not run."""
    if layers is None:
        return list(DEFAULT_LAYERS)
    raw = [x.strip().lower() for x in (layers.split(',') if isinstance(layers, str) else layers) if str(x).strip()]
    seen: list[str] = []
    for item in raw:
        if item not in VALID_LAYERS:
            raise ValueError(f'unsupported recompute layer: {item!r} (valid: {VALID_LAYERS})')
        if to_run and item in PLAN_ONLY_LAYERS:
            raise ValueError(f'recompute can plan this layer but not run it: {item!r}')
        if item not in seen:
            seen.append(item)
    return [x for x in VALID_LAYERS if x in seen]


def _select_target_scenes(
    con: sqlite3.Connection,
    *,
    dates: list[str] | None = None,
    scene_ids: list[str] | None = None,
    since_date: str | None = None,
    limit: int | None = None,
) -> list[sqlite3.Row]:
    where = ["lifecycle != 'tombstoned'"]
    params: list[Any] = []
    if scene_ids:
        ph = ','.join('?' for _ in scene_ids)
        where.append(f'scene_id IN ({ph})')
        params.extend(scene_ids)
    if dates:
        ph = ','.join('?' for _ in dates)
        where.append(f'primary_date IN ({ph})')
        params.extend(dates)
    if since_date:
        where.append('primary_date >= ?')
        params.append(since_date)
    lim_sql = f' LIMIT {int(limit)}' if limit is not None else ''
    return con.execute(
        f"SELECT * FROM l1_scenes WHERE {' AND '.join(where)} ORDER BY start_ms ASC{lim_sql}",
        params,
    ).fetchall()


def _select_target_dates(
    con: sqlite3.Connection,
    *,
    dates: list[str] | None = None,
    since_date: str | None = None,
    tz_offset_min: int = 480,
) -> list[str]:
    if dates:
        return sorted(set(dates))
    scene_dates = {
        str(r[0])
        for r in con.execute(
            "SELECT DISTINCT primary_date FROM l1_scenes WHERE lifecycle != 'tombstoned' ORDER BY primary_date ASC"
        )
    }
    if not scene_dates and rfts.has_table(con, 'l0_utterances'):
        scene_dates = set(sem_worker._discover_recent_dates(con, 3650, tz_offset_min))
    if since_date:
        scene_dates = {d for d in scene_dates if d >= since_date}
    return sorted(scene_dates)


# ---------------------------------------------------------------------------
# Plan (Dry-Run Stale Detection Across Modalities & Semantic Layers)
# ---------------------------------------------------------------------------


def _l1_config(prof: dict[str, Any]) -> l1.L1Config:
    return l1.L1Config(rule_schema_ver=str(prof['l1_rule_ver'])) if prof.get('l1_rule_ver') else l1.L1Config()


def plan_recompute(
    con: sqlite3.Connection,
    *,
    profile_name: str | None = None,
    profile_overrides: dict[str, Any] | None = None,
    layers: list[str] | tuple[str, ...] | str | None = None,
    dates: list[str] | None = None,
    scene_ids: list[str] | None = None,
    since_date: str | None = None,
    force: bool = False,
    limit: int | None = None,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect reeng.db (read-only safe) and estimate stale items for a model hot-swap."""
    cfg = cfg or rq.load_ro_config()
    _, _, tz_off_min = rq.resolve_tz(tz_mode, cfg)
    eff_layers = parse_layers(layers)
    prof = resolve_model_profile(profile_name, cfg=cfg, overrides=profile_overrides)

    target_model = prof['llm_model']
    target_backend = prof['llm_backend_tag']
    target_l1_ver = _l1_config(prof).config_hash()  # what run_l1_window stores as l1_rule_ver
    target_policy_ver = str(prof.get('policy_ver') or l2.POLICY_VERSION)
    target_distill_ver = str(prof.get('distill_ver') or l3.DISTILL_VERSION)

    plan: dict[str, Any] = {
        'ok': True,
        'profile': {k: v for k, v in prof.items() if k not in ('llm_api_key',)},
        'layers': eff_layers,
        'force': bool(force),
        'scope': {'dates': dates, 'scene_ids': scene_ids, 'since_date': since_date, 'limit': limit},
        'counts': {},
        'targets': {},
    }

    # Optional L0 modality checks (ASR / OCR / Diarize)
    if 'asr' in eff_layers and rfts.has_table(con, 'media'):
        media_rows = con.execute('SELECT media_id, path, device_id FROM media ORDER BY start_ms ASC').fetchall()
        plan['counts']['asr_media'] = len(media_rows)
        plan['targets']['asr_media_ids'] = [str(r['media_id']) for r in media_rows[:200]]

    if 'ocr' in eff_layers and rfts.has_table(con, 'l0_screen_spans'):
        ocr_rows = con.execute(
            "SELECT span_id, app_name, meta_json FROM l0_screen_spans WHERE capture_kind='frame' AND redacted=0"
        ).fetchall()
        stale_ocr: list[str] = []
        for r in ocr_rows:
            try:
                meta = json.loads(r['meta_json'] or '{}')
            except ValueError:
                meta = {}
            if meta.get('snapshot_path') and (force or meta.get('rapidocr_engine') != prof['ocr_engine']):
                stale_ocr.append(str(r['span_id']))
        plan['counts']['ocr_spans'] = len(stale_ocr)
        plan['targets']['ocr_span_ids'] = stale_ocr[:200]

    if 'diarize' in eff_layers and rfts.has_table(con, 'speaker_voiceprints'):
        vp_rows = con.execute('SELECT speaker_ref, model_id FROM speaker_voiceprints').fetchall()
        stale_vp = [str(r['speaker_ref']) for r in vp_rows if force or str(r['model_id']) != prof['diarize_model']]
        plan['counts']['diarize_voiceprints'] = len(stale_vp)
        plan['targets']['diarize_voiceprints'] = stale_vp[:200]

    if 'l1' in eff_layers and rfts.has_table(con, 'l1_scenes'):
        target_dates = _select_target_dates(con, dates=dates, since_date=since_date, tz_offset_min=tz_off_min)
        stale_dates: list[str] = []
        for d in target_dates:
            if force:
                stale_dates.append(d)
                continue
            row = con.execute(
                "SELECT 1 FROM l1_scenes WHERE primary_date=? AND lifecycle!='tombstoned' AND l1_rule_ver != ? LIMIT 1",
                (d, target_l1_ver),
            ).fetchone()
            if row is not None:
                stale_dates.append(d)
        plan['counts']['l1_dates'] = len(stale_dates)
        plan['targets']['l1_dates'] = stale_dates

    scenes = (
        _select_target_scenes(con, dates=dates, scene_ids=scene_ids, since_date=since_date, limit=limit)
        if rfts.has_table(con, 'l1_scenes')
        else []
    )
    stale_l2: list[dict[str, Any]] = []
    if 'l2' in eff_layers:
        for s in scenes:
            sid = str(s['scene_id'])
            mode = l2.base_extraction_mode(s['scene_type'], s['has_user_commentary'])
            act = con.execute(
                'SELECT l2_cache_key, model_id, prompt_ver, policy_ver, extraction_status '
                'FROM l2_extractions WHERE scene_id=? AND extraction_mode=? AND is_active=1 LIMIT 1',
                (sid, mode),
            ).fetchone()
            reason = None
            if force:
                reason = 'forced'
            elif act is None:
                reason = 'missing_active_l2'
            elif str(act['model_id']) not in ('rule_fastpath', target_model):
                reason = f"model_changed:{act['model_id']}->{target_model}"
            elif (
                prof.get('prompt_ver')
                and str(act['prompt_ver']) != str(prof['prompt_ver'])
                and str(act['model_id']) != 'rule_fastpath'
            ):
                reason = f"prompt_changed:{act['prompt_ver']}->{prof['prompt_ver']}"
            elif str(act['policy_ver']) != target_policy_ver:
                reason = f"policy_changed:{act['policy_ver']}->{target_policy_ver}"
            if reason:
                stale_l2.append({
                    'scene_id': sid,
                    'primary_date': str(s['primary_date']),
                    'scene_type': str(s['scene_type']),
                    'extraction_mode': mode,
                    'prev_model_id': str(act['model_id']) if act else None,
                    'prev_l2_cache_key': str(act['l2_cache_key']) if act else None,
                    'reason': reason,
                })
        plan['counts']['l2_scenes'] = len(stale_l2)
        plan['targets']['l2_scenes'] = stale_l2

    if 'l3' in eff_layers and rfts.has_table(con, 'l2_extractions'):
        stale_l2_ids = {x['scene_id'] for x in stale_l2}
        stale_l3: list[str] = []
        for s in scenes:
            sid = str(s['scene_id'])
            if force or sid in stale_l2_ids:
                stale_l3.append(sid)
                continue
            has_l2 = con.execute(
                'SELECT 1 FROM l2_extractions WHERE scene_id=? AND is_active=1 '
                "AND extraction_status IN ('ok','commentary_only') LIMIT 1",
                (sid,),
            ).fetchone()
            if has_l2 is not None and not l3.l3_distill_is_current(con, sid, distill_ver=target_distill_ver):
                stale_l3.append(sid)
        plan['counts']['l3_scenes'] = len(stale_l3)
        plan['targets']['l3_scenes'] = stale_l3

    if 'twin' in eff_layers:
        plan['counts']['twin_refresh'] = 1
    if 'fts' in eff_layers:
        plan['counts']['fts_rebuild'] = 1

    plan['target_model'] = target_model
    plan['target_backend'] = target_backend
    plan['total_estimated_units'] = sum(int(v) for v in plan['counts'].values())
    return plan


# ---------------------------------------------------------------------------
# Execute Hot-Swap Recompute (Single-Slot Safe, Override-Preserving, Rollbackable)
# ---------------------------------------------------------------------------


def execute_recompute(
    con: sqlite3.Connection,
    *,
    profile_name: str | None = None,
    profile_overrides: dict[str, Any] | None = None,
    layers: list[str] | tuple[str, ...] | str | None = None,
    dates: list[str] | None = None,
    scene_ids: list[str] | None = None,
    since_date: str | None = None,
    force: bool = False,
    limit: int | None = None,
    llm_client: Any = None,
    allow_llm: bool = True,
    pending_dir: str | None = None,
    pending_limit: int = 4,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Execute a tracked, non-destructive model hot-swap recompute run with rollback snapshot."""
    eff_layers = parse_layers(layers, to_run=True)
    sem_schema.ensure_semantic_schema(con)
    cfg = cfg or rq.load_ro_config()
    _, _, tz_off_min = rq.resolve_tz(tz_mode, cfg)
    prof = resolve_model_profile(profile_name, cfg=cfg, overrides=profile_overrides)
    client = llm_client if llm_client is not None else (build_llm_client(prof, cfg=cfg) if allow_llm else None)

    plan = plan_recompute(
        con,
        profile_name=profile_name,
        profile_overrides=profile_overrides,
        layers=eff_layers,
        dates=dates,
        scene_ids=scene_ids,
        since_date=since_date,
        force=force,
        limit=limit,
        tz_mode=tz_mode,
        cfg=cfg,
    )

    t0 = int(now_ms) if now_ms is not None else _now_ms()
    run_id = new_ulid('rcmp_', ts_ms=t0)
    safe_prof = {k: v for k, v in prof.items() if k not in ('llm_api_key',)}

    # Capture rollback snapshot BEFORE mutating any L2 / L3 / Twin rows
    prev_active_l2: list[dict[str, Any]] = []
    for item in plan['targets'].get('l2_scenes') or []:
        if item.get('prev_l2_cache_key'):
            prev_active_l2.append({
                'scene_id': item['scene_id'],
                'extraction_mode': item['extraction_mode'],
                'l2_cache_key': item['prev_l2_cache_key'],
            })

    prev_fact_ids = {
        str(r['fact_id']): {
            'fact_id': str(r['fact_id']),
            'status': str(r['status']),
            'valid_to_ms': r['valid_to_ms'],
            'superseded_by': r['superseded_by'],
            'confidence': float(r['confidence']),
            'evidence_json': str(r['evidence_json']),
            'meta_json': str(r['meta_json']),
            'updated_at_ms': int(r['updated_at_ms']),
        }
        for r in con.execute(
            'SELECT fact_id, status, valid_to_ms, superseded_by, confidence, evidence_json, meta_json, updated_at_ms '
            'FROM memory_facts'
        )
    }
    prev_edges = {
        str(r['edge_id']): (r['valid_to_ms'], int(r['updated_at_ms']))
        for r in con.execute('SELECT edge_id, valid_to_ms, updated_at_ms FROM memory_edges')
    }
    prev_distill_map = {
        (str(r['scene_id']), str(r['l2_cache_key']), str(r['distill_ver'])): dict(r)
        for r in con.execute('SELECT * FROM l3_distill_runs')
    }
    prev_persona_row = con.execute("SELECT * FROM twin_persona_profile WHERE profile_key = 'default'").fetchone()
    prev_persona = dict(prev_persona_row) if prev_persona_row else None

    snapshot: dict[str, Any] = {
        'prev_active_l2': prev_active_l2,
        'new_active_l2': [],
        'prev_facts_state': [],
        'created_fact_ids': [],
        'created_edge_ids': [],
        'prev_edges_state': [],
        'created_distill_keys': [],
        'prev_distill_runs': [],
        'prev_persona': prev_persona,
    }
    stats: dict[str, Any] = {
        'l1_dates_processed': 0,
        'l2_recomputed': 0,
        'l2_deferred_asr_busy': 0,
        'l2_failed': 0,
        'l3_scenes_distilled': 0,
        'l3_facts_created': 0,
        'l3_facts_superseded': 0,
        'twin_refreshed': False,
        'fts_rebuilt': False,
        'errors': [],
    }

    con.execute(
        'INSERT INTO recompute_runs '
        '(run_id, profile_name, profile_json, layers_json, scope_json, status, snapshot_json, stats_json, '
        'started_at_ms) '
        "VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)",
        (
            run_id,
            prof['profile_name'],
            json.dumps(safe_prof, ensure_ascii=False),
            json.dumps(eff_layers, ensure_ascii=False),
            json.dumps(plan['scope'], ensure_ascii=False),
            json.dumps(snapshot, ensure_ascii=False),
            json.dumps(stats, ensure_ascii=False),
            t0,
        ),
    )
    con.commit()

    had_error = False
    had_defer = False

    # Replays the user's overrides and the speaker registry
    if 'l1' in eff_layers:
        l1_dates = plan['targets'].get('l1_dates') or []
        l1_cfg = _l1_config(prof)
        for d in l1_dates:
            try:
                s_ms, e_ms = sem_worker._date_bounds_ms(d, tz_off_min)
                inputs = sdb.load_window_inputs(con, s_ms, e_ms, d, tz_offset_min=tz_off_min)
                res = l1.run_l1_window(
                    inputs['window_bounds'],
                    inputs['utterances'],
                    inputs['screen_spans'],
                    inputs['speaker_reg'],
                    inputs['prev_scenes'],
                    inputs['user_overrides'],
                    cfg=l1_cfg,
                    llm_client=client if allow_llm else None,
                    now_ms=now_ms,
                    tz_offset_min=tz_off_min,
                    media_overlaps=inputs.get('media_overlaps'),
                )
                sdb.persist_l1_window(con, res, enqueue_l2=False)
                stats['l1_dates_processed'] += 1
            except Exception as exc:  # noqa: BLE001
                had_error = True
                stats['errors'].append(f'l1:{d}:{exc}')

    updated_l2_scene_ids: list[str] = []
    if 'l2' in eff_layers:
        l2_targets = list(plan['targets'].get('l2_scenes') or [])
        if stats['l1_dates_processed'] > 0:
            # Refresh L2 targets if L1 split/merged scenes during this run
            refreshed = plan_recompute(
                con,
                profile_name=profile_name,
                profile_overrides=profile_overrides,
                layers=['l2'],
                dates=dates,
                scene_ids=scene_ids,
                since_date=since_date,
                force=force,
                limit=limit,
                tz_mode=tz_mode,
                cfg=cfg,
            )
            l2_targets = list(refreshed['targets'].get('l2_scenes') or [])
            seen_prev = {(x['scene_id'], x['extraction_mode'], x['l2_cache_key']) for x in snapshot['prev_active_l2']}
            for item in l2_targets:
                if item.get('prev_l2_cache_key'):
                    key = (item['scene_id'], item['extraction_mode'], item['prev_l2_cache_key'])
                    if key not in seen_prev:
                        seen_prev.add(key)
                        snapshot['prev_active_l2'].append({
                            'scene_id': item['scene_id'],
                            'extraction_mode': item['extraction_mode'],
                            'l2_cache_key': item['prev_l2_cache_key'],
                        })
        for item in l2_targets:
            sid = item['scene_id']
            mode = item['extraction_mode']
            bundle = sdb.load_scene_bundle(con, sid)
            if bundle is None:
                continue

            # Guard: defer LLM call when the screen source's pending ASR queue >= pending_limit
            is_zero_llm = str(bundle.get('scene_type')) == 'ambient_noise' or (
                str(bundle.get('scene_type')) == 'media_consumption' and not bool(bundle.get('has_user_commentary'))
            )
            if not is_zero_llm:
                if not allow_llm or client is None:
                    had_defer = True
                    stats['l2_deferred_asr_busy'] += 1
                    continue
                pending_cnt = sem_worker.count_pending_transcriptions(pending_dir)
                if pending_cnt >= pending_limit:
                    had_defer = True
                    stats['l2_deferred_asr_busy'] += 1
                    sdb.enqueue_job(
                        con, job_type='l2_extract', target_key=sid, priority=45, payload={'extraction_mode': mode}
                    )
                    con.commit()
                    continue

            try:
                cur_ms = int(now_ms) if now_ms is not None else _now_ms()
                ext = l2.extract_scene_l2(
                    bundle,
                    llm_client=None if is_zero_llm else client,
                    extraction_mode=mode,
                    tz_offset_min=tz_off_min,
                    now_ms=cur_ms,
                )
                # Honor optional prompt_ver override on provenance/cache key when explicitly configured
                if prof.get('prompt_ver') and not is_zero_llm:
                    prov = ext.setdefault('provenance', {})
                    prov['prompt_version'] = str(prof['prompt_ver'])
                    ext['l2_cache_key'] = l2.compute_l2_cache_key(
                        bundle,
                        extraction_mode=mode,
                        model_id=str(prov.get('model_id') or prof['llm_model']),
                        backend_tag=str(prov.get('backend_tag') or prof['llm_backend_tag']),
                        prompt_ver=str(prof['prompt_ver']),
                        policy_ver=str(prof.get('policy_ver') or l2.POLICY_VERSION),
                    )
                # Persisting also retires an active row of the other base mode; remember it for the rollback
                for r in con.execute(
                    'SELECT extraction_mode, l2_cache_key FROM l2_extractions WHERE scene_id = ? AND is_active = 1 '
                    "AND extraction_mode IN ('default', 'commentary_only')", (sid,),
                ).fetchall():
                    prev = {'scene_id': sid, 'extraction_mode': r['extraction_mode'], 'l2_cache_key': r['l2_cache_key']}
                    if prev not in snapshot['prev_active_l2']:
                        snapshot['prev_active_l2'].append(prev)
                sdb.persist_l2_extraction(con, bundle, ext, is_active=True)
                snapshot['new_active_l2'].append({
                    'scene_id': sid,
                    'extraction_mode': mode,
                    'l2_cache_key': str(ext['l2_cache_key']),
                })
                updated_l2_scene_ids.append(sid)
                stats['l2_recomputed'] += 1
            except Exception as exc:  # noqa: BLE001
                had_error = True
                stats['l2_failed'] += 1
                stats['errors'].append(f'l2:{sid}:{exc}')

    if 'l3' in eff_layers:
        l3_targets = sorted(set((plan['targets'].get('l3_scenes') or []) + updated_l2_scene_ids))
        if l3_targets:
            try:
                cur_ms = int(now_ms) if now_ms is not None else _now_ms()
                d_res = l3.distill_l3_memory(
                    con,
                    scene_ids=l3_targets,
                    llm_client=None,
                    force=True,
                    now_ms=cur_ms,
                )
                stats['l3_scenes_distilled'] = int(d_res.get('scenes_distilled') or 0)
                stats['l3_facts_created'] = int(d_res.get('facts_created') or 0)
                stats['l3_facts_superseded'] = int(d_res.get('facts_superseded') or 0)
            except Exception as exc:  # noqa: BLE001
                had_error = True
                stats['errors'].append(f'l3:{exc}')

    # Record delta of L3 facts/edges/distill_runs for exact rollback
    cur_facts = {
        str(r['fact_id']): {
            'status': str(r['status']),
            'valid_to_ms': r['valid_to_ms'],
            'superseded_by': r['superseded_by'],
            'confidence': float(r['confidence']),
            'evidence_json': str(r['evidence_json']),
            'meta_json': str(r['meta_json']),
            'updated_at_ms': int(r['updated_at_ms']),
        }
        for r in con.execute(
            'SELECT fact_id, status, valid_to_ms, superseded_by, confidence, evidence_json, meta_json, updated_at_ms '
            'FROM memory_facts'
        )
    }
    for fid in cur_facts:
        if fid not in prev_fact_ids:
            snapshot['created_fact_ids'].append(fid)
        else:
            old = prev_fact_ids[fid]
            cur = cur_facts[fid]
            if any(
                old[k] != cur[k]
                for k in (
                    'status', 'valid_to_ms', 'superseded_by', 'confidence', 'evidence_json', 'meta_json',
                    'updated_at_ms',
                )
            ):
                snapshot['prev_facts_state'].append(old)

    cur_edges = {
        str(r['edge_id']): (r['valid_to_ms'], int(r['updated_at_ms']))
        for r in con.execute('SELECT edge_id, valid_to_ms, updated_at_ms FROM memory_edges')
    }
    snapshot['created_edge_ids'] = sorted(set(cur_edges) - set(prev_edges))
    # Restoring a superseded fact closes its supersedes edge
    snapshot['prev_edges_state'] = [
        {'edge_id': eid, 'valid_to_ms': old[0], 'updated_at_ms': old[1]}
        for eid, old in sorted(prev_edges.items())
        if eid in cur_edges and cur_edges[eid] != old
    ]

    cur_distill_map = {
        (str(r['scene_id']), str(r['l2_cache_key']), str(r['distill_ver'])): dict(r)
        for r in con.execute('SELECT * FROM l3_distill_runs')
    }
    snapshot['created_distill_keys'] = [list(k) for k in sorted(set(cur_distill_map) - set(prev_distill_map))]
    for k, old_d in sorted(prev_distill_map.items()):
        if k in cur_distill_map and cur_distill_map[k] != old_d:
            snapshot['prev_distill_runs'].append(old_d)

    if 'twin' in eff_layers:
        try:
            twin.refresh_persona_profile(con, tz_mode=tz_mode, cfg=cfg)
            stats['twin_refreshed'] = True
        except Exception as exc:  # noqa: BLE001
            had_error = True
            stats['errors'].append(f'twin:{exc}')

    if 'fts' in eff_layers:
        try:
            sem_schema.rebuild_l2_fts(con)
            sem_schema.rebuild_facts_fts(con)
            stats['fts_rebuilt'] = True
        except Exception as exc:  # noqa: BLE001
            had_error = True
            stats['errors'].append(f'fts:{exc}')

    finished_ms = int(now_ms) if now_ms is not None else _now_ms()
    final_status = 'completed'
    if (
        had_error
        and stats['l2_recomputed'] == 0
        and stats['l1_dates_processed'] == 0
        and stats['l3_scenes_distilled'] == 0
    ):
        final_status = 'failed'
    elif had_error or had_defer:
        final_status = 'partial'

    con.execute(
        'UPDATE recompute_runs SET status=?, snapshot_json=?, stats_json=?, finished_at_ms=? WHERE run_id=?',
        (
            final_status,
            json.dumps(snapshot, ensure_ascii=False),
            json.dumps(stats, ensure_ascii=False),
            finished_ms,
            run_id,
        ),
    )
    con.commit()

    return {
        'ok': final_status in ('completed', 'partial'),
        'run_id': run_id,
        'profile_name': prof['profile_name'],
        'target_model': prof['llm_model'],
        'status': final_status,
        'layers': eff_layers,
        'stats': stats,
        'took_ms': finished_ms - t0,
    }


# ---------------------------------------------------------------------------
# Instant Lossless Rollback
# ---------------------------------------------------------------------------


def rollback_recompute(
    con: sqlite3.Connection,
    run_id: str,
    *,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Losslessly roll back a recompute run: re-activate prior L2 rows, restore L3 facts/edges & twin."""
    sem_schema.ensure_semantic_schema(con)
    row = con.execute('SELECT * FROM recompute_runs WHERE run_id = ?', (run_id,)).fetchone()
    if row is None:
        raise KeyError(f'recompute run not found: {run_id}')
    if str(row['status']) == 'running':
        raise ValueError(f'cannot rollback recompute run while still running: {run_id}')
    if str(row['status']) == 'rolled_back':
        return {'ok': True, 'run_id': run_id, 'status': 'rolled_back', 'already_rolled_back': True}

    snapshot = json.loads(row['snapshot_json'] or '{}')
    t_now = int(now_ms) if now_ms is not None else _now_ms()

    restored_l2 = 0
    deactivated_l2 = 0
    reverted_facts = 0
    deleted_facts = 0
    deleted_edges = 0

    con.execute('BEGIN IMMEDIATE')
    try:
        # 1. Deactivate new L2 rows produced by this run
        for item in snapshot.get('new_active_l2') or []:
            cur = con.execute(
                'UPDATE l2_extractions SET is_active = 0 WHERE scene_id = ? AND extraction_mode = ? '
                'AND l2_cache_key = ?',
                (item['scene_id'], item['extraction_mode'], item['l2_cache_key']),
            )
            deactivated_l2 += cur.rowcount

        # 2. Re-activate prior L2 rows
        for item in snapshot.get('prev_active_l2') or []:
            cur = con.execute(
                'UPDATE l2_extractions SET is_active = 1 WHERE scene_id = ? AND extraction_mode = ? '
                'AND l2_cache_key = ?',
                (item['scene_id'], item['extraction_mode'], item['l2_cache_key']),
            )
            restored_l2 += cur.rowcount

        # 3. Restore previously modified memory_facts rows BEFORE deleting newly created superseding facts
        for old in snapshot.get('prev_facts_state') or []:
            cur = con.execute(
                'UPDATE memory_facts SET status = ?, valid_to_ms = ?, superseded_by = ?, '
                'confidence = COALESCE(?, confidence), evidence_json = COALESCE(?, evidence_json), '
                'meta_json = COALESCE(?, meta_json), updated_at_ms = ? WHERE fact_id = ?',
                (
                    old['status'], old['valid_to_ms'], old['superseded_by'],
                    old.get('confidence'), old.get('evidence_json'), old.get('meta_json'),
                    old['updated_at_ms'], old['fact_id'],
                ),
            )
            reverted_facts += cur.rowcount

        # 4. Delete newly created edges, facts, and distill runs; restore modified distill runs
        for eid in snapshot.get('created_edge_ids') or []:
            cur = con.execute('DELETE FROM memory_edges WHERE edge_id = ?', (eid,))
            deleted_edges += cur.rowcount
        for old_e in snapshot.get('prev_edges_state') or []:
            con.execute(
                'UPDATE memory_edges SET valid_to_ms = ?, updated_at_ms = ? WHERE edge_id = ?',
                (old_e['valid_to_ms'], old_e['updated_at_ms'], old_e['edge_id']),
            )

        # Null out any self-references among created facts before deleting
        created_fids = list(snapshot.get('created_fact_ids') or [])
        if created_fids:
            ph = ','.join('?' for _ in created_fids)
            con.execute(f'UPDATE memory_facts SET superseded_by = NULL WHERE superseded_by IN ({ph})', created_fids)
            cur = con.execute(f'DELETE FROM memory_facts WHERE fact_id IN ({ph})', created_fids)
            deleted_facts += cur.rowcount

        for key_triple in snapshot.get('created_distill_keys') or []:
            if len(key_triple) == 3:
                con.execute(
                    'DELETE FROM l3_distill_runs WHERE scene_id = ? AND l2_cache_key = ? AND distill_ver = ?',
                    (key_triple[0], key_triple[1], key_triple[2]),
                )
        for old_d in snapshot.get('prev_distill_runs') or []:
            con.execute(
                'INSERT OR REPLACE INTO l3_distill_runs '
                '(scene_id, l2_cache_key, distill_ver, facts_created, facts_superseded, edges_created, '
                'distilled_at_ms, l2_payload_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    old_d['scene_id'], old_d['l2_cache_key'], old_d['distill_ver'],
                    int(old_d['facts_created']), int(old_d['facts_superseded']),
                    int(old_d['edges_created']), int(old_d['distilled_at_ms']), old_d.get('l2_payload_hash'),
                ),
            )

        # 5. Restore twin_persona_profile snapshot if present
        prev_p = snapshot.get('prev_persona')
        if isinstance(prev_p, dict) and prev_p.get('profile_key'):
            con.execute(
                'INSERT OR REPLACE INTO twin_persona_profile '
                '(profile_key, display_name, speaking_style, decision_prefs, active_topics, vocab_aliases, '
                'source_fact_count, updated_at_ms) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    prev_p['profile_key'],
                    prev_p.get('display_name', 'self'),
                    prev_p.get('speaking_style', ''),
                    prev_p.get('decision_prefs', '[]'),
                    prev_p.get('active_topics', '[]'),
                    prev_p.get('vocab_aliases', '[]'),
                    int(prev_p.get('source_fact_count') or 0),
                    int(prev_p.get('updated_at_ms') or t_now),
                ),
            )

        con.execute(
            "UPDATE recompute_runs SET status = 'rolled_back', rolled_back_at_ms = ? WHERE run_id = ?",
            (t_now, run_id),
        )
        con.commit()
    except BaseException:
        if con.in_transaction:
            con.rollback()
        raise

    sem_schema.rebuild_l2_fts(con)
    sem_schema.rebuild_facts_fts(con)

    return {
        'ok': True,
        'run_id': run_id,
        'status': 'rolled_back',
        'restored_l2': restored_l2,
        'deactivated_l2': deactivated_l2,
        'reverted_facts': reverted_facts,
        'deleted_facts': deleted_facts,
        'deleted_edges': deleted_edges,
    }


def list_recompute_runs(con: sqlite3.Connection, *, limit: int = 20) -> dict[str, Any]:
    """Read-only query of recent model hot-swap recompute runs."""
    if not rfts.has_table(con, 'recompute_runs'):
        return {'ok': True, 'count': 0, 'runs': []}
    rows = con.execute(
        'SELECT run_id, profile_name, profile_json, layers_json, scope_json, status, stats_json, '
        'started_at_ms, finished_at_ms, rolled_back_at_ms '
        'FROM recompute_runs ORDER BY started_at_ms DESC LIMIT ?',
        (max(1, int(limit)),),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append({
            'run_id': r['run_id'],
            'profile_name': r['profile_name'],
            'profile': json.loads(r['profile_json'] or '{}'),
            'layers': json.loads(r['layers_json'] or '[]'),
            'scope': json.loads(r['scope_json'] or '{}'),
            'status': r['status'],
            'stats': json.loads(r['stats_json'] or '{}'),
            'started_at_ms': r['started_at_ms'],
            'finished_at_ms': r['finished_at_ms'],
            'rolled_back_at_ms': r['rolled_back_at_ms'],
        })
    return {'ok': True, 'count': len(out), 'runs': out}
