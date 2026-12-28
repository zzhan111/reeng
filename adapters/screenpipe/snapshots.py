"""snapshots.py — find the screenshot file of Screenpipe frame spans (read-only Screenpipe SQL).

RapidOCR enrichment (core/ingest/reeng_ocr.py) reads `meta_json.snapshot_path` of a frame span; spans synced
before Screenpipe kept snapshots lack it, and this fills it in from Screenpipe's `frames` table.
"""
from __future__ import annotations

import functools
import json
import sqlite3
import time
from collections.abc import Callable, Iterable
from typing import Any

from reeng_ocr import _normalize_app_set

from screenpipe import client as spc


def _now_ms() -> int:
    return int(time.time() * 1000)


def backfill_snapshot_paths(
    con: sqlite3.Connection,
    *,
    raw_sql_fn: Callable[[str], list[dict]] | None = None,
    cfg: dict | None = None,
    apps: Iterable[str] | None = None,
    limit: int = 300,
) -> dict[str, Any]:
    """Backfill `meta_json.snapshot_path` for historical non-redacted frame spans via read-only Screenpipe SQL."""
    t0 = _now_ms()
    app_list = _normalize_app_set(apps)
    if not app_list:
        return {'ok': True, 'candidates': 0, 'updated': 0, 'took_ms': 0}

    placeholders = ','.join('?' * len(app_list))
    rows = con.execute(
        f"SELECT span_id, meta_json FROM l0_screen_spans "
        f"WHERE capture_kind = 'frame' AND redacted = 0 "
        f"AND lower(app_name) IN ({placeholders}) "
        f"AND json_extract(meta_json, '$.snapshot_path') IS NULL "
        f"ORDER BY start_ms DESC LIMIT ?",
        (*app_list, int(limit)),
    ).fetchall()
    if not rows:
        return {'ok': True, 'candidates': 0, 'updated': 0, 'took_ms': _now_ms() - t0}

    if raw_sql_fn is None:
        cfg_eff = spc.effective_config(cfg)
        token = spc.auth_token(cfg_eff)
        raw_sql_fn = functools.partial(spc.raw_sql, cfg=cfg_eff, token=token)

    span_ranges: list[tuple[str, dict, int, int]] = []
    min_id: int | None = None
    max_id: int | None = None
    for r in rows:
        try:
            meta = json.loads(r['meta_json'] or '{}')
        except ValueError:
            meta = {}
        fallback_id = 0
        if ':' in r['span_id']:
            try:
                fallback_id = int(r['span_id'].split(':', 1)[1])
            except ValueError:
                fallback_id = 0
        f_id = int(meta.get('first_id', fallback_id) or 0)
        l_id = int(meta.get('last_id', f_id) or f_id)
        if f_id <= 0:
            continue
        lo, hi = min(f_id, l_id), max(f_id, l_id)
        span_ranges.append((r['span_id'], meta, lo, hi))
        min_id = lo if min_id is None else min(min_id, lo)
        max_id = hi if max_id is None else max(max_id, hi)

    if not span_ranges or min_id is None or max_id is None:
        return {'ok': True, 'candidates': len(rows), 'updated': 0, 'took_ms': _now_ms() - t0}

    # Fetch snapshots OUTSIDE any DB write transaction in bounded ID slices
    snap_by_fid: dict[int, str] = {}
    needed_ranges = sorted((lo, hi) for _, _, lo, hi in span_ranges)
    merged_ranges: list[list[int]] = []
    for lo, hi in needed_ranges:
        if merged_ranges and lo <= merged_ranges[-1][1] + 50:
            merged_ranges[-1][1] = max(merged_ranges[-1][1], hi)
        else:
            merged_ranges.append([lo, hi])

    for lo, hi in merged_ranges:
        last = lo - 1
        while last < hi:
            q = (
                "SELECT id, snapshot_path FROM frames "
                f"WHERE id > {last} AND id <= {hi} AND snapshot_path IS NOT NULL AND snapshot_path != '' "
                "ORDER BY id LIMIT 500"
            )
            sp_rows = raw_sql_fn(q)
            if not sp_rows:
                break
            for sr in sp_rows:
                sp = str(sr.get('snapshot_path') or '').strip()
                if sp:
                    snap_by_fid[int(sr['id'])] = sp
            last = int(sp_rows[-1]['id'])
            if len(sp_rows) < 500:
                break

    if not snap_by_fid:
        return {'ok': True, 'candidates': len(rows), 'updated': 0, 'took_ms': _now_ms() - t0}

    updates: list[tuple[str, str]] = []
    now = _now_ms()
    for span_id, meta, lo, hi in span_ranges:
        best_fid = None
        best_path = ''
        for fid in range(hi, lo - 1, -1):
            sp = snap_by_fid.get(fid)
            if sp:
                best_fid = fid
                best_path = sp
                break
        if best_path:
            meta['snapshot_path'] = best_path
            meta['snapshot_frame_id'] = best_fid
            updates.append((json.dumps(meta, ensure_ascii=False), span_id))

    updated_count = 0
    if updates:
        outer_tx = con.in_transaction
        if not outer_tx:
            con.execute('BEGIN IMMEDIATE')
        try:
            for meta_json, span_id in updates:
                cur = con.execute(
                    'UPDATE l0_screen_spans SET meta_json=?, updated_at_ms=? WHERE span_id=? AND redacted=0',
                    (meta_json, now, span_id),
                )
                updated_count += cur.rowcount
            if not outer_tx:
                con.commit()
        except BaseException:
            if not outer_tx and con.in_transaction:
                con.rollback()
            raise

    return {
        'ok': True,
        'candidates': len(rows),
        'updated': updated_count,
        'took_ms': _now_ms() - t0,
    }
