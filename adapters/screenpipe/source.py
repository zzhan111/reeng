"""source.py — Screenpipe as ReEng's screen source (`"screen_source": "screenpipe"` in config.json).

Screenpipe records the desktop: screen frames with OCR, UI events, and microphone/system audio it transcribes.
This adapter only reads it (its /raw_sql and /search endpoints and its recordings folder) and copies what is new
into reeng.db. Screenpipe itself is a separate program under its own license; see README.md here.

config.json keys (defaults are Screenpipe's own install layout, see client.DEFAULT_CONFIG):
    sp_url        Screenpipe /raw_sql endpoint
    sp_exe        screenpipe executable (`screenpipe auth token` gives the API token); when its folder also holds
                  ffmpeg / ffprobe, ReEng uses them unless config.json names others
    sp_data_dir   Screenpipe data folder; recordings are in its data/ subfolder
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3

from screen_source import ScreenSource

from screenpipe import client as spc

# Recording file names: '<device> (input|output)_YYYY-MM-DD_HH-MM-SS.mp4', start on WIN's clock
NAME_RE = re.compile(r'^(?P<dev>[^\\/:*?"<>|]{1,200}) \((?P<io>input|output)\)_'
                     r'(?P<y>\d{4})-(?P<mo>\d{2})-(?P<d>\d{2})_(?P<h>\d{2})-(?P<mi>\d{2})-(?P<s>\d{2})\.mp4$')


def recording_start_ms(name: str) -> tuple[int, str] | None:
    """(start on WIN's clock in ms, 'input' or 'output') of a recording file name, else None."""
    m = NAME_RE.match(name)
    if not m:
        return None
    t = dt.datetime(int(m['y']), int(m['mo']), int(m['d']), int(m['h']), int(m['mi']), int(m['s']),
                    tzinfo=dt.timezone.utc)
    return int(t.timestamp() * 1000), m['io']


class ScreenpipeSource(ScreenSource):
    name = 'screenpipe'
    utterance_adapter = 'screenpipe_win'
    utterance_id_prefix = 'sp:'
    mic_overlap_source = 'screenpipe_win:mic'
    utterance_label = 'screenpipe'
    screen_label = 'screenpipe_screen'

    def __init__(self, cfg: dict | None = None, *, raw_sql_fn=None, http_get_fn=None) -> None:
        """cfg: config.json (None: read it). raw_sql_fn / http_get_fn replace the Screenpipe API (tests)."""
        super().__init__()
        self.cfg = spc.effective_config(cfg)
        self.raw_sql_fn = raw_sql_fn
        self.http_get_fn = http_get_fn
        self.audio_dir = os.path.join(self.cfg['sp_data_dir'], 'data')
        self.pending_dir = os.path.join(self.audio_dir, 'pending-transcriptions')
        bin_dir = os.path.dirname(self.cfg['sp_exe'])
        # the real ffmpeg, not the shim; only when this install ships them (else config.json or PATH)
        ffmpeg = os.path.join(bin_dir, 'ffmpeg.screenpipe-original.exe')
        ffprobe = os.path.join(bin_dir, 'ffprobe.exe')
        self.ffmpeg = ffmpeg if os.path.isfile(ffmpeg) else None
        self.ffprobe = ffprobe if os.path.isfile(ffprobe) else None

    def mic_recordings(self, win_from_ms: int, win_to_ms: int) -> list[tuple[int, str]]:
        try:
            names = os.listdir(self.audio_dir)
        except OSError:
            return []
        out = []
        for name in names:
            st = recording_start_ms(name)
            if st and st[1] == 'input' and win_from_ms <= st[0] <= win_to_ms:
                out.append((st[0], os.path.join(self.audio_dir, name)))
        return sorted(out)

    def sync(self, con: sqlite3.Connection) -> dict:
        """Transcripts, then screen frames and UI events. A stream that fails reports its error; the other runs."""
        from screenpipe import screen_sync, transcript_sync
        out = {}
        for key, fn in (
            ('transcripts', lambda: transcript_sync.sync(con, raw_sql_fn=self.raw_sql_fn, cfg=self.cfg)),
            ('screen', lambda: screen_sync.sync(
                con, raw_sql_fn=self.raw_sql_fn, http_get_fn=self.http_get_fn, cfg=self.cfg)),
        ):
            try:
                out[key] = fn()
            except Exception as e:  # noqa: BLE001  # Screenpipe down, database busy: next round retries
                if con.in_transaction:
                    con.rollback()
                out[key] = {'ok': False, 'error': str(e)[:300]}
        return out

    def live_utterances(self, con, utc_from, utc_to, *, search_text=None, limit=10_000, fetch_text=True):
        rows = spc.fetch_utterances(
            con, utc_from, utc_to, cfg=self.cfg, search_text=search_text, limit=limit, fetch_text=fetch_text,
            raw_sql_fn=self.raw_sql_fn,
        )
        return spc.drop_synced(con, rows)

    def backfill_snapshot_paths(self, con, *, apps, limit):
        from screenpipe import snapshots
        return snapshots.backfill_snapshot_paths(con, raw_sql_fn=self.raw_sql_fn, cfg=self.cfg, apps=apps,
                                                 limit=limit)


def load(cfg: dict) -> ScreenpipeSource:
    return ScreenpipeSource(cfg)
