"""edge_sensors.py — Voice recorder & smartwatch multi-device ingestion adapters for ReEng.

Supports two Phase 4 edge capture streams without adding heavyweight dependencies:
1. Voice Recorder (`import_recorder_dir`):
   - Scans mounted USB/synced recorder folders (Plaud / Sony / Zoom / DJI Mic) for audio files
   - Parses device timestamps from common recorder filename conventions (`YYYYMMDD_HHMMSS`,
     `YYYY-MM-DD_HH-MM-SS`, etc.) with mtime fallback
   - Registers device (`kind='recorder'`), records clock offset observations, deduplicates via
     `source_ref` and `media.sha256`, and hands off to `reeng_ingest.ingest_file` (or custom callback)
2. Smartwatch (`import_watch_bundle`):
   - Imports companion export bundles containing short voice memos + optional wearable context spans
     (commute / workout / meeting check-in / quick note markers)
   - Registers device (`kind='watch'`), records `clock_observations`, ingests memos, and indexes
     sanitized wearable context spans into `l1_screen_spans` + `l0_screen_spans` + `l0_screen_fts`
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from typing import Any


def _ensure_paths() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    adapters_root = os.path.abspath(os.path.join(here, '..'))
    repo_root = os.path.abspath(os.path.join(here, '..', '..'))
    for cand in (
        os.path.join(repo_root, 'core', 'ingest'),
        os.path.join(repo_root, 'core'),
        repo_root,
        adapters_root,
        os.path.join(repo_root, 'adapters'),
    ):
        if os.path.isdir(cand) and cand not in sys.path:
            sys.path.insert(0, cand)


_ensure_paths()
import reeng_ingest as ring
from hyprland_sensor.hyprland_sensor import ingest_sensor_spans

RECORDER_ADAPTER = 'voice_recorder_usb'
WATCH_AUDIO_ADAPTER = 'watch_voice_memo'
WATCH_CONTEXT_ADAPTER = 'watch_context'

AUDIO_EXTENSIONS = frozenset({'.wav', '.m4a', '.mp3', '.flac', '.ogg', '.opus', '.aac', '.mp4'})

_FILENAME_TS_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 2026-12-08_14-30-15 or 2026-12-08 14.30.15
    re.compile(
        r'(?P<y>20\d{2})[-_.](?P<mo>\d{2})[-_.](?P<d>\d{2})[T _-](?P<h>\d{2})[-_.:](?P<mi>\d{2})[-_.:](?P<s>\d{2})'
    ),
    # 20261208_143015 or 20261208-143015 or 20261208143015
    re.compile(r'(?P<y>20\d{2})(?P<mo>\d{2})(?P<d>\d{2})[T _-]?(?P<h>\d{2})(?P<mi>\d{2})(?P<s>\d{2})'),
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def parse_filename_timestamp_ms(filename: str, *, tz_offset_min: int = 480) -> int | None:
    """Parse recording start timestamp in UTC ms from common voice recorder filenames."""
    base = os.path.basename(filename or '')
    tz = dt.timezone(dt.timedelta(minutes=int(tz_offset_min)))
    for pat in _FILENAME_TS_PATTERNS:
        m = pat.search(base)
        if not m:
            continue
        try:
            parsed = dt.datetime(
                int(m.group('y')), int(m.group('mo')), int(m.group('d')),
                int(m.group('h')), int(m.group('mi')), int(m.group('s')),
                tzinfo=tz,
            )
            return int(parsed.timestamp() * 1000)
        except ValueError:
            continue
    return None


def _ensure_device_and_clock(
    con: sqlite3.Connection,
    *,
    device_id: str,
    device_label: str,
    device_kind: str,
    clock_offset_ms: int | None = None,
    clock_uncertainty_ms: int = 2000,
    clock_method: str = 'assumed',
) -> None:
    t_now = _now_ms()
    con.execute(
        'INSERT OR IGNORE INTO devices (device_id, label, kind, created_at_ms) VALUES (?, ?, ?, ?)',
        (device_id, device_label, device_kind, t_now),
    )
    if clock_offset_ms is not None:
        con.execute(
            'INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method, detail_json) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (device_id, t_now, int(clock_offset_ms), int(clock_uncertainty_ms), clock_method, '{}'),
        )
    con.commit()


def _time_args(start_ms: int | None, path: str) -> dict[str, Any]:
    """`ingest_file` arguments that place a recording: its known start, else the file's mtime as the end."""
    if start_ms is not None:
        return {'hint': f'@{start_ms}'}
    return {'upload_utc_ms': int(os.path.getmtime(path) * 1000)}


def _already_ingested(con: sqlite3.Connection, source_ref: str, file_sha256: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM ingest_batches WHERE source_ref = ? AND status = 'ready' LIMIT 1",
        (source_ref,),
    ).fetchone()
    if row is not None:
        return True
    mrow = con.execute('SELECT 1 FROM media WHERE sha256 = ? LIMIT 1', (file_sha256,)).fetchone()
    return mrow is not None


def import_recorder_dir(
    con: sqlite3.Connection,
    folder_path: str,
    *,
    device_id: str = 'recorder_1',
    device_label: str = 'Voice Recorder',
    tz_offset_min: int = 480,
    clock_offset_ms: int | None = 0,
    dry_run: bool = False,
    limit: int | None = None,
    ingest_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scan a voice recorder folder and ingest new recordings with filename timestamps & dedup."""
    root = os.path.abspath(folder_path)
    if not os.path.isdir(root):
        raise FileNotFoundError(f'recorder folder not found: {root}')

    if not dry_run:
        _ensure_device_and_clock(
            con,
            device_id=device_id,
            device_label=device_label,
            device_kind='recorder',
            clock_offset_ms=clock_offset_ms,
            clock_uncertainty_ms=3000,
            clock_method='recorder_usb_sync',
        )

    candidates: list[str] = []
    for dirpath, _, filenames in os.walk(root):
        for fn in sorted(filenames):
            ext = os.path.splitext(fn)[1].lower()
            if ext in AUDIO_EXTENSIONS:
                candidates.append(os.path.join(dirpath, fn))
    candidates.sort()

    do_ingest = ingest_fn or ring.ingest_file
    imported: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for fpath in candidates:
        if limit is not None and len(imported) + len(failed) >= int(limit):
            break  # of new files: the ones already here must not use the limit up
        rel = os.path.relpath(fpath, root).replace('\\', '/')
        fsha = _sha256_file(fpath)
        source_ref = f'recorder:{device_id}:{fsha[:16]}'
        start_ms = parse_filename_timestamp_ms(fpath, tz_offset_min=tz_offset_min)
        if start_ms is not None:
            start_ms -= int(clock_offset_ms or 0)  # the file name is on the recorder's clock
        ts_source = 'filename_ts' if start_ms is not None else 'file_mtime'

        if _already_ingested(con, source_ref, fsha):
            skipped.append({'file': rel, 'source_ref': source_ref, 'reason': 'already_ingested'})
            continue

        if dry_run:
            imported.append({
                'file': rel,
                'source_ref': source_ref,
                'sha256': fsha,
                'estimated_start_ms': start_ms,
                'ts_source': ts_source,
                'dry_run': True,
            })
            continue

        try:
            res = do_ingest(
                con,
                fpath,
                device_id,
                RECORDER_ADAPTER,
                source_ref,
                title=os.path.splitext(os.path.basename(fpath))[0],
                **_time_args(start_ms, fpath),
                manifest={'rel_path': rel, 'ts_source': ts_source, 'device_kind': 'recorder'},
            )
            imported.append({
                'file': rel,
                'source_ref': source_ref,
                'ts_source': ts_source,
                'result': res,
            })
        except Exception as exc:  # noqa: BLE001
            failed.append({'file': rel, 'source_ref': source_ref, 'error': str(exc)})

    return {
        'ok': len(failed) == 0,
        'device_id': device_id,
        'adapter': RECORDER_ADAPTER,
        'scanned': len(imported) + len(skipped) + len(failed),
        'imported_count': len(imported),
        'skipped_count': len(skipped),
        'failed_count': len(failed),
        'imported': imported,
        'skipped': skipped,
        'failed': failed,
        'dry_run': dry_run,
    }


def import_watch_bundle(
    con: sqlite3.Connection,
    bundle_manifest_path: str,
    *,
    dry_run: bool = False,
    ingest_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Import a smartwatch companion JSON bundle (voice memos + wearable context spans).

    Expected JSON schema:
    {
      "device_id": "apple_watch",
      "device_label": "Apple Watch Ultra",
      "clock_offset_ms": -120,
      "clock_uncertainty_ms": 500,
      "memos": [
        {"path": "memo1.m4a", "ref": "watch:m1", "recorded_at_ms": 1796600000000, "title": "Commute idea"}
      ],
      "context_spans": [
        {"start_ms": 1796599800000, "end_ms": 1796601600000, "activity": "commute", "note": "地铁通勤"}
      ]
    }
    """
    mpath = os.path.abspath(bundle_manifest_path)
    base_dir = os.path.dirname(mpath)
    with open(mpath, encoding='utf-8') as f:
        bundle = json.load(f)
    if not isinstance(bundle, dict):
        raise ValueError('watch bundle manifest must be a JSON object')

    device_id = str(bundle.get('device_id') or 'watch_1')
    device_label = str(bundle.get('device_label') or 'Smartwatch')
    clock_off = int(bundle.get('clock_offset_ms') or 0)  # every time in the bundle is on the watch's clock
    clock_unc = int(bundle.get('clock_uncertainty_ms') or 1000)

    if not dry_run:
        _ensure_device_and_clock(
            con,
            device_id=device_id,
            device_label=device_label,
            device_kind='watch',
            clock_offset_ms=clock_off,
            clock_uncertainty_ms=clock_unc,
            clock_method='watch_companion_sync',
        )

    raw_contexts = bundle.get('context_spans') or []
    normalized_spans: list[dict[str, Any]] = []
    for idx, c in enumerate(raw_contexts):
        if not isinstance(c, dict):
            continue
        s_ms = int(c.get('start_ms') or 0)
        e_ms = max(s_ms, int(c.get('end_ms') or s_ms))
        if s_ms <= 0:
            continue
        activity = str(c.get('activity') or 'wearable_event').strip()
        note = str(c.get('note') or activity).strip()
        normalized_spans.append({
            'span_id': str(c.get('span_id') or f'wctx_{device_id}_{s_ms}_{idx}'),
            'device_id': device_id,
            'adapter': WATCH_CONTEXT_ADAPTER,
            'span_kind': 'focused',
            'start_ms': s_ms - clock_off,
            'end_ms': e_ms - clock_off,
            'app_name': f'watch:{activity}',
            'window_title': note,
            'domain': None,
            'category': 'wearable_context',
            'platform': 'watch',
            'text_clean': note,
            'resanitize': False,
            'meta': {k: v for k, v in c.items() if k not in ('start_ms', 'end_ms', 'span_id')},
        })

    spans_res = {'l1_written': 0, 'l0_written': 0}
    if normalized_spans and not dry_run:
        spans_res = ingest_sensor_spans(
            con,
            normalized_spans,
            device_id=device_id,
            device_label=device_label,
            device_kind='watch',
            source_adapter=WATCH_CONTEXT_ADAPTER,
            also_index_l0=True,
        )

    do_ingest = ingest_fn or ring.ingest_file
    memos_imported: list[dict[str, Any]] = []
    memos_skipped: list[dict[str, Any]] = []
    memos_failed: list[dict[str, Any]] = []

    for m in bundle.get('memos') or []:
        if not isinstance(m, dict) or not m.get('path'):
            continue
        raw_p = str(m['path'])
        audio_p = raw_p if os.path.isabs(raw_p) else os.path.abspath(os.path.join(base_dir, raw_p))
        if not os.path.isfile(audio_p):
            memos_failed.append({'path': raw_p, 'error': 'file_not_found'})
            continue
        fsha = _sha256_file(audio_p)
        ref = str(m.get('ref') or f'watch:{device_id}:{fsha[:16]}')
        if _already_ingested(con, ref, fsha):
            memos_skipped.append({'path': raw_p, 'ref': ref, 'reason': 'already_ingested'})
            continue
        if dry_run:
            memos_imported.append({'path': raw_p, 'ref': ref, 'sha256': fsha, 'dry_run': True})
            continue
        try:
            start_ms = int(m['recorded_at_ms']) - clock_off if m.get('recorded_at_ms') is not None else None
            res = do_ingest(
                con,
                audio_p,
                device_id,
                WATCH_AUDIO_ADAPTER,
                ref,
                title=str(m.get('title') or os.path.splitext(os.path.basename(audio_p))[0]),
                **_time_args(start_ms, audio_p),
                manifest={'watch_meta': m.get('meta') or {}, 'device_kind': 'watch'},
            )
            memos_imported.append({'path': raw_p, 'ref': ref, 'result': res})
        except Exception as exc:  # noqa: BLE001
            memos_failed.append({'path': raw_p, 'ref': ref, 'error': str(exc)})

    return {
        'ok': len(memos_failed) == 0,
        'device_id': device_id,
        'adapter': WATCH_AUDIO_ADAPTER,
        'context_spans_count': len(normalized_spans),
        'context_spans_written': spans_res.get('l1_written', 0),
        'memos_imported_count': len(memos_imported),
        'memos_skipped_count': len(memos_skipped),
        'memos_failed_count': len(memos_failed),
        'memos_imported': memos_imported,
        'memos_skipped': memos_skipped,
        'memos_failed': memos_failed,
        'dry_run': dry_run,
    }
