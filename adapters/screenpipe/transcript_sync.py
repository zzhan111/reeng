"""transcript_sync.py — incremental Screenpipe → reeng.db l0_utterances sync.

Screenpipe stays read-only (queried through its /raw_sql endpoint); only reeng.db is written.
Every Screenpipe transcription becomes one l0_utterances row with utterance_id 'sp:<id>' (the same id the
live query uses, so the query layer can drop live duplicates), source_adapter 'screenpipe_win', device 'win',
times converted from WIN's clock to UTC with clock_observations.

One round:
  1. fetch (no database lock held): every transcription with id above the watermark (settings.sp_sync_max_id),
     paged by id (Screenpipe gives late re-transcriptions of old audio new ids, so the watermark catches them),
     then the last `reconcile_days` of earlier rows again (all of them with full=True), and Screenpipe's
     oldest remaining transcription time (its retention horizon).
  2. apply, in one short write transaction: insert/update rows; delete rows Screenpipe no longer has (chunk merges
     and re-transcriptions delete and re-insert rows), but never rows older than Screenpipe's retention horizon:
     reeng.db keeps history Screenpipe has pruned. If another round moved the watermark meanwhile, this round
     applies nothing.
What counts as a change is judged on Screenpipe's own fields (text, speaker, chunk time, offset, length):
  updated        Screenpipe changed the line                         -> changed window
  retimed        only the WIN clock correction moved it, by >= 1 s    -> changed window
  retimed_minor  would move by < 1 s (clock measurement jitter)      -> not applied, not a change
                 (the stored time stays, so shifts that add up to >= 1 s become 'retimed' later)
  ref_updated    only audio_ref changed (chunk file renamed/merged)   -> applied, not a change
A round with changes is recorded as one ingest_batches row; manifest_json carries the counts and the changed UTC
windows (for later L1 re-segmentation).
"""
from __future__ import annotations

import json
import ntpath
import sqlite3
import time
import uuid

import reeng_fts as rfts
import reeng_query as rq

from screenpipe import client as spc

SOURCE = 'screenpipe_win'
DEVICE = 'win'
WM_KEY = 'sp_sync_max_id'
LAST_KEY = 'sp_sync_last_json'
PAGE = 2000
RECONCILE_DAYS = 3
DELETE_MARGIN_MS = 10 * 60_000      # keep clear of window/horizon edges (clock offset, chunk length)
WINDOW_GAP_MS = 5 * 60_000          # changed windows closer than this are merged
RETIME_MIN_MS = 1000                # a clock-only shift below this is measurement jitter, not a change

_COLS = ('SELECT t.id id, t.audio_chunk_id cid, t.timestamp ts, t.start_time s, t.end_time e, '
         't.is_input_device inp, t.speaker_id spk, t.transcription tx, c.file_path fp '
         'FROM audio_transcriptions t LEFT JOIN audio_chunks c ON c.id = t.audio_chunk_id ')


def _now_ms() -> int:
    return int(time.time() * 1000)


def _setting(con: sqlite3.Connection, key: str, default=None):
    row = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row[0] if row else default


def _set_setting(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (key, value))


def normalize(row: dict, win_obs: list) -> dict | None:
    """One Screenpipe transcription row -> l0_utterances values (None when it has no text)."""
    text_raw = row.get('tx') or ''
    text_clean = text_raw.strip()
    if not text_clean:
        return None
    chunk_win_ms = rq.parse_iso_ms(row['ts'])
    s_ms = int(round((row.get('s') or 0) * 1000))
    e_val = row.get('e')
    e_ms = max(s_ms, int(round((e_val if e_val is not None else (row.get('s') or 0)) * 1000)))
    start_ms, off_ms = rq.win_to_utc_ms(win_obs, chunk_win_ms + s_ms)
    spk = row.get('spk')
    return {
        'utterance_id': f"sp:{row['id']}",
        'channel': 'mic' if row.get('inp') else 'sys',
        'start_ms': start_ms,
        'end_ms': start_ms + (e_ms - s_ms),
        'text_raw': text_raw,
        'text_clean': text_clean,
        'raw_speaker_id': f'sp:{spk}' if spk is not None else None,
        'audio_ref_json': json.dumps({
            'kind': 'screenpipe_chunk',
            'chunk_id': row.get('cid'),
            'chunk_name': ntpath.basename(row['fp']) if row.get('fp') else None,
            'offset_ms': s_ms,
            'dur_ms': e_ms - s_ms,
            'win_chunk_ts': row['ts'],
            'win_offset_ms': off_ms,
        }, ensure_ascii=False, sort_keys=True),
    }


def _native(channel, text_clean, raw_speaker_id, audio_ref_json) -> tuple:
    """What Screenpipe itself says about a line, independent of WIN clock corrections."""
    try:
        ref = json.loads(audio_ref_json or '{}')
    except ValueError:
        ref = {}
    return (channel, text_clean, raw_speaker_id, ref.get('win_chunk_ts'), ref.get('offset_ms'), ref.get('dur_ms'))


class _Round:
    def __init__(self, con: sqlite3.Connection, win_obs: list):
        self.con = con
        self.win_obs = win_obs
        self.batch_id: str | None = None
        self.stats = {'inserted': 0, 'updated': 0, 'retimed': 0, 'retimed_minor': 0, 'ref_updated': 0,
                      'deleted': 0, 'kept_past_horizon': 0, 'unchanged': 0, 'skipped_empty': 0}
        self.windows: list[list[int]] = []

    def _batch(self) -> str:
        if self.batch_id is None:
            self.batch_id = 'spb_' + uuid.uuid4().hex[:16]
            self.con.execute(
                'INSERT INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, status) '
                "VALUES (?, ?, ?, ?, 'staged')", (self.batch_id, SOURCE, DEVICE, _now_ms()))
        return self.batch_id

    def _touch(self, a: int, b: int) -> None:
        self._batch()
        self.windows.append([a, max(a, b)])

    def upsert(self, row: dict) -> None:
        uid = f"sp:{row['id']}"
        new = normalize(row, self.win_obs)
        old = self.con.execute(
            'SELECT channel, start_ms, end_ms, text_clean, raw_speaker_id, audio_ref_json FROM l0_utterances '
            'WHERE utterance_id=?', (uid,)).fetchone()
        if new is None:
            self.stats['skipped_empty'] += 1
            if old is not None:
                self.delete(uid, old['start_ms'], old['end_ms'])
            return
        now = _now_ms()
        if old is None:
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, '
                'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, audio_ref_json, '
                'updated_at_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (uid, SOURCE, DEVICE, self._batch(), new['channel'], new['start_ms'], new['end_ms'], 'exact',
                 new['text_raw'], new['text_clean'], new['raw_speaker_id'], new['audio_ref_json'], now))
            rfts.upsert_utterance_fts(self.con, uid, new['text_clean'])
            self.stats['inserted'] += 1
            self._touch(new['start_ms'], new['end_ms'])
            return
        native_old = _native(old['channel'], old['text_clean'], old['raw_speaker_id'], old['audio_ref_json'])
        native_new = _native(new['channel'], new['text_clean'], new['raw_speaker_id'], new['audio_ref_json'])
        if native_old != native_new:
            self.con.execute(
                'UPDATE l0_utterances SET ingest_batch_id=?, channel=?, start_ms=?, end_ms=?, text_raw=?, '
                'text_clean=?, raw_speaker_id=?, audio_ref_json=?, updated_at_ms=? WHERE utterance_id=?',
                (self._batch(), new['channel'], new['start_ms'], new['end_ms'], new['text_raw'], new['text_clean'],
                 new['raw_speaker_id'], new['audio_ref_json'], now, uid))
            rfts.upsert_utterance_fts(self.con, uid, new['text_clean'])
            self.stats['updated'] += 1
            self._touch(min(old['start_ms'], new['start_ms']), max(old['end_ms'], new['end_ms']))
        elif abs(new['start_ms'] - old['start_ms']) >= RETIME_MIN_MS:
            self.con.execute('UPDATE l0_utterances SET ingest_batch_id=?, start_ms=?, end_ms=?, audio_ref_json=?, '
                             'updated_at_ms=? WHERE utterance_id=?',
                             (self._batch(), new['start_ms'], new['end_ms'], new['audio_ref_json'], now, uid))
            self.stats['retimed'] += 1
            self._touch(min(old['start_ms'], new['start_ms']), max(old['end_ms'], new['end_ms']))
        else:
            ref_json = new['audio_ref_json']
            if old['start_ms'] != new['start_ms']:
                # jitter: the stored time, and the clock offset it was computed with, stay as they are, so drift
                # that adds up to RETIME_MIN_MS is still caught; the chunk fields below still follow Screenpipe
                self.stats['retimed_minor'] += 1
                ref = json.loads(ref_json)
                ref['win_offset_ms'] = json.loads(old['audio_ref_json'] or '{}').get('win_offset_ms')
                ref_json = json.dumps(ref, ensure_ascii=False, sort_keys=True)
            if ref_json != old['audio_ref_json']:
                self.con.execute('UPDATE l0_utterances SET audio_ref_json=?, updated_at_ms=? WHERE utterance_id=?',
                                 (ref_json, now, uid))
                self.stats['ref_updated'] += 1
            elif old['start_ms'] == new['start_ms']:
                self.stats['unchanged'] += 1

    def delete(self, uid: str, start_ms: int, end_ms: int) -> None:
        rfts.delete_utterance_fts(self.con, uid)
        self.con.execute('DELETE FROM l0_utterances WHERE utterance_id=?', (uid,))
        self.stats['deleted'] += 1
        self._touch(start_ms, end_ms)

    def merged_windows(self) -> list[list[int]]:
        out: list[list[int]] = []
        for a, b in sorted(self.windows):
            if out and a <= out[-1][1] + WINDOW_GAP_MS:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        return out


def _iso_utc(ms: int) -> str:
    return rq.fmt_iso_tz(ms, rq.dt.timezone.utc)


def _fetch_paged(raw_sql_fn, where: str, page: int) -> list[dict]:
    """All rows matching `where` (which must accept 't.id > N AND ...'), paged by id."""
    out: list[dict] = []
    last = 0
    while True:
        rows = raw_sql_fn(f'{_COLS}WHERE t.id > {last} AND {where} ORDER BY t.id LIMIT {int(page)}')
        out.extend(rows)
        if rows:
            last = int(rows[-1]['id'])
        if len(rows) < page:
            return out


def _default_raw_sql(cfg: dict | None):
    cfg = spc.effective_config(cfg)
    token = spc.auth_token(cfg)          # once per round, not once per page
    return lambda q: spc.raw_sql(q, cfg, token=token)


def sync(con: sqlite3.Connection, *, raw_sql_fn=None, cfg: dict | None = None, full: bool = False,
         reconcile_days: float = RECONCILE_DAYS, page: int = PAGE) -> dict:
    """Run one sync round against Screenpipe. Returns the round summary (also kept in settings.sp_sync_last_json)."""
    if con.in_transaction:
        raise RuntimeError('sync() needs a connection with no open transaction (it holds no lock while fetching)')
    rfts.ensure_fts_schema(con)
    if raw_sql_fn is None:
        raw_sql_fn = _default_raw_sql(cfg)
    t0 = _now_ms()
    wm0 = int(_setting(con, WM_KEY, '0'))
    last0 = _setting(con, LAST_KEY)                  # changes on every committed round, even with no new ids
    cutoff_utc = None if full else t0 - int(reconcile_days * 86_400_000)

    # 1. fetch everything first, with no transaction open on reeng.db
    new_rows = _fetch_paged(raw_sql_fn, f't.id > {wm0}', page)
    old_rows: list[dict] = []
    if wm0 > 0:
        time_where = '' if cutoff_utc is None else \
            f" AND datetime(t.timestamp) >= datetime('{_iso_utc(cutoff_utc - DELETE_MARGIN_MS)}')"
        old_rows = _fetch_paged(raw_sql_fn, f't.id <= {wm0}{time_where}', page)
    horizon_win = None
    if wm0 > 0:
        h = raw_sql_fn('SELECT MIN(datetime(timestamp)) h FROM audio_transcriptions')
        horizon_win = rq.parse_iso_ms(h[0]['h']) if h and h[0].get('h') else None

    # 2. apply in one short write transaction
    con.execute('BEGIN IMMEDIATE')
    try:
        win_obs = rq._ro_device_offsets(con, DEVICE)
        rnd = _Round(con, win_obs)
        if int(_setting(con, WM_KEY, '0')) != wm0 or _setting(con, LAST_KEY) != last0:
            con.rollback()
            return {'ok': True, 'skipped': 'another sync round ran meanwhile', 'full': full, 'max_id': wm0,
                    'prev_max_id': wm0, **rnd.stats, 'batch_id': None, 'changed_windows': 0,
                    'took_ms': _now_ms() - t0, 'at_ms': t0}
        wm = wm0
        for r in new_rows:
            rnd.upsert(r)
            wm = max(wm, int(r['id']))
        seen = {f"sp:{r['id']}" for r in old_rows}
        for r in old_rows:
            rnd.upsert(r)
        if wm0 > 0:
            # never delete what Screenpipe pruned under its own retention: reeng.db keeps that history
            horizon_utc = rq.win_to_utc_ms(win_obs, horizon_win)[0] if horizon_win is not None else None
            sql = ('SELECT utterance_id, start_ms, end_ms FROM l0_utterances WHERE source_adapter=? '
                   'AND CAST(substr(utterance_id, 4) AS INTEGER) <= ?')
            params: list = [SOURCE, wm0]
            if cutoff_utc is not None:
                sql += ' AND start_ms >= ?'
                params.append(cutoff_utc + DELETE_MARGIN_MS)
            for r in con.execute(sql, params).fetchall():
                if r['utterance_id'] in seen:
                    continue
                if horizon_utc is None or r['start_ms'] < horizon_utc + DELETE_MARGIN_MS:
                    rnd.stats['kept_past_horizon'] += 1
                else:
                    rnd.delete(r['utterance_id'], r['start_ms'], r['end_ms'])

        windows = rnd.merged_windows()
        summary = {
            'ok': True, 'full': full, 'max_id': wm, 'prev_max_id': wm0, **rnd.stats,
            'batch_id': rnd.batch_id, 'changed_windows': len(windows), 'took_ms': _now_ms() - t0, 'at_ms': t0,
        }
        if rnd.batch_id:
            con.execute(
                "UPDATE ingest_batches SET status='ready', range_start_ms=?, range_end_ms=?, clock_offset_ms=?, "
                'manifest_json=? WHERE batch_id=?',
                (windows[0][0] if windows else None, windows[-1][1] if windows else None,
                 rq._nearest_offset(win_obs, t0)[0], json.dumps({**summary, 'windows': windows}), rnd.batch_id))
        _set_setting(con, WM_KEY, str(wm))
        _set_setting(con, LAST_KEY, json.dumps(summary))
        con.commit()
        return summary
    except BaseException:
        con.rollback()
        raise
