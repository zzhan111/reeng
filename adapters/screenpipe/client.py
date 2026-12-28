"""client.py — read-only access to a local Screenpipe (its /raw_sql endpoint and CLI auth token).

Screenpipe is never written to. Its timestamps are on WIN's clock; `live_utterances` corrects them to UTC with
reeng.db's `clock_observations`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import subprocess
import urllib.request

import reeng_query as rq

SP_MAX_LIMIT = 10_000   # Screenpipe /raw_sql rejects larger LIMITs

# config.json keys this adapter reads; the defaults are Screenpipe's own (program on PATH, data in ~/.screenpipe)
DEFAULT_CONFIG = {
    'sp_url': 'http://127.0.0.1:3030/raw_sql',
    'sp_exe': 'screenpipe',
    'sp_data_dir': os.path.join(os.path.expanduser('~'), '.screenpipe'),
}


def effective_config(cfg: dict | None) -> dict:
    """Query defaults, then this adapter's defaults, then cfg (or config.json when cfg is None)."""
    return {**rq.DEFAULT_QUERY_CONFIG, **DEFAULT_CONFIG, **(cfg or rq.load_ro_config())}


def auth_token(cfg: dict) -> str:
    nowin = {'creationflags': 0x08000000} if os.name == 'nt' else {}
    res = subprocess.run(
        [cfg['sp_exe'], 'auth', 'token'],
        capture_output=True,
        text=True,
        **nowin,
        env={**os.environ, 'SCREENPIPE_DATA_DIR': cfg['sp_data_dir']},
        timeout=20,
    )
    if res.returncode != 0:
        raise RuntimeError('screenpipe auth token failed: ' + (res.stderr or res.stdout).strip()[:200])
    lines = res.stdout.strip().splitlines()
    if not lines:
        raise RuntimeError('screenpipe auth token returned empty output')
    return lines[-1]


def raw_sql(query: str, cfg: dict, token: str | None = None) -> list[dict]:
    token = token or auth_token(cfg)
    req = urllib.request.Request(
        cfg['sp_url'],
        data=json.dumps({'query': query}).encode('utf-8'),
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def _escape_sql_like(text: str) -> str:
    return text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_').replace("'", "''")


def fetch_utterances(
    con: sqlite3.Connection,
    utc_from: int,
    utc_to: int,
    *,
    cfg: dict | None = None,
    search_text: str | None = None,
    limit: int = 10000,
    fetch_text: bool = True,
    raw_sql_fn=None,
) -> list[dict]:
    """Query Screenpipe /raw_sql and normalize WIN timestamps to UTC using clock_observations.

    Rows up to the sync watermark are already in l0_utterances and are not fetched again.
    """
    row = con.execute("SELECT value FROM settings WHERE key='sp_sync_max_id'").fetchone()
    min_id = int(row[0]) if row else 0
    cfg = effective_config(cfg)
    win_obs = rq._ro_device_offsets(con, 'win')
    if win_obs:
        offsets = [x[1] for x in win_obs]
        min_off, max_off = min(offsets), max(offsets)
    else:
        min_off, max_off = 0, 0
    # Pad lower bound by 120s so chunks starting before utc_from whose utterances land >= utc_from are included.
    bound_a = dt.datetime.fromtimestamp((utc_from + min_off - 120_000) / 1000, dt.timezone.utc).isoformat(
        timespec='seconds'
    )
    bound_b = dt.datetime.fromtimestamp((utc_to + max_off + 5_000) / 1000, dt.timezone.utc).isoformat(
        timespec='seconds'
    )
    where = [f"datetime(t.timestamp) >= datetime('{bound_a}')", f"datetime(t.timestamp) < datetime('{bound_b}')"]
    if min_id:
        where.append(f't.id > {min_id}')
    if search_text:
        pat = _escape_sql_like(search_text)
        where.append(f"lower(t.transcription) LIKE lower('%{pat}%') ESCAPE '\\'")
    tx_col = 't.transcription tx, ' if fetch_text else 'length(t.transcription) tx_len, '
    q = (
        f'SELECT t.id id, t.timestamp ts, t.start_time s, t.end_time e, t.is_input_device inp, {tx_col}'
        't.speaker_id spk '
        'FROM audio_transcriptions t '
        f'WHERE {" AND ".join(where)} '
        f'ORDER BY datetime(t.timestamp), t.offset_index LIMIT {min(int(limit), SP_MAX_LIMIT)}'
    )
    runner = raw_sql_fn or (lambda sql: raw_sql(sql, cfg))
    rows = runner(q)
    out = []
    for r in rows:
        ts_str = r['ts']
        chunk_win_ms = rq.parse_iso_ms(ts_str)
        s_ms = int(round((r.get('s') or 0) * 1000))
        e_val = r.get('e')
        e_ms = int(round((e_val if e_val is not None else (r.get('s') or 0)) * 1000))
        start_ms, off_ms = rq.win_to_utc_ms(win_obs, chunk_win_ms + s_ms)
        end_ms = chunk_win_ms + max(s_ms, e_ms) - off_ms
        if start_ms < utc_from or start_ms >= utc_to:
            continue
        tx = r.get('tx') or ''
        tx_len = r.get('tx_len') if not fetch_text else len(tx)
        channel = 'mic' if r.get('inp') else 'sys'
        out.append({
            'source': 'screenpipe',
            'utterance_id': f"sp:{r['id']}" if r.get('id') is not None else None,
            'device_id': 'win',
            'channel': channel,
            'start_ms': start_ms,
            'end_ms': end_ms,
            'media_id': None,
            'title': None,
            'start_source': 'screenpipe_win',
            'estimated': False,
            'ts_precision': 'exact',
            'clock_offset_ms': off_ms,
            'text': tx,
            'text_len': int(tx_len or 0),
        })
    return out


def drop_synced(con: sqlite3.Connection, sp_rows: list[dict]) -> list[dict]:
    """Drop live Screenpipe rows already copied into l0_utterances (same 'sp:<id>' utterance_id)."""
    ids = [it['utterance_id'] for it in sp_rows if it.get('utterance_id')]
    synced: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        synced.update(
            r[0] for r in con.execute(
                f'SELECT utterance_id FROM l0_utterances WHERE utterance_id IN ({",".join("?" * len(chunk))})', chunk
            )
        )
    return [it for it in sp_rows if it.get('utterance_id') not in synced] if synced else sp_rows
