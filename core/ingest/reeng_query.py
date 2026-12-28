"""reeng_query.py — strictly read-only query and timeline engine for reeng.db (+ optional live screen source lines).

Opens reeng.db using SQLite URI `?mode=ro` and `PRAGMA query_only = ON`, never mutating the database
or creating config files. Device timestamps are normalized to UTC via `clock_observations`.
"""
from __future__ import annotations

import bisect
import contextlib
import datetime as dt
import itertools
import json
import os
import pathlib
import sqlite3
import unicodedata

import reeng_fts as rfts
import screen_source as ssrc

ESTIMATED_START_SOURCES = frozenset({'export_time_minus_duration', 'upload_minus_duration'})

DEFAULT_QUERY_CONFIG = {
    'reference_clock': 'utc',
    'display_utc_offset_min': 480,
    'display_tz_label': '北京时间',
}


DEFAULT_DATA_ROOT = os.path.join(os.path.expanduser('~'), 'reeng-data')


def data_root_configured() -> bool:
    """Whether the data directory was set explicitly (REENG_DATA) rather than defaulted."""
    return bool(os.environ.get('REENG_DATA') or os.environ.get('RECALL_DATA'))


def resolve_data_root() -> str:
    env_root = os.environ.get('REENG_DATA') or os.environ.get('RECALL_DATA')
    if env_root:
        return env_root
    return DEFAULT_DATA_ROOT


def resolve_db_path(root: str | None = None) -> str:
    base = root if root is not None else resolve_data_root()
    new_db = os.path.join(base, 'reeng.db')
    legacy_db = os.path.join(base, 'recall.db')
    if not os.path.exists(new_db) and os.path.exists(legacy_db):
        return legacy_db
    return new_db


def load_ro_config(config_path: str | None = None) -> dict:
    """Read ReEng config without creating or modifying files."""
    cfg = dict(DEFAULT_QUERY_CONFIG)
    if config_path is None:
        root = resolve_data_root()
        config_path = os.path.join(root, 'config.json')
    try:
        with open(config_path, encoding='utf-8') as f:
            cfg.update(json.load(f))
    except OSError:
        pass
    return cfg


def effective_config(cfg: dict | None) -> dict:
    """Config with DEFAULT_QUERY_CONFIG filled in under any keys the caller's dict lacks."""
    return {**DEFAULT_QUERY_CONFIG, **(cfg or load_ro_config())}


def open_ro(db_path: str) -> sqlite3.Connection:
    """Open an existing SQLite database strictly read-only (?mode=ro + PRAGMA query_only)."""
    if not os.path.exists(db_path):
        raise FileNotFoundError(f'ReEng database not found: {db_path}')
    uri = pathlib.Path(os.path.abspath(db_path)).as_uri() + '?mode=ro'
    con = sqlite3.connect(uri, uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout = 5000')
    con.execute('PRAGMA query_only = ON')
    return con


def is_estimated_start(start_source: str | None) -> bool:
    return (start_source or '') in ESTIMATED_START_SOURCES


def parse_iso_ms(value: str, default_tz: dt.tzinfo = dt.timezone.utc) -> int:
    """Parse an ISO-8601 datetime or YYYY-MM-DD date string into UTC milliseconds."""
    s = value.strip()
    if s.endswith(('Z', 'z')):
        s = s[:-1] + '+00:00'
    parsed = dt.datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz)
    return int(parsed.timestamp() * 1000)


def resolve_tz(tz_mode: str = 'display', cfg: dict | None = None) -> tuple[dt.tzinfo, str, int]:
    """Return (tzinfo, label, offset_minutes) for 'display', 'utc', or 'local'."""
    cfg = effective_config(cfg)
    mode = (tz_mode or 'display').lower()
    if mode == 'display':
        off_min = int(cfg.get('display_utc_offset_min', 480))
        tz = dt.timezone(dt.timedelta(minutes=off_min))
        label = cfg.get('display_tz_label') or f'UTC{off_min / 60:+.1f}'
        return tz, label, off_min
    if mode == 'utc':
        return dt.timezone.utc, 'UTC', 0
    if mode == 'local':
        local_dt = dt.datetime.now().astimezone()
        tz = local_dt.tzinfo or dt.timezone.utc
        utcoff = local_dt.utcoffset() or dt.timedelta(0)
        off_min = int(round(utcoff.total_seconds() / 60))
        return tz, local_dt.tzname() or 'local', off_min
    raise ValueError(f'invalid tz mode: {tz_mode!r} (expected display, utc, or local)')


def fmt_iso_tz(utc_ms: int, tz: dt.tzinfo) -> str:
    return dt.datetime.fromtimestamp(utc_ms / 1000, tz=tz).isoformat(timespec='milliseconds')


def fmt_display_ts(utc_ms: int, tz: dt.tzinfo) -> str:
    return dt.datetime.fromtimestamp(utc_ms / 1000, tz=tz).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]


def _validate_estimated_flags(exclude_estimated: bool, only_estimated: bool) -> None:
    if exclude_estimated and only_estimated:
        raise ValueError('cannot specify both --exclude-estimated and --only-estimated')


def _ro_device_offsets(con: sqlite3.Connection, device_id: str) -> list[tuple[int, int, int, str]]:
    rows = con.execute(
        'SELECT at_utc_ms, offset_ms, uncertainty_ms, method FROM clock_observations '
        'WHERE device_id=? ORDER BY at_utc_ms ASC',
        (device_id,),
    ).fetchall()
    return [(int(r['at_utc_ms']), int(r['offset_ms']), int(r['uncertainty_ms']), r['method']) for r in rows]


def _nearest_offset(obs: list[tuple[int, int, int, str]], utc_ms: int, default_off: int = 0) -> tuple[int, int, str]:
    if not obs:
        return default_off, 60_000, 'unknown'
    times = [x[0] for x in obs]
    idx = bisect.bisect_left(times, utc_ms)
    candidates = []
    if idx > 0:
        candidates.append(obs[idx - 1])
    if idx < len(obs):
        candidates.append(obs[idx])
    best = min(candidates, key=lambda x: abs(x[0] - utc_ms))
    return best[1], best[2], best[3]


def win_to_utc_ms(win_obs: list[tuple[int, int, int, str]], win_ms: int) -> tuple[int, int]:
    """Convert a WIN-clock timestamp to UTC using the nearest WIN clock observation. Returns (utc_ms, offset_ms)."""
    approx_utc = win_ms - _nearest_offset(win_obs, win_ms)[0]
    off_ms, _, _ = _nearest_offset(win_obs, approx_utc)
    return win_ms - off_ms, off_ms


def to_reference_ms(con: sqlite3.Connection, utc_ms: int, ref_clock: str | None = None) -> int:
    """Convert UTC ms to the configured reference clock (read-time only)."""
    if ref_clock is None:
        row = con.execute("SELECT value FROM settings WHERE key='reference_clock'").fetchone()
        ref_clock = row['value'] if row else 'utc'
    if ref_clock == 'utc':
        return utc_ms
    obs = _ro_device_offsets(con, ref_clock)
    if obs:
        off, _, _ = _nearest_offset(obs, utc_ms)
        return utc_ms + off
    return utc_ms


def _media_id_from_ref(audio_ref_json: str | None) -> str | None:
    if not audio_ref_json:
        return None
    with contextlib.suppress(ValueError, TypeError):
        data = json.loads(audio_ref_json)
        if isinstance(data, dict):
            return data.get('media_id')
    return None


def _media_columns(con: sqlite3.Connection) -> set[str]:
    return {r['name'] for r in con.execute('PRAGMA table_info(media)')}


def query_media(
    con: sqlite3.Connection,
    *,
    media_id: str | None = None,
    utc_from: int | None = None,
    utc_to: int | None = None,
    exclude_estimated: bool = False,
    only_estimated: bool = False,
    tz_mode: str = 'display',
    cfg: dict | None = None,
) -> dict:
    """Return media recordings with overlap and utterance count metadata."""
    _validate_estimated_flags(exclude_estimated, only_estimated)
    cfg = effective_config(cfg)
    tz, tz_label, off_min = resolve_tz(tz_mode, cfg)
    mic_source = ssrc.active(cfg).mic_overlap_source
    cols = _media_columns(con)
    pcm_sel = 'm.pcm_sha256' if 'pcm_sha256' in cols else 'NULL AS pcm_sha256'
    sql = (
        f'SELECT m.media_id, m.batch_id, m.device_id, m.path, m.sha256, {pcm_sel}, m.bytes, m.duration_ms, '
        'm.title, m.device_start_ms, m.start_source, m.start_ms, m.start_uncertainty_ms, m.updated_at_ms, '
        'b.source_adapter, b.source_ref, b.status, '
        '(SELECT COUNT(*) FROM l0_utterances u WHERE u.ingest_batch_id = m.batch_id) AS utterance_count, '
        'o.other_source, o.overlap_start_ms, o.overlap_end_ms, o.lag_ms, o.score, o.detail_json '
        'FROM media m '
        'JOIN ingest_batches b ON b.batch_id = m.batch_id '
        'LEFT JOIN media_overlaps o ON o.media_id = m.media_id AND o.other_source = ? '
        'WHERE 1=1'
    )
    params: list = [mic_source]
    if media_id:
        sql += ' AND m.media_id = ?'
        params.append(media_id)
    if utc_from is not None:
        sql += ' AND (m.start_ms + m.duration_ms) > ?'
        params.append(utc_from)
    if utc_to is not None:
        sql += ' AND m.start_ms < ?'
        params.append(utc_to)
    sql += ' ORDER BY m.start_ms ASC'

    items = []
    for r in con.execute(sql, params):
        est = is_estimated_start(r['start_source'])
        if exclude_estimated and est:
            continue
        if only_estimated and not est:
            continue
        start_ms = int(r['start_ms'])
        end_ms = start_ms + int(r['duration_ms'])
        overlap = None
        if r['other_source'] is not None:
            accepted = None
            if r['detail_json']:
                with contextlib.suppress(ValueError, TypeError):
                    accepted = json.loads(r['detail_json']).get('accepted')
            overlap = {
                'other_source': r['other_source'],
                'overlap_start_ms': r['overlap_start_ms'],
                'overlap_end_ms': r['overlap_end_ms'],
                'lag_ms': r['lag_ms'],
                'score': r['score'],
                'accepted': accepted,
            }
        items.append({
            'media_id': r['media_id'],
            'batch_id': r['batch_id'],
            'device_id': r['device_id'],
            'title': r['title'],
            'path': r['path'],
            'bytes': r['bytes'],
            'sha256': r['sha256'],
            'pcm_sha256': r['pcm_sha256'],
            'duration_ms': r['duration_ms'],
            'device_start_ms': r['device_start_ms'],
            'start_source': r['start_source'],
            'start_uncertainty_ms': r['start_uncertainty_ms'],
            'estimated': est,
            'start_ms': start_ms,
            'end_ms': end_ms,
            'start_utc': fmt_iso_tz(start_ms, dt.timezone.utc),
            'end_utc': fmt_iso_tz(end_ms, dt.timezone.utc),
            'start_iso': fmt_iso_tz(start_ms, tz),
            'end_iso': fmt_iso_tz(end_ms, tz),
            'source_adapter': r['source_adapter'],
            'source_ref': r['source_ref'],
            'status': r['status'],
            'utterance_count': r['utterance_count'],
            'overlap': overlap,
        })
    return {
        'ok': True,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'count': len(items),
        'media': items,
    }


def _fetch_reeng_utterances(
    con: sqlite3.Connection,
    *,
    utc_from: int | None = None,
    utc_to: int | None = None,
    exclude_estimated: bool = False,
    only_estimated: bool = False,
    search_text: str | None = None,
    limit: int = 10000,
    newest: bool = False,
    fetch_text: bool = True,
    source: ssrc.ScreenSource | None = None,
) -> list[dict]:
    """Rows in time order; when there are more than `limit`, the first ones, or the last ones with `newest`.

    Lines the screen source synced are labeled with its utterance_label, all others 'reeng'.
    """
    source = source or ssrc.ScreenSource()
    tx_col = 'u.text_clean' if fetch_text else 'length(u.text_clean) AS text_len'
    fts_expr = None
    like_terms: list[str] = []
    use_fts = False
    if (
        search_text
        and not rfts.query_has_unindexed_chars(search_text)
        and rfts.fts_is_ready(con, 'utterances')
    ):
        fts_expr, like_terms = rfts.build_fts_query(search_text)
        use_fts = fts_expr is not None

    if use_fts:
        sql = (
            f'SELECT u.utterance_id, u.source_adapter, u.device_id, u.channel, u.start_ms, u.end_ms, u.ts_precision, '
            f'{tx_col}, u.audio_ref_json, m.media_id, m.title, m.start_source '
            'FROM l0_utterances_fts f '
            'JOIN l0_utterances u ON u.utterance_id = f.utterance_id '
            'LEFT JOIN media m ON m.batch_id = u.ingest_batch_id '
            'WHERE f.tokens MATCH ?'
        )
        params: list = [fts_expr]
        # Verify any 1-char CJK/Kana terms that FTS bigram phrase matching skips
        for term in like_terms:
            if rfts.is_single_cjk_token(term):
                sql += ' AND u.text_clean LIKE ?'
                params.append(f'%{term}%')
    else:
        sql = (
            f'SELECT u.utterance_id, u.source_adapter, u.device_id, u.channel, u.start_ms, u.end_ms, u.ts_precision, '
            f'{tx_col}, u.audio_ref_json, m.media_id, m.title, m.start_source '
            'FROM l0_utterances u '
            'LEFT JOIN media m ON m.batch_id = u.ingest_batch_id '
            'WHERE 1=1'
        )
        params = []
        if search_text:
            q_norm = rfts.normalize_cjk_text(unicodedata.normalize('NFKC', search_text))
            terms = [t for t in q_norm.split() if t] or [q_norm.strip() or search_text.strip()]
            for term in terms:
                pat = term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
                sql += " AND lower(u.text_clean) LIKE lower(?) ESCAPE '\\'"
                params.append(f'%{pat}%')

    if utc_from is not None:
        sql += ' AND u.start_ms >= ?'
        params.append(utc_from)
    if utc_to is not None:
        sql += ' AND u.start_ms < ?'
        params.append(utc_to)
    est_list = ','.join(f"'{x}'" for x in sorted(ESTIMATED_START_SOURCES))
    if exclude_estimated:            # filter in SQL so LIMIT counts only rows that are kept
        sql += f' AND (m.start_source IS NULL OR m.start_source NOT IN ({est_list}))'
    if only_estimated:
        sql += f' AND m.start_source IN ({est_list})'
    sql += f" ORDER BY u.start_ms {'DESC' if newest else 'ASC'} LIMIT ?"
    params.append(int(limit))

    rows = con.execute(sql, params).fetchall()
    out = []
    for r in reversed(rows) if newest else rows:
        start_source = r['start_source']
        est = is_estimated_start(start_source)
        media_id = r['media_id'] or _media_id_from_ref(r['audio_ref_json'])
        tx = r['text_clean'] or '' if fetch_text else ''
        tx_len = len(tx) if fetch_text else int(r['text_len'] or 0)
        out.append({
            'source': source.utterance_label if r['source_adapter'] == source.utterance_adapter else 'reeng',
            'utterance_id': r['utterance_id'],
            'device_id': r['device_id'],
            'channel': r['channel'],
            'start_ms': int(r['start_ms']),
            'end_ms': int(r['end_ms']),
            'media_id': media_id,
            'title': r['title'],
            'start_source': start_source,
            'estimated': est,
            'ts_precision': r['ts_precision'],
            'clock_offset_ms': None,
            'text': tx,
            'text_len': tx_len,
        })
    return out


def _decorate_item(
    item: dict,
    *,
    con: sqlite3.Connection,
    tz: dt.tzinfo,
    ref_clock: str,
    with_text: bool,
) -> dict:
    start_ms = item['start_ms']
    end_ms = item['end_ms']
    ref_ms = to_reference_ms(con, start_ms, ref_clock)
    tx = item.get('text') or ''
    tx_len = item.get('text_len') if 'text_len' in item else len(tx)
    res = {
        'source': item['source'],
        'utterance_id': item['utterance_id'],
        'device_id': item['device_id'],
        'channel': item['channel'],
        'start_ms': start_ms,
        'end_ms': end_ms,
        'ref_ms': ref_ms,
        'start_utc': fmt_iso_tz(start_ms, dt.timezone.utc),
        'end_utc': fmt_iso_tz(end_ms, dt.timezone.utc),
        'start_iso': fmt_iso_tz(ref_ms, tz),
        'end_iso': fmt_iso_tz(to_reference_ms(con, end_ms, ref_clock), tz),
        'media_id': item['media_id'],
        'title': item['title'],
        'start_source': item['start_source'],
        'estimated': item['estimated'],
        'ts_precision': item['ts_precision'],
        'clock_offset_ms': item['clock_offset_ms'],
        'text_len': int(tx_len),
    }
    if with_text:
        res['text'] = tx
    else:
        res['redacted'] = True
    return res


def query_timeline(
    con: sqlite3.Connection,
    utc_from: int,
    utc_to: int,
    *,
    tz_mode: str = 'display',
    exclude_estimated: bool = False,
    only_estimated: bool = False,
    include_live: bool = False,
    with_text: bool = True,
    limit: int = 5000,
    cfg: dict | None = None,
) -> dict:
    """Query merged chronological timeline in [utc_from, utc_to)."""
    _validate_estimated_flags(exclude_estimated, only_estimated)
    cfg = effective_config(cfg)
    tz, tz_label, off_min = resolve_tz(tz_mode, cfg)
    row = con.execute("SELECT value FROM settings WHERE key='reference_clock'").fetchone()
    ref_clock = row['value'] if row else 'utc'

    src = ssrc.active(cfg)
    reeng_rows = _fetch_reeng_utterances(
        con,
        utc_from=utc_from,
        utc_to=utc_to,
        exclude_estimated=exclude_estimated,
        only_estimated=only_estimated,
        limit=limit,
        fetch_text=with_text,
        source=src,
    )
    live_rows: list[dict] = []
    if include_live and not only_estimated:
        live_rows = src.live_utterances(con, utc_from, utc_to, limit=limit, fetch_text=with_text)

    merged = sorted(reeng_rows + live_rows, key=lambda x: (x['start_ms'], x['end_ms'], x['source']))[:limit]
    items = [_decorate_item(it, con=con, tz=tz, ref_clock=ref_clock, with_text=with_text) for it in merged]
    reeng_cnt = sum(1 for it in items if it['source'] == 'reeng')
    src_cnt = sum(1 for it in items if it['source'] == src.utterance_label)
    return {
        'ok': True,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'from_ms': utc_from,
        'to_ms': utc_to,
        'from_utc': fmt_iso_tz(utc_from, dt.timezone.utc),
        'to_utc': fmt_iso_tz(utc_to, dt.timezone.utc),
        'from_iso': fmt_iso_tz(utc_from, tz),
        'to_iso': fmt_iso_tz(utc_to, tz),
        f'include_{src.utterance_label}': include_live,
        'counts': {
            'reeng_utterances': reeng_cnt,
            f'{src.utterance_label}_utterances': src_cnt,
            'total_utterances': len(items),
        },
        'items': items,
    }


def query_days(
    con: sqlite3.Connection,
    *,
    utc_from: int | None = None,
    utc_to: int | None = None,
    tz_mode: str = 'display',
    exclude_estimated: bool = False,
    only_estimated: bool = False,
    include_live: bool = False,
    cfg: dict | None = None,
) -> dict:
    """Summarize counts per calendar day (in the selected timezone)."""
    _validate_estimated_flags(exclude_estimated, only_estimated)
    cfg = effective_config(cfg)
    tz, tz_label, off_min = resolve_tz(tz_mode, cfg)
    src = ssrc.active(cfg)
    src_key = f'{src.utterance_label}_utterances'
    days: dict[str, dict] = {}

    def bucket(ms: int) -> dict:
        date_str = dt.datetime.fromtimestamp(ms / 1000, tz=tz).strftime('%Y-%m-%d')
        b = days.get(date_str)
        if b is None:
            b = {
                'date': date_str,
                'reeng_utterances': 0,
                src_key: 0,
                'total_utterances': 0,
                'media_ids': set(),
                'estimated_media_ids': set(),
                'first_ms': ms,
                'last_ms': ms,
            }
            days[date_str] = b
        else:
            b['first_ms'] = min(b['first_ms'], ms)
            b['last_ms'] = max(b['last_ms'], ms)
        return b

    for u in _fetch_reeng_utterances(
        con,
        utc_from=utc_from,
        utc_to=utc_to,
        exclude_estimated=exclude_estimated,
        only_estimated=only_estimated,
        limit=100_000,
        fetch_text=False,
        source=src,
    ):
        b = bucket(u['start_ms'])
        b[src_key if u['source'] == src.utterance_label else 'reeng_utterances'] += 1
        b['total_utterances'] += 1
        if u['media_id']:
            b['media_ids'].add(u['media_id'])
            if u['estimated']:
                b['estimated_media_ids'].add(u['media_id'])

    media_res = query_media(
        con,
        utc_from=utc_from,
        utc_to=utc_to,
        exclude_estimated=exclude_estimated,
        only_estimated=only_estimated,
        tz_mode=tz_mode,
        cfg=cfg,
    )
    for m in media_res['media']:
        b = bucket(m['start_ms'])
        b['media_ids'].add(m['media_id'])
        if m['estimated']:
            b['estimated_media_ids'].add(m['media_id'])

    if include_live and not only_estimated:
        lo = utc_from if utc_from is not None else 0
        hi = utc_to if utc_to is not None else 4_102_444_800_000  # 2100-01-01 UTC
        for u in src.live_utterances(con, lo, hi, limit=50_000, fetch_text=False):
            b = bucket(u['start_ms'])
            b[src_key] += 1
            b['total_utterances'] += 1

    day_list = []
    for d_key in sorted(days):
        b = days[d_key]
        day_list.append({
            'date': b['date'],
            'reeng_utterances': b['reeng_utterances'],
            src_key: b[src_key],
            'total_utterances': b['total_utterances'],
            'media_count': len(b['media_ids']),
            'estimated_media_count': len(b['estimated_media_ids']),
            'first_ms': b['first_ms'],
            'last_ms': b['last_ms'],
            'first_iso': fmt_iso_tz(b['first_ms'], tz),
            'last_iso': fmt_iso_tz(b['last_ms'], tz),
        })
    return {
        'ok': True,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        f'include_{src.utterance_label}': include_live,
        'count': len(day_list),
        'days': day_list,
    }


def query_day(
    con: sqlite3.Connection,
    date_str: str,
    *,
    tz_mode: str = 'display',
    exclude_estimated: bool = False,
    only_estimated: bool = False,
    include_live: bool = False,
    with_text: bool = True,
    limit: int = 5000,
    cfg: dict | None = None,
) -> dict:
    """Query media and timeline for a single YYYY-MM-DD calendar day in the selected timezone."""
    cfg = effective_config(cfg)
    tz, _, _ = resolve_tz(tz_mode, cfg)
    day_start = dt.datetime.strptime(date_str, '%Y-%m-%d').replace(tzinfo=tz)
    day_end = day_start + dt.timedelta(days=1)
    utc_from = int(day_start.timestamp() * 1000)
    utc_to = int(day_end.timestamp() * 1000)

    tl = query_timeline(
        con,
        utc_from,
        utc_to,
        tz_mode=tz_mode,
        exclude_estimated=exclude_estimated,
        only_estimated=only_estimated,
        include_live=include_live,
        with_text=with_text,
        limit=limit,
        cfg=cfg,
    )
    med = query_media(
        con,
        utc_from=utc_from,
        utc_to=utc_to,
        exclude_estimated=exclude_estimated,
        only_estimated=only_estimated,
        tz_mode=tz_mode,
        cfg=cfg,
    )
    tl['date'] = date_str
    tl['media_count'] = med['count']
    tl['media'] = med['media']
    return tl


def _span_overlaps_ranges(start_ms: int, end_ms: int, ranges: list[tuple[int, int]] | None) -> bool:
    return any(start_ms <= b_end and end_ms >= b_start for b_start, b_end in ranges or ())


def query_search_screen(
    con: sqlite3.Connection,
    search_text: str,
    *,
    app_name: str | None = None,
    utc_from: int | None = None,
    utc_to: int | None = None,
    tz_mode: str = 'display',
    with_text: bool = True,
    limit: int = 50,
    max_chars: int | None = None,
    exclude_time_ranges: list[tuple[int, int]] | None = None,
    cfg: dict | None = None,
) -> dict:
    """Search l0_screen_spans via CJK Bigram FTS5 (with LIKE fallback for single-char CJK)."""
    if not search_text or not search_text.strip():
        raise ValueError('search query must not be empty')
    cfg = effective_config(cfg)
    screen_label = ssrc.active(cfg).screen_label
    tz, tz_label, off_min = resolve_tz(tz_mode, cfg)
    if not rfts.has_table(con, 'l0_screen_spans'):
        return {
            'ok': True,
            'scope': 'screen',
            'query': search_text,
            'tz': tz_mode,
            'tz_label': tz_label,
            'tz_offset_min': off_min,
            'count': 0,
            'items': [],
        }

    row = con.execute("SELECT value FROM settings WHERE key='reference_clock'").fetchone()
    ref_clock = row['value'] if row else 'utc'
    has_unindexed = rfts.query_has_unindexed_chars(search_text)
    fts_expr, like_terms = rfts.build_fts_query(search_text)
    use_fts = (
        not has_unindexed
        and fts_expr is not None
        and rfts.fts_is_ready(con, 'screen')
    )

    # Rank first; the long texts are read below, only for the rows that stay
    if use_fts:
        sql = (
            'SELECT s.rowid AS row_id, s.start_ms, s.end_ms, bm25(l0_screen_fts) AS rank '
            'FROM l0_screen_fts f JOIN l0_screen_spans s ON s.rowid = f.rowid '
            'WHERE f.tokens MATCH ? AND s.redacted = 0'
        )
        params: list = [fts_expr]
        for term in like_terms:
            if rfts.is_single_cjk_token(term):
                sql += (
                    " AND (s.app_name LIKE ? OR s.window_title LIKE ? OR COALESCE(s.domain,'') LIKE ? "
                    "OR s.text_clean LIKE ?)"
                )
                params.extend([f'%{term}%'] * 4)
    else:
        sql = (
            'SELECT s.rowid AS row_id, s.start_ms, s.end_ms, 0.0 AS rank '
            'FROM l0_screen_spans s WHERE s.redacted = 0'
        )
        params = []
        q_norm = rfts.normalize_cjk_text(unicodedata.normalize('NFKC', search_text))
        raw_terms = [t for t in q_norm.split() if t]
        terms = raw_terms if (has_unindexed or not like_terms) else like_terms
        for term in terms:
            pat = term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            sql += (
                " AND lower(s.app_name || ' ' || s.window_title || ' ' || COALESCE(s.domain,'') "
                "|| ' ' || s.text_clean) LIKE lower(?) ESCAPE '\\'"
            )
            params.append(f'%{pat}%')

    if app_name:
        pat = app_name.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        sql += " AND lower(s.app_name) LIKE lower(?) ESCAPE '\\'"
        params.append(f'%{pat}%')
    if utc_from is not None:
        sql += ' AND s.end_ms >= ?'
        params.append(utc_from)
    if utc_to is not None:
        sql += ' AND s.start_ms < ?'
        params.append(utc_to)

    eff_limit = max(1, int(limit))
    sql += ' ORDER BY rank ASC, s.start_ms DESC' if use_fts else ' ORDER BY s.start_ms DESC'
    if not exclude_time_ranges:
        sql += ' LIMIT ?'
        params.append(eff_limit)

    allowed = (
        (r['row_id'], r['rank']) for r in con.execute(sql, params)
        if not _span_overlaps_ranges(r['start_ms'], r['end_ms'], exclude_time_ranges)
    )
    txt_col = 'text_clean' if with_text else 'length(text_clean) AS text_len'
    items = []
    for row_id, rank in list(itertools.islice(allowed, eff_limit)):
        r = con.execute(
            'SELECT span_id, device_id, capture_kind, start_ms, end_ms, app_name, window_title, domain, category, '
            f'text_source, {txt_col} FROM l0_screen_spans WHERE rowid = ? AND redacted = 0',
            (row_id,),
        ).fetchone()
        if r is None:
            continue
        start_ms = int(r['start_ms'])
        end_ms = int(r['end_ms'])
        ref_ms = to_reference_ms(con, start_ms, ref_clock)
        tx = r['text_clean'] or '' if with_text else ''
        tx_len = len(tx) if with_text else int(r['text_len'] or 0)
        tx_truncated = False
        if with_text and max_chars is not None and len(tx) > max_chars:
            tx = tx[:max_chars]
            tx_truncated = True
        it = {
            'item_kind': 'screen',
            'source': screen_label,
            'span_id': r['span_id'],
            'device_id': r['device_id'],
            'capture_kind': r['capture_kind'],
            'app_name': r['app_name'],
            'category': r['category'],
            'text_source': r['text_source'],
            'start_ms': start_ms,
            'end_ms': end_ms,
            'ref_ms': ref_ms,
            'start_utc': fmt_iso_tz(start_ms, dt.timezone.utc),
            'end_utc': fmt_iso_tz(end_ms, dt.timezone.utc),
            'start_iso': fmt_iso_tz(ref_ms, tz),
            'end_iso': fmt_iso_tz(to_reference_ms(con, end_ms, ref_clock), tz),
            'text_len': int(tx_len),
            'score': round(-float(rank), 4) if use_fts else 1.0,
        }
        if with_text:
            it['window_title'] = r['window_title']
            it['domain'] = r['domain']
            it['text'] = tx
            if tx_truncated:
                it['text_truncated'] = True
        else:
            it['redacted'] = True
        items.append(it)

    return {
        'ok': True,
        'scope': 'screen',
        'query': search_text,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'count': len(items),
        'items': items,
    }


def query_screen_ocr(
    con: sqlite3.Connection,
    *,
    utc_from: int | None = None,
    utc_to: int | None = None,
    app_name: str | None = None,
    query: str | None = None,
    capture_kind: str | None = None,
    only_with_text: bool = True,
    dedupe: bool = True,
    max_chars: int | None = 1200,
    limit: int = 30,
    exclude_time_ranges: list[tuple[int, int]] | None = None,
    tz_mode: str = 'display',
    cfg: dict | None = None,
) -> dict:
    """Browse non-redacted l0_screen_spans OCR/UI text chronologically by time range and/or app."""
    cfg = effective_config(cfg)
    screen_label = ssrc.active(cfg).screen_label
    tz, tz_label, off_min = resolve_tz(tz_mode, cfg)
    ck_norm = (capture_kind or 'all').strip().lower()
    if ck_norm not in ('all', 'frame', 'ui_event'):
        raise ValueError(f'invalid capture_kind: {capture_kind!r} (expected all, frame, or ui_event)')
    if not rfts.has_table(con, 'l0_screen_spans'):
        return {
            'ok': True,
            'tz': tz_mode,
            'tz_label': tz_label,
            'tz_offset_min': off_min,
            'dedupe': bool(dedupe),
            'count': 0,
            'has_more': False,
            'items': [],
        }

    row = con.execute("SELECT value FROM settings WHERE key='reference_clock'").fetchone()
    ref_clock = row['value'] if row else 'utc'

    # Order the spans by time alone, then read their long texts one by one until the page is full
    sql = 'SELECT s.rowid, s.start_ms, s.end_ms FROM l0_screen_spans s WHERE s.redacted = 0'
    params: list = []
    if utc_from is not None:
        sql += ' AND s.end_ms >= ?'
        params.append(int(utc_from))
    if utc_to is not None:
        sql += ' AND s.start_ms < ?'
        params.append(int(utc_to))
    if app_name and app_name.strip():
        pat = app_name.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        sql += " AND lower(s.app_name) LIKE lower(?) ESCAPE '\\'"
        params.append(f'%{pat}%')
    if ck_norm != 'all':
        sql += ' AND s.capture_kind = ?'
        params.append(ck_norm)
    sql += ' ORDER BY s.start_ms ASC, s.span_id ASC'

    row_sql = (
        'SELECT s.span_id, s.device_id, s.capture_kind, s.app_name, s.window_title, s.domain, s.category, '
        's.text_source, s.text_clean FROM l0_screen_spans s WHERE s.rowid = ? AND s.redacted = 0'
    )
    row_params: list = []
    if only_with_text:
        row_sql += " AND length(trim(COALESCE(s.text_clean, ''))) > 0"
    if query and query.strip():
        q_norm = rfts.normalize_cjk_text(unicodedata.normalize('NFKC', query.strip()))
        terms = [t for t in q_norm.split() if t]
        for term in terms:
            pat = term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            row_sql += (
                " AND lower(s.app_name || ' ' || s.window_title || ' ' || COALESCE(s.domain,'') "
                "|| ' ' || s.text_clean) LIKE lower(?) ESCAPE '\\'"
            )
            row_params.append(f'%{pat}%')

    eff_limit = max(1, int(limit))
    items: list[dict] = []
    last_dedupe_key: tuple[str, str, str] | None = None
    has_more = False
    scanned_spans = 0

    for row_id, start_ms, end_ms in con.execute(sql, params).fetchall():
        if _span_overlaps_ranges(start_ms, end_ms, exclude_time_ranges):
            continue
        r = con.execute(row_sql, (row_id, *row_params)).fetchone()
        if r is None:
            continue
        scanned_spans += 1
        raw_tx = r['text_clean'] or ''
        app_s = str(r['app_name'] or '')
        win_s = str(r['window_title'] or '')
        dedupe_key = (app_s.lower(), win_s.strip(), ' '.join(raw_tx.split()))

        if dedupe and items and dedupe_key == last_dedupe_key:
            prev = items[-1]
            if end_ms > prev['end_ms']:
                prev['end_ms'] = end_ms
                prev['end_utc'] = fmt_iso_tz(end_ms, dt.timezone.utc)
                prev['end_iso'] = fmt_iso_tz(to_reference_ms(con, end_ms, ref_clock), tz)
            prev['merged_spans'] += 1
            continue

        if len(items) >= eff_limit:
            has_more = True
            break

        tx = raw_tx
        tx_truncated = False
        if max_chars is not None and len(tx) > max_chars:
            tx = tx[:max_chars]
            tx_truncated = True

        ref_ms = to_reference_ms(con, start_ms, ref_clock)
        it = {
            'item_kind': 'screen',
            'source': screen_label,
            'span_id': r['span_id'],
            'device_id': r['device_id'],
            'capture_kind': r['capture_kind'],
            'app_name': app_s,
            'window_title': win_s,
            'domain': r['domain'],
            'category': r['category'],
            'text_source': r['text_source'],
            'start_ms': start_ms,
            'end_ms': end_ms,
            'start_utc': fmt_iso_tz(start_ms, dt.timezone.utc),
            'end_utc': fmt_iso_tz(end_ms, dt.timezone.utc),
            'start_iso': fmt_iso_tz(ref_ms, tz),
            'end_iso': fmt_iso_tz(to_reference_ms(con, end_ms, ref_clock), tz),
            'merged_spans': 1,
            'text_len': len(raw_tx),
            'text': tx,
        }
        if tx_truncated:
            it['text_truncated'] = True
        items.append(it)
        last_dedupe_key = dedupe_key

    return {
        'ok': True,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'from_iso': fmt_iso_tz(to_reference_ms(con, utc_from, ref_clock), tz) if utc_from is not None else None,
        'to_iso': fmt_iso_tz(to_reference_ms(con, utc_to, ref_clock), tz) if utc_to is not None else None,
        'app_name': app_name,
        'capture_kind': ck_norm,
        'dedupe': bool(dedupe),
        'scanned_spans': scanned_spans,
        'count': len(items),
        'has_more': has_more,
        'items': items,
    }


def query_screen_summary(
    con: sqlite3.Connection,
    date_str: str,
    *,
    tz_mode: str = 'display',
    cfg: dict | None = None,
) -> dict:
    """Summarize l0_screen_spans activity for a single YYYY-MM-DD calendar day."""
    cfg = effective_config(cfg)
    tz, tz_label, off_min = resolve_tz(tz_mode, cfg)
    day_start = dt.datetime.strptime(date_str, '%Y-%m-%d').replace(tzinfo=tz)
    day_end = day_start + dt.timedelta(days=1)
    utc_from = int(day_start.timestamp() * 1000)
    utc_to = int(day_end.timestamp() * 1000)

    if not rfts.has_table(con, 'l0_screen_spans'):
        return {
            'ok': True, 'date': date_str, 'tz': tz_mode, 'tz_label': tz_label, 'tz_offset_min': off_min,
            'total_spans': 0, 'frame_spans': 0, 'ui_spans': 0, 'redacted_spans': 0,
            'apps': [], 'categories': {},
        }

    apps: dict[str, dict] = {}
    categories: dict[str, int] = {}
    total_spans = 0
    frame_spans = 0
    ui_spans = 0
    redacted_spans = 0

    for r in con.execute(
        'SELECT capture_kind, start_ms, end_ms, app_name, window_title, category, redacted '
        'FROM l0_screen_spans WHERE end_ms >= ? AND start_ms < ? ORDER BY start_ms ASC',
        (utc_from, utc_to),
    ):
        total_spans += 1
        kind = r['capture_kind']
        if kind == 'frame':
            frame_spans += 1
        else:
            ui_spans += 1
        if r['redacted']:
            redacted_spans += 1
        cat = r['category']
        categories[cat] = categories.get(cat, 0) + 1

        dur_ms = max(5_000, min(300_000, int(r['end_ms']) - int(r['start_ms'])))
        app = r['app_name']
        a = apps.get(app)
        if a is None:
            a = {
                'app_name': app,
                'category': cat,
                'span_count': 0,
                'frame_spans': 0,
                'ui_spans': 0,
                'approx_ms': 0,
                'titles': set(),
            }
            apps[app] = a
        a['span_count'] += 1
        if kind == 'frame':
            a['frame_spans'] += 1
        else:
            a['ui_spans'] += 1
        a['approx_ms'] += dur_ms
        if not r['redacted'] and r['window_title']:
            a['titles'].add(r['window_title'])

    app_list = []
    for a in sorted(apps.values(), key=lambda x: (-x['span_count'], -x['approx_ms'])):
        app_list.append({
            'app_name': a['app_name'],
            'category': a['category'],
            'span_count': a['span_count'],
            'frame_spans': a['frame_spans'],
            'ui_spans': a['ui_spans'],
            'approx_active_min': round(a['approx_ms'] / 60_000, 1),
            'distinct_titles': len(a['titles']),
        })

    return {
        'ok': True,
        'date': date_str,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'total_spans': total_spans,
        'frame_spans': frame_spans,
        'ui_spans': ui_spans,
        'redacted_spans': redacted_spans,
        'categories': categories,
        'apps': app_list,
    }


def query_search(
    con: sqlite3.Connection,
    search_text: str,
    *,
    utc_from: int | None = None,
    utc_to: int | None = None,
    tz_mode: str = 'display',
    exclude_estimated: bool = False,
    only_estimated: bool = False,
    include_live: bool = False,
    with_text: bool = True,
    limit: int = 100,
    cfg: dict | None = None,
    scope: str = 'audio',
    app_name: str | None = None,
) -> dict:
    """Search utterances and/or screen spans across reeng.db (and optional live screen source lines)."""
    _validate_estimated_flags(exclude_estimated, only_estimated)
    if not search_text or not search_text.strip():
        raise ValueError('search query must not be empty')
    scope_low = (scope or 'audio').lower()
    if scope_low not in ('audio', 'screen', 'all'):
        raise ValueError(f'invalid search scope: {scope!r} (expected audio, screen, or all)')

    if scope_low == 'screen':
        return query_search_screen(
            con,
            search_text,
            app_name=app_name,
            utc_from=utc_from,
            utc_to=utc_to,
            tz_mode=tz_mode,
            with_text=with_text,
            limit=limit,
            cfg=cfg,
        )

    cfg = effective_config(cfg)
    tz, tz_label, off_min = resolve_tz(tz_mode, cfg)
    row = con.execute("SELECT value FROM settings WHERE key='reference_clock'").fetchone()
    ref_clock = row['value'] if row else 'utc'

    src = ssrc.active(cfg)
    reeng_rows = _fetch_reeng_utterances(
        con,
        utc_from=utc_from,
        utc_to=utc_to,
        exclude_estimated=exclude_estimated,
        only_estimated=only_estimated,
        search_text=search_text,
        limit=limit,
        newest=True,
        fetch_text=with_text,
        source=src,
    )
    live_rows: list[dict] = []
    if include_live and not only_estimated:
        lo = utc_from if utc_from is not None else 0
        hi = utc_to if utc_to is not None else 4_102_444_800_000
        live_rows = src.live_utterances(con, lo, hi, search_text=search_text, limit=limit, fetch_text=with_text)

    merged = sorted(reeng_rows + live_rows, key=lambda x: (x['start_ms'], x['end_ms'], x['source']))[-limit:]
    items = [_decorate_item(it, con=con, tz=tz, ref_clock=ref_clock, with_text=with_text) for it in merged]
    if scope_low == 'audio':
        return {
            'ok': True,
            'query': search_text,
            'tz': tz_mode,
            'tz_label': tz_label,
            'tz_offset_min': off_min,
            f'include_{src.utterance_label}': include_live,
            'count': len(items),
            'items': items,
        }

    for it in items:
        it['item_kind'] = 'audio'
    if only_estimated:
        scr_items: list[dict] = []
    else:
        scr_res = query_search_screen(
            con,
            search_text,
            app_name=app_name,
            utc_from=utc_from,
            utc_to=utc_to,
            tz_mode=tz_mode,
            with_text=with_text,
            limit=limit,
            cfg=cfg,
        )
        scr_items = scr_res['items']

    # Balance across audio + screen when combined results exceed limit so newest/top screen hits aren't starved
    if len(items) + len(scr_items) > limit:
        a_quota = min(len(items), max(1, limit // 2) if scr_items else limit)
        s_quota = min(len(scr_items), limit - a_quota)
        rem = limit - a_quota - s_quota
        if rem > 0:
            if len(items) > a_quota:
                add = min(rem, len(items) - a_quota)
                a_quota += add
                rem -= add
            if rem > 0 and len(scr_items) > s_quota:
                s_quota += min(rem, len(scr_items) - s_quota)
        kept = items[-a_quota:] if a_quota < len(items) else items
        kept = kept + scr_items[:s_quota]
    else:
        kept = items + scr_items

    combined = sorted(kept, key=lambda x: (x['start_ms'], x['end_ms']))
    return {
        'ok': True,
        'scope': 'all',
        'query': search_text,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        f'include_{src.utterance_label}': include_live,
        'audio_count': len(items),
        'screen_count': len(scr_items),
        'count': len(combined),
        'items': combined,
    }


def format_timeline_lines(result: dict, *, with_text: bool = True, cfg: dict | None = None) -> list[str]:
    """Format timeline/search items into human-readable lines."""
    if 'tz_offset_min' in result and result.get('tz') != 'local':
        tz: dt.tzinfo = dt.timezone(dt.timedelta(minutes=int(result['tz_offset_min'])))
    else:
        tz, _, _ = resolve_tz(result.get('tz', 'display'), cfg)
    lines = []
    for it in result.get('items', []):
        ts_str = fmt_display_ts(it['ref_ms'], tz)
        if it.get('item_kind') == 'screen' or result.get('scope') == 'screen':
            src = f"{it['device_id']}:{it['capture_kind']}"
            tags = [it['app_name'], it['category']]
            if with_text and it.get('domain'):
                tags.append(it['domain'])
            tag_str = f" [{' | '.join(tags)}]"
            if with_text and not it.get('redacted'):
                wt = it.get('window_title') or ''
                body = f"{wt} — {it.get('text', '')}".strip(' —')
            else:
                body = f"[{it['text_len']} chars]"
            lines.append(f'{ts_str}  {src:<12}{tag_str} {body}')
            continue

        src = f"{it['device_id']}:{it['channel']}"
        tags = []
        if it.get('media_id'):
            title = it.get('title')
            tags.append(f"{it['media_id']} \"{title}\"" if title else it['media_id'])
        if it.get('estimated'):
            tags.append(f"⚠️ ESTIMATED:{it.get('start_source')}")
        tag_str = f" [{' | '.join(tags)}]" if tags else ''
        body = it.get('text', '') if with_text and not it.get('redacted') else f"[{it['text_len']} chars]"
        lines.append(f'{ts_str}  {src:<11}{tag_str} {body}')
    return lines
