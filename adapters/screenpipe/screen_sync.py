"""screen_sync.py — incremental Screenpipe frames + ui_events -> reeng.db l0_screen_spans sync.

Screenpipe stays read-only:
- `frames` metadata is read via `/raw_sql` (never selecting `full_text`/`accessibility_text`, which
  hybrid-parquet-v1 rejects with HTTP 500); frame text is read via typed `GET /search?content_type=ocr`.
- `ui_events` (`app_switch` / `window_focus`) are read via `_bulk_logical_ui_events` so archived
  Parquet window titles and element text are included.

Before writing to `reeng.db`, every row goes through the shared rules in `reeng_screen` (URL stripping,
redaction of auth/incognito/financial windows, secret scrubbing, CJK spacing). Adjacent duplicate/near-identical
frames (digit/clock-normalized hash + Jaccard similarity, scoped per monitor `device_name`) and consecutive
same-window/same-domain UI events are coalesced into compact spans and indexed into `l0_screen_fts`.
Sync runs in bounded chunk transactions with watermark checkpoints and a settle delay for async OCR.
"""
from __future__ import annotations

import bisect
import contextlib
import datetime as dt
import json
import sqlite3
import urllib.request
import uuid

import reeng_fts as rfts
import reeng_query as rq
from reeng_screen import (
    _append_new_lines,
    _can_append_lines,
    _char_bigram_similar,
    _now_ms,
    _set_setting,
    _setting,
    _text_hash,
    redact_and_classify,
)

from screenpipe import client as spc

FRAME_SOURCE = 'screenpipe_frames'
UI_SOURCE = 'screenpipe_ui'
DEVICE = 'win'

FRAME_WM_KEY = 'sp_frame_sync_max_id'
UI_WM_KEY = 'sp_ui_sync_max_id'
LAST_KEY = 'sp_screen_sync_last_json'

FRAME_META_PAGE = 500
FRAME_CHUNK_SIZE = 1000
FRAME_MAX_PER_RUN = 2000
FRAME_SEARCH_PAGE = 100
FRAME_SETTLE_SEC = 120          # Wait for Screenpipe async OCR before advancing frame watermark
ORPHAN_OCR_GRACE_MS = 1_800_000  # 30 min: don't wedge forever on historical frames whose OCR never arrived

UI_PAGE = 500
UI_CHUNK_SIZE = 2500
UI_MAX_PER_RUN = 5000

FRAME_COALESCE_GAP_MS = 120_000   # 2 min
FRAME_COALESCE_MAX_SPAN_MS = 900_000  # 15 min max single span duration
UI_COALESCE_GAP_MS = 300_000      # 5 min



def _default_raw_sql(cfg: dict, token: str):
    return lambda q: spc.raw_sql(q, cfg, token=token)


def _default_http_get(cfg: dict, token: str):
    base = cfg['sp_url'].rsplit('/raw_sql', 1)[0]

    def _get(path_and_query: str) -> dict:
        req = urllib.request.Request(
            base + path_and_query,
            headers={'Authorization': 'Bearer ' + token},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))

    return _get


def _fetch_frame_meta_paged(
    raw_sql_fn,
    min_id: int,
    page: int,
    *,
    max_rows: int | None = None,
) -> tuple[list[dict], bool]:
    """Fetch bounded frame metadata pages via /raw_sql, returning (rows, has_more)."""
    out: list[dict] = []
    last = int(min_id)
    while True:
        take = int(page)
        if max_rows is not None:
            rem = int(max_rows) - len(out)
            if rem <= 0:
                return out, True
            take = min(take, rem)
        q = (
            'SELECT id, timestamp, app_name, window_name, browser_url, focused, '
            'capture_trigger, text_source, device_name, payload_full_text_length, '
            'payload_accessibility_length, snapshot_path '
            f'FROM frames WHERE id > {last} ORDER BY id LIMIT {take}'
        )
        rows = raw_sql_fn(q)
        out.extend(rows)
        if rows:
            last = int(rows[-1]['id'])
        if len(rows) < take:
            return out, False
        if max_rows is not None and len(out) >= int(max_rows):
            # Confirm whether any rows follow without loading another full batch
            peek = raw_sql_fn(f'SELECT id FROM frames WHERE id > {last} ORDER BY id LIMIT 1')
            return out, bool(peek)


def _fetch_frame_texts_via_search(http_get_fn, frame_meta: list[dict]) -> dict[int, dict]:
    """Fetch frame text payloads through Screenpipe's typed /search endpoint."""
    if not frame_meta:
        return {}
    times = [rq.parse_iso_ms(r['timestamp']) for r in frame_meta if r.get('timestamp')]
    if not times:
        return {}
    start_iso = rq.fmt_iso_tz(min(times) - 60_000, dt.timezone.utc)
    end_iso = rq.fmt_iso_tz(max(times) + 60_000, dt.timezone.utc)
    qs_base = urllib.parse.urlencode(
        {
            # Screenpipe 0.4.58 (hybrid-parquet-v1) also indexes the text_source='accessibility' frames under
            # content_type=ocr: on WIN the text lengths match exactly, and content_type=accessibility returns none
            'content_type': 'ocr',
            'start_time': start_iso,
            'end_time': end_iso,
            'limit': FRAME_SEARCH_PAGE,
        }
    )

    by_id: dict[int, dict] = {}
    offset = 0
    needed = {int(r['id']) for r in frame_meta}
    while True:
        resp = http_get_fn(f'/search?{qs_base}&offset={offset}')
        items = resp.get('data') or []
        if not items:
            break
        for it in items:
            c = it.get('content') or {}
            fid = c.get('frame_id')
            if fid is not None and int(fid) in needed and int(fid) not in by_id:
                by_id[int(fid)] = {
                    'text': c.get('text') or '',
                    'browser_url': c.get('browser_url'),
                    'app_name': c.get('app_name'),
                    'window_name': c.get('window_name'),
                    'text_source': c.get('text_source'),
                    'device_name': c.get('device_name'),
                }
        pag = resp.get('pagination') or {}
        total = pag.get('total')
        offset += len(items)
        if total is not None and offset >= int(total):
            break
        if len(by_id) >= len(needed):
            break
    return by_id


def _fetch_ui_paged(
    raw_sql_fn,
    min_id: int,
    page: int,
    *,
    max_rows: int | None = None,
) -> tuple[list[dict], bool]:
    """Fetch bounded _bulk_logical_ui_events pages via /raw_sql, returning (rows, has_more)."""
    out: list[dict] = []
    last = int(min_id)
    while True:
        take = int(page)
        if max_rows is not None:
            rem = int(max_rows) - len(out)
            if rem <= 0:
                return out, True
            take = min(take, rem)
        q = (
            'SELECT id, timestamp, event_type, app_name, window_title, browser_url, '
            'text_content, element_role, element_name '
            'FROM _bulk_logical_ui_events '
            f"WHERE id > {last} AND event_type IN ('app_switch', 'window_focus') "
            "AND app_name IS NOT NULL AND app_name != '' "
            f'ORDER BY id LIMIT {take}'
        )
        rows = raw_sql_fn(q)
        out.extend(rows)
        if rows:
            last = int(rows[-1]['id'])
        if len(rows) < take:
            return out, False
        if max_rows is not None and len(out) >= int(max_rows):
            peek = raw_sql_fn(
                'SELECT id FROM _bulk_logical_ui_events '
                f"WHERE id > {last} AND event_type IN ('app_switch', 'window_focus') "
                "AND app_name IS NOT NULL AND app_name != '' "
                'ORDER BY id LIMIT 1'
            )
            return out, bool(peek)


def _coalesce_frame_rows(frame_meta: list[dict], frame_texts: dict[int, dict], win_obs: list) -> list[dict]:
    normalized = []
    for r in frame_meta:
        fid = int(r['id'])
        txt_info = frame_texts.get(fid) or {}
        app = r.get('app_name') or txt_info.get('app_name')
        win = r.get('window_name') or txt_info.get('window_name')
        burl = r.get('browser_url') or txt_info.get('browser_url')
        dev_name = (r.get('device_name') or txt_info.get('device_name') or '').strip()
        raw_text = txt_info.get('text') or ''
        rc = redact_and_classify(app, win, burl, raw_text)
        snap_path = '' if rc['redacted'] else str(r.get('snapshot_path') or '').strip()
        utc_ms, _ = rq.win_to_utc_ms(win_obs, rq.parse_iso_ms(r['timestamp']))
        thash = _text_hash(rc['text_clean'])
        normalized.append({
            'fid': fid,
            'utc_ms': utc_ms,
            'device_name': dev_name,
            'text_source': r.get('text_source') or txt_info.get('text_source') or 'unknown',
            'capture_trigger': r.get('capture_trigger') or '',
            'snapshot_path': snap_path,
            'snapshot_frame_id': fid if snap_path else None,
            'thash': thash,
            **rc,
        })

    normalized.sort(key=lambda x: (x['utc_ms'], x['fid']))
    groups: list[dict] = []
    last_by_device: dict[str, dict] = {}
    for item in normalized:
        dev = item['device_name']
        prev = last_by_device.get(dev)
        can_merge = (
            prev is not None
            and item['utc_ms'] - prev['end_ms'] <= FRAME_COALESCE_GAP_MS
            and item['utc_ms'] - prev['start_ms'] <= FRAME_COALESCE_MAX_SPAN_MS
            and prev['device_name'] == dev
            and prev['app_name'] == item['app_name']
            and prev['window_title'] == item['window_title']
            and prev['domain'] == item['domain']
            and prev['redacted'] == item['redacted']
            and (
                prev['thash'] == item['thash']
                or (not prev['redacted'] and _char_bigram_similar(prev['last_text'], item['text_clean']))
            )
        )
        merged_clean = None
        if can_merge and not prev['redacted'] and item['text_clean'] and item['text_clean'] != prev['last_text']:
            fits, merged_clean = _can_append_lines(prev['text_clean'], item['text_clean'])
            if not fits:
                can_merge = False
        if can_merge:
            prev['end_ms'] = max(prev['end_ms'], item['utc_ms'])
            prev['last_id'] = item['fid']
            prev['frame_count'] += 1
            if not prev['redacted']:
                if merged_clean is not None:
                    prev['text_clean'] = merged_clean
                    prev['text_raw'] = _append_new_lines(prev['text_raw'], item['text_raw'])
                if item['text_clean']:
                    prev['last_text'] = item['text_clean']
                    prev['thash'] = _text_hash(prev['last_text'])
                if item.get('snapshot_path'):
                    prev['snapshot_path'] = item['snapshot_path']
                    prev['snapshot_frame_id'] = item['snapshot_frame_id']
            if item['capture_trigger'] and item['capture_trigger'] not in prev['triggers']:
                prev['triggers'].append(item['capture_trigger'])
        else:
            grp = {
                'span_id': f"sp_frame:{item['fid']}",
                'first_id': item['fid'],
                'last_id': item['fid'],
                'start_ms': item['utc_ms'],
                'end_ms': item['utc_ms'],
                'device_name': dev,
                'app_name': item['app_name'],
                'window_title': item['window_title'],
                'domain': item['domain'],
                'category': item['category'],
                'text_source': item['text_source'],
                'text_raw': item['text_raw'],
                'text_clean': item['text_clean'],
                'last_text': item['text_clean'],
                'redacted': item['redacted'],
                'thash': item['thash'],
                'frame_count': 1,
                'triggers': [item['capture_trigger']] if item['capture_trigger'] else [],
                'snapshot_path': item.get('snapshot_path') or '',
                'snapshot_frame_id': item.get('snapshot_frame_id'),
            }
            groups.append(grp)
            last_by_device[dev] = grp
    return groups


def _merge_text_snippets(existing: str, addition: str, max_len: int = 500) -> str:
    if not addition:
        return existing
    if not existing:
        return addition[:max_len]
    if addition in existing:
        return existing
    if len(existing) >= max_len:
        return existing
    combined = existing + ' | ' + addition
    return combined[:max_len]


def _coalesce_ui_rows(ui_rows: list[dict], win_obs: list) -> list[dict]:
    normalized = []
    for r in ui_rows:
        uid = int(r['id'])
        parts = []
        for col in ('text_content', 'element_name'):
            val = (r.get(col) or '').strip()
            if val and val not in parts:
                parts.append(val)
        raw_text = ' | '.join(parts)
        rc = redact_and_classify(r.get('app_name'), r.get('window_title'), r.get('browser_url'), raw_text)
        utc_ms, _ = rq.win_to_utc_ms(win_obs, rq.parse_iso_ms(r['timestamp']))
        normalized.append({
            'uid': uid,
            'utc_ms': utc_ms,
            'event_type': r.get('event_type') or 'window_focus',
            **rc,
        })

    normalized.sort(key=lambda x: (x['utc_ms'], x['uid']))
    groups: list[dict] = []
    for item in normalized:
        prev = groups[-1] if groups else None
        if (
            prev is not None
            and item['utc_ms'] - prev['end_ms'] <= UI_COALESCE_GAP_MS
            and prev['app_name'] == item['app_name']
            and prev['window_title'] == item['window_title']
            and prev['domain'] == item['domain']
            and prev['category'] == item['category']
            and prev['redacted'] == item['redacted']
        ):
            prev['end_ms'] = max(prev['end_ms'], item['utc_ms'])
            prev['last_id'] = item['uid']
            prev['event_count'] += 1
            if item['event_type'] not in prev['event_types']:
                prev['event_types'].append(item['event_type'])
            if not prev['redacted'] and item['text_clean']:
                prev['text_clean'] = _merge_text_snippets(prev['text_clean'], item['text_clean'])
                prev['text_raw'] = _merge_text_snippets(prev['text_raw'], item['text_raw'])
        else:
            groups.append({
                'span_id': f"sp_ui:{item['uid']}",
                'first_id': item['uid'],
                'last_id': item['uid'],
                'start_ms': item['utc_ms'],
                'end_ms': item['utc_ms'],
                'app_name': item['app_name'],
                'window_title': item['window_title'],
                'domain': item['domain'],
                'category': item['category'],
                'text_source': 'ui_event',
                'text_raw': item['text_raw'],
                'text_clean': item['text_clean'],
                'redacted': item['redacted'],
                'event_count': 1,
                'event_types': [item['event_type']],
            })
    return groups


def _record_batch(
    con: sqlite3.Connection,
    prefix: str,
    source_adapter: str,
    start_ms: int,
    end_ms: int,
    offset_ms: int,
    manifest: dict,
) -> str:
    batch_id = f'{prefix}_{uuid.uuid4().hex[:16]}'
    con.execute(
        'INSERT INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, '
        'range_start_ms, range_end_ms, clock_offset_ms, status, manifest_json) '
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'ready', ?)",
        (batch_id, source_adapter, DEVICE, _now_ms(), start_ms, end_ms, offset_ms,
         json.dumps(manifest, ensure_ascii=False)),
    )
    return batch_id


def _snapshot_prior_texts(
    con: sqlite3.Connection,
    source_adapter: str,
    min_source_id: int,
) -> tuple[list[int], list[tuple[int, int, str]]]:
    """Snapshot (first_id, last_id, text_raw) before --full deletes overlapping spans."""
    spans: list[tuple[int, int, str]] = []
    rows = con.execute(
        "SELECT span_id, text_raw, meta_json FROM l0_screen_spans "
        "WHERE source_adapter = ? AND redacted = 0 AND text_raw != ''",
        (source_adapter,),
    ).fetchall()
    for r in rows:
        try:
            meta = json.loads(r['meta_json'] or '{}')
        except ValueError:
            meta = {}
        fallback = 0
        if ':' in r['span_id']:
            with contextlib.suppress(ValueError):
                fallback = int(r['span_id'].split(':', 1)[1])
        first_id = int(meta.get('first_id', fallback))
        last_id = int(meta.get('last_id', first_id))
        if last_id >= min_source_id:
            spans.append((first_id, last_id, r['text_raw']))
    spans.sort(key=lambda x: (x[0], x[1]))
    return [s[0] for s in spans], spans


def _lookup_snapshot_text(
    snapshot: tuple[list[int], list[tuple[int, int, str]]] | None,
    fid: int,
) -> str | None:
    if not snapshot:
        return None
    starts, spans = snapshot
    idx = bisect.bisect_right(starts, fid) - 1
    while idx >= 0:
        first_id, last_id, text_raw = spans[idx]
        if first_id <= fid <= last_id:
            return text_raw
        if fid - last_id > 5000 and idx < len(spans) - 8:
            break
        idx -= 1
    return None


def _delete_adapter_spans(
    con: sqlite3.Connection,
    source_adapter: str,
    *,
    min_source_id: int | None = None,
) -> None:
    """Remove spans starting at/after Screenpipe's surviving ID horizon (preserving past-retention & boundary spans)."""
    if min_source_id is None:
        return
    first_id_expr = (
        "CAST(COALESCE("
        "json_extract(meta_json, '$.first_id'), "
        "CASE WHEN instr(span_id, ':') > 0 THEN substr(span_id, instr(span_id, ':') + 1) ELSE '0' END"
        ') AS INTEGER)'
    )
    params = (source_adapter, int(min_source_id))
    if rfts.has_table(con, 'l0_screen_fts'):
        rowid_subq = f'SELECT rowid FROM l0_screen_spans WHERE source_adapter = ? AND {first_id_expr} >= ?'
        con.execute(f'DELETE FROM l0_screen_fts WHERE rowid IN ({rowid_subq})', params)
    con.execute(f'DELETE FROM l0_screen_spans WHERE source_adapter = ? AND {first_id_expr} >= ?', params)
    con.execute(
        'DELETE FROM ingest_batches WHERE source_adapter = ? '
        'AND batch_id NOT IN (SELECT DISTINCT ingest_batch_id FROM l0_screen_spans WHERE ingest_batch_id IS NOT NULL)',
        (source_adapter,),
    )


_UPSERT_SPAN_SQL = (
    'INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, '
    'capture_kind, start_ms, end_ms, app_name, window_title, domain, category, '
    'text_source, text_raw, text_clean, redacted, meta_json, updated_at_ms) '
    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
    'ON CONFLICT(span_id) DO UPDATE SET '
    'source_adapter=excluded.source_adapter, device_id=excluded.device_id, '
    'ingest_batch_id=excluded.ingest_batch_id, capture_kind=excluded.capture_kind, '
    'start_ms=excluded.start_ms, end_ms=excluded.end_ms, app_name=excluded.app_name, '
    'window_title=excluded.window_title, domain=excluded.domain, category=excluded.category, '
    'text_source=excluded.text_source, '
    "text_raw=CASE WHEN excluded.redacted = 1 THEN '' WHEN excluded.text_raw != '' THEN excluded.text_raw ELSE "
    "l0_screen_spans.text_raw END, "
    "text_clean=CASE WHEN excluded.redacted = 1 THEN '' WHEN excluded.text_clean != '' THEN excluded.text_clean ELSE "
    "l0_screen_spans.text_clean END, "
    'redacted=excluded.redacted, meta_json=excluded.meta_json, updated_at_ms=excluded.updated_at_ms'
)


def _split_settled_frames(
    frame_meta: list[dict],
    win_obs: list,
    cur_now_ms: int,
    settle_sec: int,
) -> tuple[list[dict], int]:
    """Keep prefix of frames strictly older than settle_sec; defer newer frames cleanly."""
    if settle_sec <= 0:
        return frame_meta, 0
    cutoff_ms = cur_now_ms - int(settle_sec) * 1000
    settled: list[dict] = []
    for idx, r in enumerate(frame_meta):
        utc_ms, _ = rq.win_to_utc_ms(win_obs, rq.parse_iso_ms(r['timestamp']))
        if utc_ms > cutoff_ms:
            return settled, len(frame_meta) - idx
        settled.append(r)
    return settled, 0


def sync_frames(
    con: sqlite3.Connection,
    *,
    raw_sql_fn=None,
    http_get_fn=None,
    cfg: dict | None = None,
    full: bool = False,
    page: int = FRAME_META_PAGE,
    chunk_size: int = FRAME_CHUNK_SIZE,
    max_rows: int | None = None,
    settle_sec: int = FRAME_SETTLE_SEC,
    now_ms: int | None = None,
) -> dict:
    """Incrementally sync Screenpipe visual frames into l0_screen_spans + l0_screen_fts."""
    if con.in_transaction:
        raise RuntimeError('sync_frames() needs a connection with no open transaction')
    rfts.ensure_fts_schema(con)
    cfg = spc.effective_config(cfg)
    if raw_sql_fn is None or http_get_fn is None:
        token = spc.auth_token(cfg)
        raw_sql_fn = raw_sql_fn or _default_raw_sql(cfg, token)
        http_get_fn = http_get_fn or _default_http_get(cfg, token)

    t0 = _now_ms()
    effective_now = t0 if now_ms is None else int(now_ms)
    budget = (None if full else FRAME_MAX_PER_RUN) if max_rows is None else int(max_rows)
    wm_initial = int(_setting(con, FRAME_WM_KEY, '0'))
    scan_from = 0 if full else wm_initial
    wm_expected = wm_initial

    total_fetched = 0
    total_inserted = 0
    total_coalesced = 0
    total_missing_text = 0
    deferred_unsettled = 0
    has_more = False
    last_batch_id = None
    first_full_chunk = bool(full)
    prior_snapshot = None

    while True:
        chunk_cap = int(chunk_size)
        if budget is not None:
            rem = budget - total_fetched
            if rem <= 0:
                has_more = True
                break
            chunk_cap = min(chunk_cap, rem)

        raw_chunk, sql_has_more = _fetch_frame_meta_paged(raw_sql_fn, scan_from, page, max_rows=chunk_cap)
        if not raw_chunk:
            break

        win_obs_ro = rq._ro_device_offsets(con, DEVICE)
        settled_meta, chunk_deferred = _split_settled_frames(raw_chunk, win_obs_ro, effective_now, settle_sec)
        deferred_unsettled += chunk_deferred
        if not settled_meta:
            has_more = bool(sql_has_more or deferred_unsettled > 0)
            break

        frame_texts = _fetch_frame_texts_via_search(http_get_fn, settled_meta)

        # Pause advancing watermark before any recent frame whose OCR payload hasn't landed in /search yet
        ready_meta: list[dict] = []
        stalled_ocr = False
        for r in settled_meta:
            fid = int(r['id'])
            has_ocr_payload = int(r.get('payload_full_text_length') or 0) > 0
            if has_ocr_payload and fid not in frame_texts:
                total_missing_text += 1
                utc_ms, _ = rq.win_to_utc_ms(win_obs_ro, rq.parse_iso_ms(r['timestamp']))
                if (effective_now - utc_ms) < ORPHAN_OCR_GRACE_MS:
                    stalled_ocr = True
                    break
            ready_meta.append(r)

        if not ready_meta:
            has_more = bool(sql_has_more or stalled_ocr or deferred_unsettled > 0)
            break

        total_fetched += len(ready_meta)
        wm_new = max(scan_from, max(int(r['id']) for r in ready_meta))

        con.execute('BEGIN IMMEDIATE')
        try:
            if int(_setting(con, FRAME_WM_KEY, '0')) != wm_expected:
                con.rollback()
                return {
                    'ok': True,
                    'skipped': 'another frame sync round ran meanwhile',
                    'fetched': total_fetched,
                    'inserted': total_inserted,
                    'coalesced_existing': total_coalesced,
                    'missing_text': total_missing_text,
                    'deferred_unsettled': deferred_unsettled,
                    'has_more': has_more,
                    'max_id': int(_setting(con, FRAME_WM_KEY, '0')),
                    'took_ms': _now_ms() - t0,
                }

            if first_full_chunk:
                min_fid = int(raw_chunk[0]['id'])
                prior_snapshot = _snapshot_prior_texts(con, FRAME_SOURCE, min_fid)
                _delete_adapter_spans(con, FRAME_SOURCE, min_source_id=min_fid)

            if prior_snapshot:
                for r in ready_meta:
                    fid = int(r['id'])
                    cur_txt = (frame_texts.get(fid) or {}).get('text') or ''
                    if not cur_txt:
                        old_txt = _lookup_snapshot_text(prior_snapshot, fid)
                        if old_txt:
                            entry = dict(frame_texts.get(fid) or {})
                            entry['text'] = old_txt
                            frame_texts[fid] = entry

            win_obs = rq._ro_device_offsets(con, DEVICE)
            groups = _coalesce_frame_rows(ready_meta, frame_texts, win_obs)
            now = _now_ms()

            tails_by_device: dict[str, tuple[sqlite3.Row, dict]] = {}
            if not first_full_chunk and groups:
                min_tail_ms = min(g['start_ms'] for g in groups) - FRAME_COALESCE_GAP_MS
                recent_tails = con.execute(
                    "SELECT span_id, start_ms, end_ms, app_name, window_title, domain, redacted, text_raw, text_clean, "
                    "meta_json "
                    "FROM l0_screen_spans WHERE capture_kind='frame' AND end_ms >= ? "
                    "ORDER BY end_ms DESC, rowid DESC LIMIT 64",
                    (min_tail_ms,),
                ).fetchall()
                for tr in recent_tails:
                    try:
                        tm = json.loads(tr['meta_json'] or '{}')
                    except ValueError:
                        tm = {}
                    dev_key = tm.get('device_name', '')
                    if dev_key not in tails_by_device:
                        tails_by_device[dev_key] = (tr, tm)

            if tails_by_device and groups:
                remaining_groups: list[dict] = []
                seen_devices: set[str] = set()
                for g0 in groups:
                    dev_key = g0['device_name']
                    if dev_key not in seen_devices and dev_key in tails_by_device:
                        seen_devices.add(dev_key)
                        tail, tail_meta = tails_by_device[dev_key]
                        can_merge_tail = (
                            g0['start_ms'] - int(tail['end_ms']) <= FRAME_COALESCE_GAP_MS
                            and g0['end_ms'] - int(tail['start_ms']) <= FRAME_COALESCE_MAX_SPAN_MS
                            and tail['app_name'] == g0['app_name']
                            and tail['window_title'] == g0['window_title']
                            and tail['domain'] == g0['domain']
                            and int(tail['redacted']) == int(g0['redacted'])
                            and (
                                tail_meta.get('text_hash') == g0['thash']
                                or (
                                    not int(tail['redacted'])
                                    and _char_bigram_similar(tail['text_clean'], g0['text_clean'])
                                )
                            )
                        )
                        new_clean = tail['text_clean']
                        new_raw = tail['text_raw']
                        if can_merge_tail and not int(tail['redacted']) and g0['text_clean']:
                            fits, new_clean = _can_append_lines(new_clean, g0['text_clean'])
                            if not fits:
                                can_merge_tail = False
                            else:
                                new_raw = _append_new_lines(new_raw, g0['text_raw'])
                        if can_merge_tail:
                            tail_meta['last_id'] = g0['last_id']
                            tail_meta['frame_count'] = int(tail_meta.get('frame_count', 1)) + g0['frame_count']
                            tail_meta['text_hash'] = g0['thash']
                            if not int(tail['redacted']) and g0.get('snapshot_path'):
                                tail_meta['snapshot_path'] = g0['snapshot_path']
                                tail_meta['snapshot_frame_id'] = g0.get('snapshot_frame_id')
                            elif int(tail['redacted']):
                                tail_meta.pop('snapshot_path', None)
                                tail_meta.pop('snapshot_frame_id', None)
                            text_changed = new_clean != tail['text_clean']
                            con.execute(
                                'UPDATE l0_screen_spans SET end_ms=?, text_raw=?, text_clean=?, meta_json=?, '
                                'updated_at_ms=? '
                                'WHERE span_id=?',
                                (max(int(tail['end_ms']), g0['end_ms']), new_raw, new_clean,
                                 json.dumps(tail_meta, ensure_ascii=False), now, tail['span_id']),
                            )
                            if text_changed and not int(tail['redacted']):
                                rfts.upsert_screen_fts(
                                    con, tail['span_id'], tail['app_name'], tail['window_title'], tail['domain'],
                                    new_clean,
                                )
                            total_coalesced += g0['frame_count']
                            continue
                    seen_devices.add(dev_key)
                    remaining_groups.append(g0)
                groups = remaining_groups

            if groups:
                last_batch_id = _record_batch(
                    con,
                    'spfb',
                    FRAME_SOURCE,
                    groups[0]['start_ms'],
                    groups[-1]['end_ms'],
                    rq._nearest_offset(win_obs, now)[0],
                    {'kind': 'frames', 'fetched': len(ready_meta), 'spans': len(groups), 'max_id': wm_new},
                )
                for g in groups:
                    meta_obj = {
                        'first_id': g['first_id'],
                        'last_id': g['last_id'],
                        'frame_count': g['frame_count'],
                        'text_hash': g['thash'],
                        'device_name': g['device_name'],
                        'triggers': g['triggers'],
                    }
                    if not g['redacted'] and g.get('snapshot_path'):
                        meta_obj['snapshot_path'] = g['snapshot_path']
                        if g.get('snapshot_frame_id') is not None:
                            meta_obj['snapshot_frame_id'] = g['snapshot_frame_id']
                    meta_json = json.dumps(meta_obj, ensure_ascii=False)
                    con.execute(
                        _UPSERT_SPAN_SQL,
                        (g['span_id'], FRAME_SOURCE, DEVICE, last_batch_id, 'frame', g['start_ms'], g['end_ms'],
                         g['app_name'], g['window_title'], g['domain'], g['category'], g['text_source'],
                         g['text_raw'], g['text_clean'], g['redacted'], meta_json, now),
                    )
                    if g['redacted']:
                        rfts.delete_screen_fts(con, g['span_id'])
                    else:
                        rfts.upsert_screen_fts(
                            con, g['span_id'], g['app_name'], g['window_title'], g['domain'], g['text_clean']
                        )
                    total_inserted += 1

            _set_setting(con, FRAME_WM_KEY, str(wm_new))
            con.commit()
        except BaseException:
            con.rollback()
            raise

        first_full_chunk = False
        scan_from = wm_new
        wm_expected = wm_new

        if stalled_ocr or chunk_deferred > 0:
            has_more = bool(stalled_ocr or sql_has_more or deferred_unsettled > 0)
            break
        if not sql_has_more:
            has_more = False
            break
        if budget is not None and total_fetched >= budget:
            has_more = True
            break

    return {
        'ok': True,
        'fetched': total_fetched,
        'inserted': total_inserted,
        'coalesced_existing': total_coalesced,
        'missing_text': total_missing_text,
        'deferred_unsettled': deferred_unsettled,
        'has_more': has_more,
        'max_id': wm_expected,
        'batch_id': last_batch_id,
        'took_ms': _now_ms() - t0,
    }


def sync_ui_events(
    con: sqlite3.Connection,
    *,
    raw_sql_fn=None,
    cfg: dict | None = None,
    full: bool = False,
    page: int = UI_PAGE,
    chunk_size: int = UI_CHUNK_SIZE,
    max_rows: int | None = None,
) -> dict:
    """Incrementally sync Screenpipe _bulk_logical_ui_events into l0_screen_spans + l0_screen_fts."""
    if con.in_transaction:
        raise RuntimeError('sync_ui_events() needs a connection with no open transaction')
    rfts.ensure_fts_schema(con)
    cfg = spc.effective_config(cfg)
    if raw_sql_fn is None:
        token = spc.auth_token(cfg)
        raw_sql_fn = _default_raw_sql(cfg, token)

    t0 = _now_ms()
    budget = (None if full else UI_MAX_PER_RUN) if max_rows is None else int(max_rows)
    wm_initial = int(_setting(con, UI_WM_KEY, '0'))
    scan_from = 0 if full else wm_initial
    wm_expected = wm_initial

    total_fetched = 0
    total_inserted = 0
    total_coalesced = 0
    has_more = False
    last_batch_id = None
    first_full_chunk = bool(full)

    while True:
        chunk_cap = int(chunk_size)
        if budget is not None:
            rem = budget - total_fetched
            if rem <= 0:
                has_more = True
                break
            chunk_cap = min(chunk_cap, rem)

        ui_rows, sql_has_more = _fetch_ui_paged(raw_sql_fn, scan_from, page, max_rows=chunk_cap)
        if not ui_rows:
            break

        total_fetched += len(ui_rows)
        wm_new = max(scan_from, max(int(r['id']) for r in ui_rows))

        con.execute('BEGIN IMMEDIATE')
        try:
            if int(_setting(con, UI_WM_KEY, '0')) != wm_expected:
                con.rollback()
                return {
                    'ok': True,
                    'skipped': 'another ui sync round ran meanwhile',
                    'fetched': total_fetched,
                    'inserted': total_inserted,
                    'coalesced_existing': total_coalesced,
                    'has_more': has_more,
                    'max_id': int(_setting(con, UI_WM_KEY, '0')),
                    'took_ms': _now_ms() - t0,
                }

            if first_full_chunk:
                _delete_adapter_spans(con, UI_SOURCE, min_source_id=int(ui_rows[0]['id']))

            win_obs = rq._ro_device_offsets(con, DEVICE)
            groups = _coalesce_ui_rows(ui_rows, win_obs)
            now = _now_ms()

            tail = None if first_full_chunk else con.execute(
                "SELECT span_id, end_ms, app_name, window_title, domain, category, redacted, "
                "text_raw, text_clean, meta_json "
                "FROM l0_screen_spans WHERE capture_kind='ui_event' ORDER BY end_ms DESC, rowid DESC LIMIT 1"
            ).fetchone()
            if tail is not None and groups:
                g0 = groups[0]
                try:
                    tail_meta = json.loads(tail['meta_json'] or '{}')
                except ValueError:
                    tail_meta = {}
                if (
                    g0['start_ms'] - int(tail['end_ms']) <= UI_COALESCE_GAP_MS
                    and tail['app_name'] == g0['app_name']
                    and tail['window_title'] == g0['window_title']
                    and tail['domain'] == g0['domain']
                    and tail['category'] == g0['category']
                    and int(tail['redacted']) == int(g0['redacted'])
                ):
                    tail_meta['last_id'] = g0['last_id']
                    tail_meta['event_count'] = int(tail_meta.get('event_count', 1)) + g0['event_count']
                    new_clean = tail['text_clean']
                    new_raw = tail['text_raw']
                    if not g0['redacted'] and g0['text_clean']:
                        new_clean = _merge_text_snippets(new_clean, g0['text_clean'])
                        new_raw = _merge_text_snippets(new_raw, g0['text_raw'])
                    text_changed = new_clean != tail['text_clean']
                    con.execute(
                        'UPDATE l0_screen_spans SET end_ms=?, text_raw=?, text_clean=?, meta_json=?, updated_at_ms=? '
                        'WHERE span_id=?',
                        (max(int(tail['end_ms']), g0['end_ms']), new_raw, new_clean,
                         json.dumps(tail_meta, ensure_ascii=False), now, tail['span_id']),
                    )
                    if text_changed and not int(tail['redacted']):
                        rfts.upsert_screen_fts(
                            con, tail['span_id'], tail['app_name'], tail['window_title'], tail['domain'], new_clean
                        )
                    total_coalesced += g0['event_count']
                    groups = groups[1:]

            if groups:
                last_batch_id = _record_batch(
                    con,
                    'spub',
                    UI_SOURCE,
                    groups[0]['start_ms'],
                    groups[-1]['end_ms'],
                    rq._nearest_offset(win_obs, now)[0],
                    {'kind': 'ui_events', 'fetched': len(ui_rows), 'spans': len(groups), 'max_id': wm_new},
                )
                for g in groups:
                    meta_json = json.dumps({
                        'first_id': g['first_id'],
                        'last_id': g['last_id'],
                        'event_count': g['event_count'],
                        'event_types': g['event_types'],
                    }, ensure_ascii=False)
                    con.execute(
                        _UPSERT_SPAN_SQL,
                        (g['span_id'], UI_SOURCE, DEVICE, last_batch_id, 'ui_event', g['start_ms'], g['end_ms'],
                         g['app_name'], g['window_title'], g['domain'], g['category'], g['text_source'],
                         g['text_raw'], g['text_clean'], g['redacted'], meta_json, now),
                    )
                    if g['redacted']:
                        rfts.delete_screen_fts(con, g['span_id'])
                    else:
                        rfts.upsert_screen_fts(
                            con, g['span_id'], g['app_name'], g['window_title'], g['domain'], g['text_clean']
                        )
                    total_inserted += 1

            _set_setting(con, UI_WM_KEY, str(wm_new))
            con.commit()
        except BaseException:
            con.rollback()
            raise

        first_full_chunk = False
        scan_from = wm_new
        wm_expected = wm_new

        if not sql_has_more:
            has_more = False
            break
        if budget is not None and total_fetched >= budget:
            has_more = True
            break

    return {
        'ok': True,
        'fetched': total_fetched,
        'inserted': total_inserted,
        'coalesced_existing': total_coalesced,
        'has_more': has_more,
        'max_id': wm_expected,
        'batch_id': last_batch_id,
        'took_ms': _now_ms() - t0,
    }


def sync(
    con: sqlite3.Connection,
    *,
    raw_sql_fn=None,
    http_get_fn=None,
    cfg: dict | None = None,
    full: bool = False,
    include_frames: bool = True,
    include_ui: bool = True,
    max_frames: int | None = None,
    max_ui: int | None = None,
    settle_sec: int = FRAME_SETTLE_SEC,
    now_ms: int | None = None,
) -> dict:
    """Sync Screenpipe visual frames and UI events into l0_screen_spans (isolating per-stream failures)."""
    if con.in_transaction:
        raise RuntimeError('sync() needs a connection with no open transaction')
    rfts.ensure_fts_schema(con)
    cfg = spc.effective_config(cfg)
    if raw_sql_fn is None or (include_frames and http_get_fn is None):
        token = spc.auth_token(cfg)
        raw_sql_fn = raw_sql_fn or _default_raw_sql(cfg, token)
        if include_frames:
            http_get_fn = http_get_fn or _default_http_get(cfg, token)

    t0 = _now_ms()
    frames_res: dict | None = None
    ui_res: dict | None = None

    if include_frames:
        try:
            frames_res = sync_frames(
                con,
                raw_sql_fn=raw_sql_fn,
                http_get_fn=http_get_fn,
                cfg=cfg,
                full=full,
                max_rows=max_frames,
                settle_sec=settle_sec,
                now_ms=now_ms,
            )
        except Exception as e:  # noqa: BLE001
            if con.in_transaction:
                con.rollback()
            frames_res = {'ok': False, 'error': str(e)}

    if include_ui:
        try:
            ui_res = sync_ui_events(
                con,
                raw_sql_fn=raw_sql_fn,
                cfg=cfg,
                full=full,
                max_rows=max_ui,
            )
        except Exception as e:  # noqa: BLE001
            if con.in_transaction:
                con.rollback()
            ui_res = {'ok': False, 'error': str(e)}

    all_ok = (frames_res is None or bool(frames_res.get('ok'))) and (ui_res is None or bool(ui_res.get('ok')))
    summary = {
        'ok': all_ok,
        'full': full,
        'frames': frames_res,
        'ui_events': ui_res,
        'took_ms': _now_ms() - t0,
        'at_ms': t0,
    }
    con.execute('BEGIN IMMEDIATE')
    try:
        _set_setting(con, LAST_KEY, json.dumps(summary, ensure_ascii=False))
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return summary
