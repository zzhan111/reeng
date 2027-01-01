"""reeng_ingest.py — person-centric capture hub on WIN (unified UTC timeline in reeng.db).

One unified timeline in <REENG_DATA>/reeng.db. A screen source (screen_source.py; none by default) adds what an
always-on desktop recorder captured; the recorder's own data is only read, never written.

    devices + clock_observations   every device's clock offset to UTC over time (the reference clock)
    ingest_batches                 one row per received recording (cf_inbox, slack drop, etc.)
    media                          the stored original, with its start in device time and in UTC
    l0_utterances                  transcribed segments, in UTC (schema from l1-runtime-storage-multidevice-spec)
    media_overlaps                 where a recording overlaps WIN's own microphone, and the measured lag

Commands
    python reeng_ingest.py file <path> [--ref <ref>] [--upload-ms N] [--title T] [--meta JSON]
                                           ingest one file; prints RESULT {...} with the reply text
    python reeng_ingest.py retime <ref> <start>
                                           move an ingested recording and its utterances to a given start time
    python reeng_ingest.py seen <ref> ... which source refs are already ingested
    python reeng_ingest.py clock          measure WIN's offset to internet time (SNTP) and record it
    python reeng_ingest.py backfill-pcm   compute pcm_sha256 for existing media rows missing it
    python reeng_ingest.py source-sync    one sync round of the screen source (config.json screen_source)
    python reeng_ingest.py diarize-win [--days N] [--max-chunks N] [--force] [--no-watermark]
                                           match WIN screen-source utterances against known CAM++ voiceprints (CPU-only)
    python reeng_ingest.py diarize-win-cluster [--date YYYY-MM-DD ...] [--days N] [--dry-run]
                                           group a day's still-unknown WIN utterances into spk:wincl:<n> speakers
    python reeng_ingest.py timeline <from_iso> <to_iso> [--tz display|utc|local] [--no-text]
                                           [--exclude-estimated | --only-estimated] [--no-live] [--json]
                                           fused view: reeng.db lines + the screen source's not yet synced ones
    python reeng_ingest.py query <days|day|timeline|search|media> ... [--json]
                                           strictly read-only (?mode=ro) JSON/CLI query interface
    python reeng_ingest.py status         counts only

Times in the database are UTC milliseconds (best estimate). Raw device times are kept next to them,
so the reference clock (settings.reference_clock) is a read-time choice and can change without rewrites.
"""
import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.request
import uuid
import wave

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
# core/ and adapters/ in the repo; once deployed, this directory and its adapters/
for _p in (
    _HERE, os.path.join(_HERE, '..'), os.path.join(_HERE, 'adapters'), os.path.join(_HERE, '..', '..', 'adapters'),
):
    if os.path.isdir(_p) and os.path.abspath(_p) not in sys.path:
        sys.path.insert(0, os.path.abspath(_p))

import reeng_diarize as rdi
import reeng_fts as rfts
import reeng_ocr as rocr
import reeng_query as rq
import reeng_screen as rss
import screen_source as ssrc
from edge_sensors import edge_sensors as edge_sns
from hyprland_sensor import hyprland_sensor as hypr_sns
from scout_import import scout_import as scout_imp
from semantic import collaboration as sem_collab
from semantic import digital_twin as sem_twin
from semantic import l3_engine as sem_l3
from semantic import people_sync as sem_people
from semantic import recompute as sem_recompute
from semantic import schema as sem_schema
from semantic import semantic_db as sem_db
from semantic import semantic_query as sem_query
from semantic import speaker_claim as sem_claim
from semantic import worker as sem_worker
from vault import sovereign_vault as svault

ROOT = rq.resolve_data_root()
DB_PATH = rq.resolve_db_path(ROOT)
MEDIA_DIR = os.path.join(ROOT, 'media')
INBOX_DIR = os.path.join(ROOT, 'inbox')
LOG_PATH = os.path.join(ROOT, 'logs', 'ingest.log')
CONFIG_PATH = os.path.join(ROOT, 'config.json')

# ffmpeg / ffprobe: these when set, else config.json 'ffmpeg' / 'ffprobe', else the screen source's, else PATH
FFMPEG = None
FFPROBE = None
ASR_URL = 'http://127.0.0.1:8090/v1/audio/transcriptions'
# no console window per ffmpeg call when run in the background (pythonw from Task Scheduler)
NOWIN = {'creationflags': 0x08000000} if os.name == 'nt' else {}
SR = 16000

DEFAULT_CONFIG = {
    'reference_clock': 'utc',                   # 'utc' or a device_id ('win', 'iphone')
    'ntp_servers': ['time.apple.com', 'time.windows.com'],
    'iphone_assumed_offset_ms': 0,              # iPhone follows Apple time; refined by overlaps
    'iphone_assumed_uncertainty_ms': 2000,
    'iphone_max_plausible_offset_ms': 10000,  # an iPhone on Apple time is never further off than this
    'overlap_min_speech_s': 15,
    'export_search_back_ms': 6 * 3600 * 1000,   # shared memos: look this far back in WIN's mic for the recording
    'display_utc_offset_min': 480,             # the person's own time for replies (Slack shows China time)
    'display_tz_label': '北京时间',
}

# ---------------------------------------------------------------- basics

def now_ms():
    return int(time.time() * 1000)


def iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat(timespec='milliseconds')


def _queue_scenes(con, reason, *spans):
    """Queue L1 for each local day the (start_ms, end_ms) spans touch; the tick itself only covers the latest days."""
    off = int(config(create=False)['display_utc_offset_min']) * 60_000
    days = {d for s, e in spans for d in range((s + off) // 86_400_000, (e + off) // 86_400_000 + 1)}
    for d in sorted(days):
        date = (dt.date(1970, 1, 1) + dt.timedelta(days=d)).isoformat()
        sem_db.enqueue_job(con, job_type='l1_window', target_key=date, priority=15, payload={'reason': reason})


def _win_cluster_dates(dates: list[str] | None, days: int | None) -> list[str]:
    """Explicit dates, else the last N full display-tz days (default 1 = yesterday)."""
    if dates:
        return list(dates)
    off = int(config(create=False).get('display_utc_offset_min', 480))
    today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=off)).date()
    return [(today - dt.timedelta(days=i)).isoformat() for i in range(int(days or 1), 0, -1)]


def run_win_cluster_day(con, date_str: str, **kw) -> dict:
    """Run `rdi.cluster_win_unknowns` over one display-tz calendar day."""
    off = int(config(create=False).get('display_utc_offset_min', 480))
    d0 = dt.datetime.fromisoformat(date_str).replace(tzinfo=dt.timezone(dt.timedelta(minutes=off)))
    s_ms = int(d0.timestamp() * 1000)
    res = rdi.cluster_win_unknowns(
        con, since_ms=s_ms, until_ms=s_ms + 86_400_000, source=screen_source(), decode_fn=decode, **kw,
    )
    if int(res.get('applied') or 0) > 0:
        # L1 of that day still shows the old labels; recent-days scheduling may not cover it
        sem_db.enqueue_job(con, job_type='l1_window', target_key=date_str, priority=15,
                           payload={'reason': 'win_cluster'})
        con.commit()
        res['l1_enqueued'] = True
    return {'date': date_str, **res}


def log(msg):
    line = f'{iso(now_ms())} {msg}'
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass


def config(create=True):
    c = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, encoding='utf-8') as f:
            c.update(json.load(f))
    except FileNotFoundError:
        if create:
            with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
                json.dump(c, f, indent=2)
    return c


def screen_source():
    """The screen source config.json selects (screen_source.use() replaces it)."""
    return ssrc.active(config(create=False))


SOURCE_SYNC_KEY = 'screen_source_last_json'


def source_sync(con):
    """One sync round of the screen source. The summary is kept in settings, where `status` shows it."""
    src = screen_source()
    res = {'source': src.name, 'at_ms': now_ms(), **src.sync(con)}
    con.execute('INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (SOURCE_SYNC_KEY, json.dumps(res, ensure_ascii=False)))
    con.commit()
    return res


def _tool(name):
    """Path of ffmpeg or ffprobe (see FFMPEG)."""
    return config(create=False).get(name) or getattr(screen_source(), name) or shutil.which(name) or name


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def sha256_pcm(samples):
    """SHA-256 hex digest over decoded 16kHz mono float32 little-endian PCM."""
    arr = np.ascontiguousarray(samples, dtype='<f4')
    return hashlib.sha256(arr.tobytes()).hexdigest()


# ---------------------------------------------------------------- database

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices (
  device_id   TEXT PRIMARY KEY,
  label       TEXT NOT NULL,
  kind        TEXT NOT NULL,             -- 'desktop' | 'phone' | 'watch' | 'laptop' | 'tablet'
  created_at_ms INTEGER NOT NULL
);
-- offset_ms = device clock - UTC at at_utc_ms. Positive = device runs fast.
CREATE TABLE IF NOT EXISTS clock_observations (
  obs_id         INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id      TEXT NOT NULL REFERENCES devices(device_id),
  at_utc_ms      INTEGER NOT NULL,
  offset_ms      INTEGER NOT NULL,
  uncertainty_ms INTEGER NOT NULL,
  method         TEXT NOT NULL,          -- 'sntp:<server>' | 'xcorr:win_mic' | 'assumed'
  detail_json    TEXT
);
CREATE INDEX IF NOT EXISTS idx_clock ON clock_observations(device_id, at_utc_ms);
CREATE TABLE IF NOT EXISTS ingest_batches (
  batch_id         TEXT PRIMARY KEY,
  source_adapter   TEXT NOT NULL,
  device_id        TEXT NOT NULL,
  ingested_at_ms   INTEGER NOT NULL,
  range_start_ms   INTEGER,
  range_end_ms     INTEGER,
  clock_offset_ms  INTEGER NOT NULL DEFAULT 0,
  status           TEXT NOT NULL DEFAULT 'ready',
  manifest_json    TEXT,
  source_ref       TEXT UNIQUE,          -- e.g. 'cf:<id>' | 'slack:<file_id>'
  error            TEXT
);
CREATE TABLE IF NOT EXISTS media (
  media_id          TEXT PRIMARY KEY,
  batch_id          TEXT NOT NULL REFERENCES ingest_batches(batch_id),
  device_id         TEXT NOT NULL,
  path              TEXT NOT NULL,
  sha256            TEXT NOT NULL UNIQUE,
  pcm_sha256        TEXT,
  bytes             INTEGER NOT NULL,
  duration_ms       INTEGER NOT NULL,
  title             TEXT,
  device_start_ms   INTEGER,             -- start in the device's own clock, as recorded
  start_source      TEXT NOT NULL,       -- 'm4a:creation_time' | 'audio_match:win_mic' | 'user_hint' | ...
  start_ms          INTEGER NOT NULL,    -- best-estimate UTC
  start_uncertainty_ms INTEGER NOT NULL,
  updated_at_ms     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_time ON media(start_ms);
CREATE TABLE IF NOT EXISTS l0_utterances (
  utterance_id        TEXT PRIMARY KEY,
  source_adapter      TEXT NOT NULL,
  device_id           TEXT NOT NULL,
  ingest_batch_id     TEXT REFERENCES ingest_batches(batch_id),
  channel             TEXT NOT NULL CHECK (channel IN ('mic', 'sys', 'mixed', 'imported')),
  start_ms            INTEGER NOT NULL,
  end_ms              INTEGER NOT NULL,
  ts_precision        TEXT NOT NULL CHECK (ts_precision IN ('exact', 'chunk_approx')),
  text_raw            TEXT NOT NULL,
  text_clean          TEXT NOT NULL,
  raw_speaker_id      TEXT,
  speaker_ref         TEXT NOT NULL DEFAULT 'spk:unknown',
  speaker_confidence  REAL,
  speaker_provisional INTEGER NOT NULL DEFAULT 0,
  lang                TEXT,
  emotion             TEXT,
  audio_events_json   TEXT NOT NULL DEFAULT '[]',
  tag_window_start_ms INTEGER,
  tag_window_end_ms   INTEGER,
  audio_ref_json      TEXT,
  audio_available     INTEGER NOT NULL DEFAULT 1,
  updated_at_ms       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_l0_time ON l0_utterances(start_ms, end_ms);
CREATE INDEX IF NOT EXISTS idx_l0_device_time ON l0_utterances(device_id, start_ms);
CREATE TABLE IF NOT EXISTS media_overlaps (
  media_id        TEXT NOT NULL REFERENCES media(media_id),
  other_source    TEXT NOT NULL,         -- the screen source's mic_overlap_source
  overlap_start_ms INTEGER NOT NULL,     -- UTC
  overlap_end_ms   INTEGER NOT NULL,
  lag_ms          INTEGER NOT NULL,      -- WIN clock - device clock for the same sound
  score           REAL NOT NULL,
  detail_json     TEXT,
  PRIMARY KEY (media_id, other_source)
);
"""


def ensure_schema(con):
    con.executescript(SCHEMA)
    cols = {r['name'] for r in con.execute('PRAGMA table_info(media)')}
    if 'pcm_sha256' not in cols:
        con.execute('ALTER TABLE media ADD COLUMN pcm_sha256 TEXT')
    con.execute('CREATE INDEX IF NOT EXISTS idx_media_pcm_sha ON media(pcm_sha256)')
    rfts.ensure_fts_schema(con)
    rdi.ensure_voiceprint_schema(con)
    sem_schema.ensure_semantic_schema(con)
    scout_imp.ensure_scout_schema(con)


def db():
    if not os.path.exists(DB_PATH) and not rq.data_root_configured() and \
            os.path.dirname(os.path.abspath(DB_PATH)) == os.path.abspath(rq.DEFAULT_DATA_ROOT):
        # Never start an empty database in the fallback directory: on an existing deployment that means
        # REENG_DATA was forgotten, and carrying on would hide all of its data.
        raise FileNotFoundError(
            f'ReEng database not found: {DB_PATH}. REENG_DATA is not set; set it to the data directory '
            '(a new, empty directory starts a new database there).'
        )
    os.makedirs(ROOT, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout = 5000')
    con.execute('PRAGMA foreign_keys = ON')
    ensure_schema(con)
    t = now_ms()
    con.execute("INSERT OR IGNORE INTO devices VALUES ('win', 'WIN', 'desktop', ?)", (t,))
    con.execute("INSERT OR IGNORE INTO devices VALUES ('iphone', 'iPhone', 'phone', ?)", (t,))
    con.execute("INSERT OR IGNORE INTO settings VALUES ('reference_clock', ?)", (config()['reference_clock'],))
    con.commit()
    return con


# ---------------------------------------------------------------- clocks

def sntp_offset_ms(server, timeout=3.0):
    """Local clock minus server time, in ms, and the round trip. Plain SNTP v4 client."""
    pkt = b'\x23' + 47 * b'\0'
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        t1 = time.time()
        s.sendto(pkt, (server, 123))
        data, _ = s.recvfrom(512)
        t4 = time.time()
    finally:
        s.close()
    if len(data) < 48:
        raise ValueError('short NTP reply')
    def ts(off):
        sec, frac = struct.unpack('!II', data[off:off + 8])
        return sec - 2208988800 + frac / 2 ** 32
    t2, t3 = ts(32), ts(40)
    server_minus_local = ((t2 - t1) + (t3 - t4)) / 2
    rtt = (t4 - t1) - (t3 - t2)
    return int(round(-server_minus_local * 1000)), int(round(rtt * 1000))


def measure_win_clock(con):
    """Record WIN's offset to UTC (several SNTP samples, keep the smallest round trip)."""
    best = None
    for server in config()['ntp_servers']:
        for _ in range(3):
            try:
                off, rtt = sntp_offset_ms(server)
            except Exception as e:  # noqa: BLE001
                log(f'clock: {server} failed: {e}')
                break
            if best is None or rtt < best[1]:
                best = (off, rtt, server)
    if best is None:
        return None
    off, rtt, server = best
    con.execute('INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method, detail_json)'
                ' VALUES (?,?,?,?,?,?)', ('win', now_ms() - off, off, max(5, rtt // 2 + 2),
                                          f'sntp:{server}', json.dumps({'rtt_ms': rtt})))
    con.commit()
    return off


def device_offset(con, device_id, at_utc_ms):
    """Device clock - UTC at a moment: nearest observation in time (phase 1: no interpolation)."""
    row = con.execute('SELECT offset_ms, uncertainty_ms, method, at_utc_ms FROM clock_observations '
                      'WHERE device_id=? ORDER BY ABS(at_utc_ms - ?) LIMIT 1', (device_id, at_utc_ms)).fetchone()
    if row:
        return row['offset_ms'], row['uncertainty_ms'], row['method']
    if device_id == 'iphone':
        c = config()
        return c['iphone_assumed_offset_ms'], c['iphone_assumed_uncertainty_ms'], 'assumed'
    return 0, 60000, 'unknown'


# ---------------------------------------------------------------- audio helpers

def probe(path):
    r = subprocess.run([FFPROBE or _tool('ffprobe'), '-v', 'error', '-print_format', 'json', '-show_format',
                        '-show_streams', path], **NOWIN, capture_output=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError('ffprobe failed: ' + r.stderr.decode('utf-8', 'replace')[:200])
    return json.loads(r.stdout)


def decode(path):
    r = subprocess.run([FFMPEG or _tool('ffmpeg'), '-v', 'error', '-nostdin', '-i', path, '-ac', '1', '-ar', str(SR),
                        '-f', 'f32le', '-'], **NOWIN, capture_output=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError('ffmpeg decode failed: ' + r.stderr.decode('utf-8', 'replace')[:200])
    return np.frombuffer(r.stdout, dtype='<f4').astype(np.float32)


def wav_bytes(samples):
    pcm = np.clip(samples, -1.0, 1.0)
    pcm = (pcm * 32767.0).astype('<i2').tobytes()
    b = io.BytesIO()
    with wave.open(b, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm)
    return b.getvalue()


def parse_creation_time(meta):
    """Recording start in the device clock, from container tags. Returns (ms, source) or (None, None)."""
    tags = {}
    for src in [meta.get('format', {})] + meta.get('streams', []):
        for k, v in (src.get('tags') or {}).items():
            tags.setdefault(k.lower(), v)
    for key in ('com.apple.quicktime.creationdate', 'creation_time', 'date'):
        v = tags.get(key)
        if not v:
            continue
        try:
            t = dt.datetime.fromisoformat(v.replace('Z', '+00:00'))
            if t.tzinfo is None:
                t = t.replace(tzinfo=dt.timezone.utc)
            if t.year >= 2020:
                return int(t.timestamp() * 1000), 'm4a:' + key
        except ValueError:
            continue
    return None, None


def speech_segments(samples, max_len_s=25.0):
    """Energy VAD: (start_s, end_s) speech regions, merged across short pauses, split under max_len_s."""
    hop = int(0.03 * SR)
    n = len(samples) // hop
    if n == 0:
        return []
    fr = samples[: n * hop].reshape(n, hop)
    db_ = 10 * np.log10(np.mean(fr ** 2, axis=1) + 1e-10)
    floor = np.percentile(db_, 15)
    thr = max(floor + 9.0, -55.0)
    on = db_ > thr
    segs, i = [], 0
    while i < n:
        if not on[i]:
            i += 1
            continue
        j = i
        while j < n and (on[j] or np.any(on[j: j + 20])):   # bridge pauses < 0.6 s
            j += 1
        segs.append([i, j])
        i = j
    out = []
    for a, b in segs:
        if (b - a) * 0.03 < 0.3:
            continue
        while (b - a) * 0.03 > max_len_s:                     # split at the quietest frame in the last third
            lo, hi = a + int(max_len_s / 0.03 * 0.6), a + int(max_len_s / 0.03)
            cut = lo + int(np.argmin(db_[lo:hi]))
            out.append((a * 0.03, cut * 0.03))
            a = cut
        out.append((a * 0.03, b * 0.03))
    pad = 0.2
    dur = len(samples) / SR
    return [(max(0.0, s - pad), min(dur, e + pad)) for s, e in out]


def _normalize_sv_lang(raw):
    if not raw:
        return None
    s = str(raw).strip()
    if s.startswith('<|') and s.endswith('|>'):
        s = s[2:-2].strip()
    s = s.lower()
    if not s or s in ('auto', 'unknown', 'nospeech', 'lang_unknown'):
        return None
    return s


def _normalize_sv_emotion(raw):
    if not raw:
        return None
    s = str(raw).strip()
    if s.startswith('<|') and s.endswith('|>'):
        s = s[2:-2].strip()
    s = s.upper()
    if not s or s in ('EMO_UNKNOWN', 'UNKNOWN', 'NEUTRAL'):
        return None
    return s


def _normalize_sv_events(raw_events=None, raw_event=None):
    out = []
    if isinstance(raw_events, list):
        items = raw_events
    elif isinstance(raw_events, str) and raw_events.strip():
        try:
            parsed = json.loads(raw_events)
            items = parsed if isinstance(parsed, list) else [raw_events]
        except ValueError:
            items = [raw_events]
    else:
        items = []
    if raw_event:
        items = list(items) + [raw_event]
    for item in items:
        s = str(item or '').strip()
        if s.startswith('<|') and s.endswith('|>'):
            s = s[2:-2].strip()
        for part in s.replace('|><|', ',').split(','):
            p = part.strip()
            if p and p not in ('Speech', 'Event_UNK', 'UNKNOWN') and p not in out:
                out.append(p)
    return out


def parse_asr_response(payload, dur_s):
    """Normalize SenseVoice verbose_json or legacy json payload into unified ASR segments."""
    if not isinstance(payload, dict):
        txt = str(payload or '').strip()
        return {'text': txt, 'language': None, 'emotion': None, 'audio_events': [], 'segments': []}
    top_text = (payload.get('text') or '').strip()
    top_lang = _normalize_sv_lang(payload.get('language'))
    top_emo = _normalize_sv_emotion(payload.get('emotion'))
    top_events = _normalize_sv_events(payload.get('audio_events'), payload.get('event'))
    dur_ms = max(0, int(round(float(dur_s) * 1000)))
    raw_segs = payload.get('segments') or []
    segments = []
    for seg in raw_segs:
        if not isinstance(seg, dict):
            continue
        stxt = (seg.get('text') or '').strip()
        if not stxt:
            continue
        s_val = float(seg.get('start', 0.0) or 0.0)
        e_val = float(seg.get('end', dur_s) or dur_s)
        ts_list = list(seg.get('timestamps') or [])
        slang = _normalize_sv_lang(seg.get('lang') or seg.get('language')) or top_lang
        semo = _normalize_sv_emotion(seg.get('emotion')) or top_emo
        sevents = _normalize_sv_events(seg.get('audio_events'), seg.get('event'))
        tw_s = seg.get('tag_window_start_ms')
        tw_e = seg.get('tag_window_end_ms')
        segments.append({
            'text': stxt,
            'start': s_val,
            'end': max(s_val, e_val),
            'has_timestamps': bool(ts_list),
            'lang': slang,
            'emotion': semo,
            'audio_events': sevents,
            'tag_window_start_ms': int(tw_s) if tw_s is not None else 0,
            'tag_window_end_ms': int(tw_e) if tw_e is not None else dur_ms,
        })
    if not segments and top_text:
        segments.append({
            'text': top_text,
            'start': 0.0,
            'end': max(0.0, float(dur_s)),
            'has_timestamps': False,
            'lang': top_lang,
            'emotion': top_emo,
            'audio_events': top_events,
            'tag_window_start_ms': 0,
            'tag_window_end_ms': dur_ms,
        })
    if not top_text and segments:
        top_text = ' '.join(s['text'] for s in segments).strip()
    return {
        'text': top_text,
        'language': top_lang,
        'emotion': top_emo,
        'audio_events': top_events,
        'segments': segments,
    }


def asr(samples):
    """The raw answer of the SenseVoice service. Waits while the screen source has a transcription backlog."""
    src = screen_source()
    for _ in range(60):
        if src.backlog() < 4:
            break
        time.sleep(15)
    boundary = uuid.uuid4().hex
    body = io.BytesIO()
    def part(name, value, filename=None, ctype=None):
        body.write(f'--{boundary}\r\n'.encode())
        disp = f'Content-Disposition: form-data; name="{name}"' + (f'; filename="{filename}"' if filename else '')
        body.write((disp + '\r\n').encode())
        if ctype:
            body.write(f'Content-Type: {ctype}\r\n'.encode())
        body.write(b'\r\n')
        body.write(value if isinstance(value, bytes) else value.encode())
        body.write(b'\r\n')
    part('file', wav_bytes(samples), 'seg.wav', 'audio/wav')
    part('model', 'sensevoice-small')
    part('response_format', 'verbose_json')
    body.write(f'--{boundary}--\r\n'.encode())
    req = urllib.request.Request(ASR_URL, data=body.getvalue(), method='POST',
                                 headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


# ---------------------------------------------------------------- overlap with WIN's microphone

def envelope(samples, hop_s=0.01):
    hop = int(hop_s * SR)
    n = len(samples) // hop
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    e = np.log10(np.mean(samples[: n * hop].reshape(n, hop) ** 2, axis=1) + 1e-8)
    return e.astype(np.float32)


def mp4_times(path):
    """(created_ms, modified_ms) from the mvhd box, or (None, None)."""
    try:
        with open(path, 'rb') as f:
            data = f.read(8 << 20) if os.path.getsize(path) > (64 << 20) else f.read()
        def walk(off, end):
            while off + 8 <= end:
                size, typ = struct.unpack('>I4s', data[off:off + 8])
                hdr = 8
                if size == 1:
                    size, hdr = struct.unpack('>Q', data[off + 8:off + 16])[0], 16
                if size == 0:
                    size = end - off
                if typ == b'moov':
                    r = walk(off + hdr, min(off + size, len(data)))
                    if r:
                        return r
                if typ == b'mvhd':
                    v = data[off + hdr]
                    c, m = (struct.unpack('>II', data[off + hdr + 4: off + hdr + 12]) if v == 0
                            else struct.unpack('>QQ', data[off + hdr + 4: off + hdr + 20]))
                    epoch = 2082844800                                     # 1904 -> 1970
                    return (c - epoch) * 1000, (m - epoch) * 1000
                if size < 8:
                    return None
                off += size
            return None
        return walk(0, len(data)) or (None, None)
    except (OSError, struct.error, IndexError):
        return None, None


HINT_RE = re.compile(
    r'(?:(?P<y>\d{4})[-/.])?(?:(?P<mo>\d{1,2})[-/.月](?P<d>\d{1,2})日?\s*)?'
    r'(?P<h>\d{1,2})[:：点](?P<mi>\d{2})(?:[:：](?P<s>\d{2}))?'
)


def parse_hint(text, ref_utc_ms):
    """A start time the person typed (their own time zone), e.g. '12-04 15:30', '2026/12/4 15:30', '15:30'.
    A bare time, or a date without a year, means the latest such moment before ref_utc_ms. Returns UTC ms or None."""
    if not text:
        return None
    text = text.strip()
    if re.fullmatch(r'@\d{12,14}', text):                  # exact UTC ms (the status page sends this)
        return int(text[1:])
    m = HINT_RE.search(text)
    if not m:
        return None
    tz = dt.timezone(dt.timedelta(minutes=config()['display_utc_offset_min']))
    ref = dt.datetime.fromtimestamp(ref_utc_ms / 1000, tz)
    try:
        t = dt.datetime(int(m['y'] or ref.year), int(m['mo'] or ref.month), int(m['d'] or ref.day),
                        int(m['h']), int(m['mi']), int(m['s'] or 0), tzinfo=tz)
    except ValueError:
        return None
    if not m['mo'] and t > ref:
        t -= dt.timedelta(days=1)
    elif not m['y'] and t > ref:                             # '12-03' typed in January is last December
        try:
            t = t.replace(year=t.year - 1)
        except ValueError:                                    # 02-29 has no date in the year before
            return None
    return int(t.timestamp() * 1000)


def win_mic_envelope(win_from_ms, win_to_ms, hop_ms=10):
    """WIN microphone loudness envelope (log energy, 10 ms) on WIN's clock; gaps hold the silence floor.

    The recordings are the screen source's (mic_recordings)."""
    files = screen_source().mic_recordings(win_from_ms - 150_000, win_to_ms)
    n = max(int((win_to_ms - win_from_ms) / hop_ms), 0)
    out = np.zeros(n, dtype=np.float32)
    cov = np.zeros(n, dtype=bool)
    for t, p in files:
        if os.path.getsize(p) < 2048:
            continue
        try:
            e = envelope(decode(p), hop_ms / 1000)
        except RuntimeError:
            continue
        a = int((t - win_from_ms) / hop_ms)
        lo, hi = max(a, 0), min(a + len(e), n)
        if hi > lo:
            out[lo:hi] = e[lo - a: hi - a]
            cov[lo:hi] = True
    if cov.any():
        out[~cov] = np.median(out[cov])          # gaps carry no structure the memo could lock onto
    return out, cov, len(files)


def find_in_win_mic(con, media_id, samples, lo_win_ms, hi_win_ms, *, win_off=0, ref_dev_ms=None):
    """Where (on WIN's clock) does this recording start, if WIN's mic heard it? Start searched in [lo, hi].
    Returns (win_start_ms, peak, detail) when the match is clear, else None. Logs the attempt either way."""
    dur_ms = int(len(samples) / SR * 1000)
    b, cov, nfiles = win_mic_envelope(lo_win_ms, hi_win_ms + dur_ms)
    covered_s = float(cov.sum()) / 100
    a = envelope(samples)
    detail = {'search_from_win': iso(lo_win_ms), 'search_to_win': iso(hi_win_ms), 'win_files': nfiles,
              'covered_s': round(covered_s, 1)}
    if covered_s < min(20.0, dur_ms / 1000 * 0.5) or len(a) < 300 or len(b) < len(a):
        detail['accepted'] = False
        detail['reason'] = 'no WIN mic audio in the window'
        _log_overlap(con, media_id, 0, 0, 0, 0.0, detail)
        return None
    a = (a - a.mean()) / (a.std() + 1e-6)
    m = len(b) + len(a)
    nfft = 1 << (m - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(b, nfft) * np.conj(np.fft.rfft(a, nfft)), nfft)[: len(b) - len(a) + 1]
    w = len(a)
    bd = b.astype(np.float64)
    cs = np.concatenate([[0.0], np.cumsum(bd)])
    cs2 = np.concatenate([[0.0], np.cumsum(bd * bd)])
    mu = (cs[w:] - cs[:-w]) / w
    var = (cs2[w:] - cs2[:-w]) / w - mu ** 2
    ncc = corr / (w * np.sqrt(np.maximum(var, 1e-6)))
    cc = np.concatenate([[0], np.cumsum(cov)])
    ncc[(cc[w:] - cc[:-w]) < 0.5 * w] = -np.inf  # the memo must mostly sit on recorded WIN audio
    if not np.isfinite(ncc).any():
        detail.update({'accepted': False, 'reason': 'WIN mic covers too little of any placement'})
        _log_overlap(con, media_id, 0, 0, 0, 0.0, detail)
        return None
    k = int(np.argmax(ncc))
    peak = float(ncc[k])
    masked = ncc.copy()
    masked[max(0, k - 200): k + 200] = -np.inf
    second = float(np.max(masked)) if np.isfinite(masked).any() else 0.0
    ok = peak >= 0.4 and peak - second >= 0.1
    win_start = lo_win_ms + k * 10
    matched_utc = win_start - win_off
    cand_lag = int(win_start - ref_dev_ms) if ref_dev_ms is not None else 0
    lag_ms = cand_lag if ok else 0
    detail.update({'peak': round(peak, 3), 'second': round(second, 3), 'accepted': ok, 'match_win': iso(win_start),
                   'lag_ms': cand_lag})
    _log_overlap(con, media_id, matched_utc if ok else 0, (matched_utc + dur_ms) if ok else 0,
                 lag_ms, peak, detail)
    return (win_start, peak, detail) if ok else None


def _log_overlap(con, media_id, overlap_start_ms, overlap_end_ms, lag_ms, peak, detail):
    con.execute('INSERT OR REPLACE INTO media_overlaps VALUES (?,?,?,?,?,?,?)',
                (media_id, screen_source().mic_overlap_source, overlap_start_ms, overlap_end_ms, lag_ms, peak,
                 json.dumps(detail)))
    con.commit()


# ---------------------------------------------------------------- ingest one recording

STAGED_STALE_MS = 6 * 3600 * 1000   # a 'staged' ingest older than this was interrupted (crash, kill, power loss)


class IngestBusy(RuntimeError):
    """The same recording is being ingested by another process right now: retry later; not a failure."""


def _same_path(a, b):
    """Same file? (Windows paths differ in case and form; a missing file falls back to comparing names.)"""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def staged_busy(con, source_ref):
    """Is an ingest of this source_ref running right now (staged, younger than STAGED_STALE_MS)?"""
    row = con.execute("SELECT ingested_at_ms FROM ingest_batches WHERE source_ref=? AND status='staged'",
                      (source_ref,)).fetchone()
    return bool(row and row['ingested_at_ms'] is not None and now_ms() - row['ingested_at_ms'] < STAGED_STALE_MS)


def _unblock(con, batch_id, keep_path=None):
    """An unfinished earlier ingest of the same recording blocks this one. If it may still be running, raise
    IngestBusy; if it was interrupted or failed, clean it up (never deleting keep_path, the file being ingested)
    and free its source_ref for the retry. Returns True if it turned out to have finished meanwhile."""
    if con.in_transaction:
        raise RuntimeError('ingest_file() needs a connection with no open transaction')
    con.execute('BEGIN IMMEDIATE')                  # decide on the batch's state as it is now, not as it was
    try:
        b = con.execute('SELECT status, ingested_at_ms, error, source_ref FROM ingest_batches WHERE batch_id=?',
                        (batch_id,)).fetchone()
        if b is None or b['status'] == 'ready':
            con.commit()
            return b is not None
        if b['status'] == 'staged' and b['ingested_at_ms'] is not None and \
                now_ms() - b['ingested_at_ms'] < STAGED_STALE_MS:
            con.rollback()
            raise IngestBusy(f'the same recording is being ingested right now ({batch_id}); try again later')
        msg = 'interrupted ingest, cleaned up before a retry' if b['status'] == 'staged' else (b['error'] or 'failed')
        if b['source_ref']:
            msg += f" [was {b['source_ref']}]"
            con.execute("UPDATE ingest_batches SET source_ref=NULL WHERE batch_id=? AND status != 'ready'", (batch_id,))
        row = con.execute('SELECT media_id FROM media WHERE batch_id=?', (batch_id,)).fetchone()
        if row:
            purge_batch(con, batch_id, row['media_id'], msg, keep_path=keep_path, rollback=False)
        else:
            con.execute("UPDATE ingest_batches SET status='failed', error=? WHERE batch_id=?", (msg, batch_id))
            con.commit()
        return False
    except BaseException:
        con.rollback()
        raise


def _earlier_media(con, col, value, path):
    """media_id of a finished ingest of the same audio (match on media.<col>), or None once every unfinished one
    is cleared out of the way. pcm_sha256 is not unique, so look at all of them."""
    rows = con.execute(f'SELECT m.media_id, m.batch_id, b.status FROM media m '
                       f'JOIN ingest_batches b ON b.batch_id = m.batch_id WHERE m.{col}=?', (value,)).fetchall()
    for r in rows:
        if r['status'] == 'ready':
            return r['media_id']
    for r in rows:
        if _unblock(con, r['batch_id'], keep_path=path):
            return r['media_id']
    return None


def ingest_file(con, path, device_id='iphone', source_adapter='inbox_file', source_ref=None,
                title=None, upload_utc_ms=None, manifest=None, hint=None, channel='mic'):
    """Time model:
      live    the file was written while recording (mvhd modified - created ~ duration): tag = start
      export  the file was re-written at share time (Voice Memos share sheet): tag only bounds the END
      hint    the person typed the start time (their own zone)
    Placement: hint > audio match against WIN's mic > tag (live) > export-time minus duration (assumed)."""
    if channel not in ('mic', 'sys', 'mixed', 'imported'):
        raise ValueError(f'invalid utterance channel: {channel!r}')
    if con.in_transaction:
        raise RuntimeError('ingest_file() needs a connection with no open transaction')
    if source_ref:
        old = con.execute('SELECT batch_id, status FROM ingest_batches WHERE source_ref=?', (source_ref,)).fetchone()
        if old and (old['status'] == 'ready' or _unblock(con, old['batch_id'], keep_path=path)):
            return {'skipped': 'already ingested'}
    sha = sha256_file(path)
    earlier = _earlier_media(con, 'sha256', sha, path)
    if earlier:
        return {'skipped': 'same audio already ingested', 'media_id': earlier}
    samples = decode(path)
    pcm_sha = sha256_pcm(samples)
    earlier = _earlier_media(con, 'pcm_sha256', pcm_sha, path)
    if earlier:
        return {'skipped': 'same audio already ingested (pcm)', 'media_id': earlier, 'pcm_sha256': pcm_sha}

    if not re.fullmatch(r'[a-z0-9_-]{1,32}', device_id or ''):
        device_id = 'other'
    meta = probe(path)
    dur_ms = int(float(meta.get('format', {}).get('duration') or 0) * 1000)
    tag_ms, tag_src = parse_creation_time(meta)
    created, modified = mp4_times(path)
    kind = None
    if tag_ms is not None:
        written_ms = (modified - created) if (created is not None and modified is not None) else None
        kind = 'export' if (written_ms is not None and written_ms < 0.5 * dur_ms) else 'live'
        if kind == 'live' and upload_utc_ms and tag_ms + dur_ms > upload_utc_ms + 120_000:
            kind = 'export'                         # cannot have started at the tag: treat the tag as an end bound
    dev_off, dev_unc, off_method = device_offset(con, device_id, tag_ms or upload_utc_ms or now_ms())
    hint_ms = parse_hint(hint, (tag_ms - dev_off) if tag_ms else (upload_utc_ms or now_ms()))

    if hint_ms is not None:
        start_ms, unc, start_src, dev_start = hint_ms, 120_000, 'user_hint', None
    elif kind == 'live':
        start_ms, unc, start_src, dev_start = tag_ms - dev_off, dev_unc + 1000, tag_src, tag_ms
    elif kind == 'export':
        start_ms, unc, start_src, dev_start = tag_ms - dev_off - dur_ms, None, 'export_time_minus_duration', None
    else:
        if not upload_utc_ms:
            raise RuntimeError('no recording time in the file and no upload time')
        start_ms, unc, start_src, dev_start = upload_utc_ms - dur_ms, None, 'upload_minus_duration', None

    batch_id = 'bat_' + uuid.uuid4().hex[:20]
    media_id = 'med_' + sha[:16]
    ext = os.path.splitext(path)[1].lower() or '.m4a'
    dest_dir = os.path.join(MEDIA_DIR, device_id)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, media_id + ext)
    if not _same_path(path, dest):
        with open(path, 'rb') as src, open(dest, 'wb') as dst:
            dst.write(src.read())
    t = now_ms()
    man = dict(manifest or {})
    man.update({'file': os.path.basename(path), 'tag': tag_ms and iso(tag_ms), 'tag_kind': kind,
                'mvhd_written_ms': (modified - created) if created is not None and modified is not None else None,
                'hint': hint, 'device_offset_method': off_method})
    unc_store = unc if unc is not None else 24 * 3600 * 1000
    try:
        # the first write: no write lock is held across ffprobe, the decode or the file copy above
        con.execute("INSERT OR IGNORE INTO devices VALUES (?, ?, 'other', ?)", (device_id, device_id, now_ms()))
        con.execute('INSERT INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, range_start_ms,'
                    ' range_end_ms, clock_offset_ms, status, manifest_json, source_ref) VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (batch_id, source_adapter, device_id, t, start_ms, start_ms + dur_ms, dev_off, 'staged',
                     json.dumps(man, ensure_ascii=False), source_ref))
        con.execute('INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms,'
                    ' title, device_start_ms, start_source, start_ms, start_uncertainty_ms, updated_at_ms)'
                    ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (media_id, batch_id, device_id, dest, sha, pcm_sha, os.path.getsize(dest), dur_ms, title,
                     dev_start, start_src, start_ms, unc_store, t))
        con.commit()
    except BaseException:
        con.rollback()                              # e.g. another process registered the same audio meanwhile
        raise
    try:
        return _process(con, batch_id, media_id, dest, device_id, source_adapter, kind, dev_start,
                        start_src, start_ms, unc, dur_ms, samples=samples, dev_off=dev_off, channel=channel)
    except BaseException as e:
        purge_batch(con, batch_id, media_id, str(e), keep_path=path)
        raise


def purge_batch(con, batch_id, media_id, error, keep_path=None, rollback=True):
    """Undo a half-finished ingest so a retry starts clean; keep the batch row as 'failed' with the error.
    keep_path: a file not to delete even if it is the stored copy (the file a retry is ingesting)."""
    if rollback:
        con.rollback()
    for r in con.execute('SELECT utterance_id FROM l0_utterances WHERE ingest_batch_id=?', (batch_id,)).fetchall():
        rfts.delete_utterance_fts(con, r['utterance_id'])
    con.execute('DELETE FROM l0_utterances WHERE ingest_batch_id=?', (batch_id,))
    con.execute('DELETE FROM media_overlaps WHERE media_id=?', (media_id,))
    con.execute("DELETE FROM clock_observations WHERE method='xcorr:win_mic' AND detail_json LIKE ?",
                (f'%{media_id}%',))
    row = con.execute('SELECT path FROM media WHERE media_id=?', (media_id,)).fetchone()
    con.execute('DELETE FROM media WHERE media_id=?', (media_id,))
    con.execute("UPDATE ingest_batches SET status='failed', error=? WHERE batch_id=?", (error[:500], batch_id))
    con.commit()
    if row and not (keep_path and _same_path(row['path'], keep_path)):
        with contextlib.suppress(OSError):
            os.remove(row['path'])


def _process(con, batch_id, media_id, dest, device_id, source_adapter, kind, dev_start, start_src,
             start_ms, unc, dur_ms, samples=None, dev_off=0, channel='mic'):
    if samples is None:
        samples = decode(dest)
    segs = speech_segments(samples)
    speech_s = sum(e - s for s, e in segs)
    c = config()
    win_off, win_unc, _ = device_offset(con, 'win', start_ms)
    match, calib = None, None
    # Only a screen source that records WIN's microphone gives something to match the recording against
    if speech_s >= c['overlap_min_speech_s'] and screen_source().mic_overlap_source:
        # where to look for the start, on WIN's clock
        if start_src == 'user_hint':
            lo, hi = start_ms - unc, start_ms + unc
        elif kind == 'live':
            calibrated = con.execute("SELECT 1 FROM clock_observations WHERE device_id=? AND method='xcorr:win_mic'",
                                     (device_id,)).fetchone()
            s = max(30_000, unc + win_unc + 15_000)
            lo, hi = start_ms - s - (0 if calibrated else dur_ms), start_ms + s
        else:                                       # export / unknown: anywhere in the hours before it ended
            lo, hi = start_ms - c['export_search_back_ms'], start_ms + 60_000
        try:
            ref_dev_ms = dev_start if dev_start is not None else (start_ms + dev_off)
            match = find_in_win_mic(con, media_id, samples, lo + win_off, hi + win_off,
                                    win_off=win_off, ref_dev_ms=ref_dev_ms)
        except Exception as e:  # noqa: BLE001
            log(f'WIN mic search failed for {media_id}: {e}')
    if match:
        win_start, peak, detail = match
        matched_utc = win_start - win_off
        if kind == 'live' and start_src != 'user_hint':
            # the device stamped the start: the match also measures the device clock
            prior, prior_unc, _ = device_offset(con, device_id, matched_utc)
            dev_off_measured = dev_start - matched_utc
            bound = max(c['iphone_max_plausible_offset_ms'], prior_unc) if device_id == 'iphone' else 10 * 60_000
            if abs(dev_off_measured - prior) <= bound:
                calib = {'device_offset_ms': dev_off_measured}
                con.execute('INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method,'
                            ' detail_json) VALUES (?,?,?,?,?,?)',
                            (device_id, matched_utc, dev_off_measured, win_unc + 30, 'xcorr:win_mic',
                             json.dumps({'media_id': media_id, **detail})))
            else:
                log(f'match for {media_id} rejected: implies {device_id} clock off by {dev_off_measured} ms')
                detail['accepted'] = False
                detail['reason'] = f'implied {device_id} clock offset {dev_off_measured} ms exceeds bound'
                _log_overlap(con, media_id, 0, 0, 0, peak, detail)
                match = None
        if match:
            start_ms, unc, start_src = matched_utc, win_unc + 30, 'audio_match:win_mic'
            con.execute('UPDATE media SET start_ms=?, start_uncertainty_ms=?, start_source=? WHERE media_id=?',
                        (start_ms, unc, start_src, media_id))
            con.execute('UPDATE ingest_batches SET range_start_ms=?, range_end_ms=? WHERE batch_id=?',
                        (start_ms, start_ms + dur_ms, batch_id))
            con.commit()

    # Run ASR HTTP calls strictly OUTSIDE any SQLite write transaction.
    asr_segments = []
    for s, e in segs:
        seg_samples = samples[int(s * SR): int(e * SR)]
        asr_res = parse_asr_response(asr(seg_samples), len(seg_samples) / float(SR))
        if asr_res.get('segments'):
            asr_segments.append((s, e, asr_res))

    lines = 0
    inserted_utts = []
    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        for s, e, asr_res in asr_segments:
            sub_segs = asr_res.get('segments') or []
            seg_base_ms = start_ms + int(s * 1000)
            seg_end_ms = start_ms + int(e * 1000)
            seg_dur_ms = max(0, int((e - s) * 1000))
            base_offset_ms = int(s * 1000)
            for seg_idx, sv in enumerate(sub_segs):
                text = (sv.get('text') or '').strip()
                if not text:
                    continue
                lines += 1
                if sv.get('has_timestamps'):
                    rel_start_ms = max(0, int(round(float(sv['start']) * 1000)))
                    rel_end_ms = max(rel_start_ms + 50, int(round(float(sv['end']) * 1000)))
                    utt_start_ms = min(seg_end_ms, seg_base_ms + rel_start_ms)
                    utt_end_ms = max(utt_start_ms, min(seg_end_ms, seg_base_ms + rel_end_ms))
                    utt_off_ms = base_offset_ms + rel_start_ms
                    utt_dur_ms = max(0, utt_end_ms - utt_start_ms)
                else:
                    utt_start_ms = seg_base_ms
                    utt_end_ms = seg_end_ms
                    utt_off_ms = base_offset_ms
                    utt_dur_ms = seg_dur_ms
                tw_s = seg_base_ms + int(sv.get('tag_window_start_ms', 0))
                tw_e = max(tw_s, seg_base_ms + int(sv.get('tag_window_end_ms', seg_dur_ms)))
                uid = f'utt_{media_id[4:]}_{base_offset_ms:08d}' + (f'_{seg_idx}' if seg_idx > 0 else '')
                con.execute(
                    'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel,'
                    ' start_ms, end_ms, ts_precision, text_raw, text_clean, lang, emotion, audio_events_json,'
                    ' tag_window_start_ms, tag_window_end_ms, audio_ref_json, updated_at_ms)'
                    ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (uid, source_adapter, device_id, batch_id, channel,
                     utt_start_ms, utt_end_ms, 'exact', text, text,
                     sv.get('lang'), sv.get('emotion'),
                     json.dumps(sv.get('audio_events') or [], ensure_ascii=False),
                     tw_s, tw_e,
                     json.dumps({'kind': 'media', 'media_id': media_id, 'offset_ms': utt_off_ms,
                                 'dur_ms': utt_dur_ms}), now_ms()))
                rfts.upsert_utterance_fts(con, uid, text)
                inserted_utts.append({'utterance_id': uid, 'offset_ms': utt_off_ms, 'dur_ms': utt_dur_ms})
        con.execute("UPDATE ingest_batches SET status='ready' WHERE batch_id=?", (batch_id,))
        _queue_scenes(con, 'import', (start_ms, start_ms + dur_ms))
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise
    diar_res = None
    _disable_diarize = os.environ.get('REENG_DISABLE_DIARIZE') or os.environ.get('RECALL_DISABLE_DIARIZE')
    if inserted_utts and _disable_diarize != '1' and not rdi.model_available():
        log(f'diarize skipped for {media_id}: {rdi.model_missing()}')
    elif inserted_utts and _disable_diarize != '1':
        try:
            diar_res = rdi.diarize_utterances(con, device_id, samples, inserted_utts)
            _queue_scenes(con, 'import', (start_ms, start_ms + dur_ms))    # the first run may have been too early
            con.commit()
        except Exception as exc:  # noqa: BLE001
            log(f'diarize skipped for {media_id}: {exc}')
    res = {'media_id': media_id, 'start_utc': iso(start_ms), 'duration_s': round(dur_ms / 1000, 1),
           'start_source': start_src, 'uncertainty_ms': unc, 'tag_kind': kind, 'speech_s': round(speech_s),
           'lines': lines}
    if diar_res and diar_res.get('assigned'):
        res['diarized_speakers'] = diar_res.get('unique_speakers', 0)
    if match:
        res.update({'match_peak': round(match[1], 3)})
    if calib:
        res.update(calib)
    log('ingested ' + json.dumps(res, ensure_ascii=False))
    return res


def retime(con, ref, hint):
    """Move an ingested recording to the start the person gave; shifts its lines with it."""
    row = con.execute('SELECT m.media_id, m.batch_id, m.start_ms, m.duration_ms, b.ingested_at_ms FROM media m '
                      'JOIN ingest_batches b ON b.batch_id=m.batch_id WHERE (m.media_id=? OR b.source_ref=?) '
                      "AND b.status='ready'", (ref, ref)).fetchone()
    if not row:
        raise RuntimeError(f'not found: {ref}')
    new = parse_hint(hint, row['ingested_at_ms'])
    if new is None:
        raise RuntimeError(f'no time in: {hint}')
    d, t = new - row['start_ms'], now_ms()
    con.execute("UPDATE media SET start_ms=?, start_uncertainty_ms=120000, start_source='user_hint', updated_at_ms=? "
                'WHERE media_id=?', (new, t, row['media_id']))
    con.execute(
        'UPDATE l0_utterances SET start_ms=start_ms+?, end_ms=end_ms+?, tag_window_start_ms=tag_window_start_ms+?,'
        ' tag_window_end_ms=tag_window_end_ms+?, updated_at_ms=? WHERE ingest_batch_id=?',
        (d, d, d, d, t, row['batch_id']),
    )
    con.execute('UPDATE ingest_batches SET range_start_ms=?, range_end_ms=? WHERE batch_id=?',
                (new, new + row['duration_ms'], row['batch_id']))
    _queue_scenes(con, 'retime', *((s, s + row['duration_ms']) for s in (row['start_ms'], new)))
    con.commit()
    return {'media_id': row['media_id'], 'start_utc': iso(new), 'shift_ms': d}


def backfill_pcm_sha256(con):
    """Compute and store pcm_sha256 for any media rows missing it."""
    rows = con.execute("SELECT media_id, path FROM media WHERE pcm_sha256 IS NULL OR pcm_sha256 = ''").fetchall()
    updated, missing = 0, []
    for r in rows:
        p = r['path']
        if not p or not os.path.exists(p):
            missing.append(r['media_id'])
            continue
        pcm_sha = sha256_pcm(decode(p))
        con.execute('UPDATE media SET pcm_sha256=?, updated_at_ms=? WHERE media_id=?',
                    (pcm_sha, now_ms(), r['media_id']))
        updated += 1
    con.commit()
    return {'updated': updated, 'missing': missing}


# ---------------------------------------------------------------- display / reply formatting

def fmt_local(utc_ms):
    tz = dt.timezone(dt.timedelta(minutes=config()['display_utc_offset_min']))
    return dt.datetime.fromtimestamp(utc_ms / 1000, tz).strftime('%m-%d %H:%M:%S')


def reply_text(con, res):
    """The thread reply the agent posts under the memo in Slack (numbers only, never the transcript)."""
    if 'skipped' in res:
        return None
    start = con.execute('SELECT start_ms FROM media WHERE media_id=?', (res['media_id'],)).fetchone()[0]
    dur = int(res['duration_s'])
    end = start + dur * 1000
    src, unc = res['start_source'], res.get('uncertainty_ms')
    if src == 'audio_match:win_mic':
        how = f"时间：与 WIN 麦克风录到的同一段声音对齐（±{unc / 1000:.2f}s，匹配度 {res.get('match_peak')}）"
    elif src == 'user_hint':
        how = '时间：按你给的开始时间（±2 分钟）'
    elif res.get('tag_kind') == 'live':
        how = f'时间：文件里的录音开始时间（±{unc / 1000:.0f}s）'
    else:
        how = ('⚠️ 时间是估计的：文件里只有分享时间，按「分享时间 − 时长」放置；WIN 麦克风没听到这段。'
               '\n在本线程回复开始时间即可改正，例如 `开始 12-04 15:30`')
    txt = (f"已融合 · {fmt_local(start)}–{fmt_local(end)[-8:]}（{config()['display_tz_label']}）"
           f" · {dur // 60}:{dur % 60:02d} · {res['lines']} 句\n{how}")
    if 'device_offset_ms' in res:
        o = res['device_offset_ms']
        txt += f"\niPhone 时钟比 UTC {'快' if o >= 0 else '慢'} {abs(o) / 1000:.2f}s（已记录，用于之后的备忘录）"
    return txt


# ---------------------------------------------------------------- fused timeline (read side)

def timeline(con, utc_from, utc_to, with_text=True, *, tz_mode='display', exclude_estimated=False,
             only_estimated=False, include_live=True, as_json=False, cfg=None):
    cfg = cfg or config(create=False)
    res = rq.query_timeline(
        con, utc_from, utc_to, tz_mode=tz_mode, exclude_estimated=exclude_estimated,
        only_estimated=only_estimated, include_live=include_live, with_text=with_text, cfg=cfg,
    )
    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        for line in rq.format_timeline_lines(res, with_text=with_text, cfg=cfg):
            print(line)
    return res


# ---------------------------------------------------------------- CLI

def _add_query_common_flags(p):
    p.add_argument('--tz', choices=('display', 'utc', 'local'), default='display')
    p.add_argument('--exclude-estimated', action='store_true')
    p.add_argument('--only-estimated', action='store_true')
    p.add_argument('--with-live', action='store_true', help="also the screen source's lines not synced yet")
    p.add_argument('--db', default=None, help='Path to reeng.db (defaults to REENG_DATA/reeng.db)')
    p.add_argument('--json', action='store_true', dest='as_json')


def _parse_query_args(argv):
    parser = argparse.ArgumentParser(prog='reeng_ingest.py query')
    sub = parser.add_subparsers(dest='qcmd', required=True)

    p_days = sub.add_parser('days')
    p_days.add_argument('--from', dest='from_iso')
    p_days.add_argument('--to', dest='to_iso')
    _add_query_common_flags(p_days)

    p_day = sub.add_parser('day')
    p_day.add_argument('date', help='YYYY-MM-DD in selected --tz')
    p_day.add_argument('--no-text', action='store_true')
    p_day.add_argument('--limit', type=int, default=5000)
    _add_query_common_flags(p_day)

    p_tl = sub.add_parser('timeline')
    p_tl.add_argument('pos_from', nargs='?')
    p_tl.add_argument('pos_to', nargs='?')
    p_tl.add_argument('--from', dest='from_iso')
    p_tl.add_argument('--to', dest='to_iso')
    p_tl.add_argument('--no-text', action='store_true')
    p_tl.add_argument('--limit', type=int, default=5000)
    _add_query_common_flags(p_tl)

    p_search = sub.add_parser('search')
    p_search.add_argument('text')
    p_search.add_argument('--from', dest='from_iso')
    p_search.add_argument('--to', dest='to_iso')
    p_search.add_argument('--scope', choices=('audio', 'screen', 'all'), default='audio')
    p_search.add_argument('--app', default=None)
    p_search.add_argument('--no-text', action='store_true')
    p_search.add_argument('--limit', type=int, default=100)
    _add_query_common_flags(p_search)

    p_scr_day = sub.add_parser('screen-day')
    p_scr_day.add_argument('date', help='YYYY-MM-DD in selected --tz')
    _add_query_common_flags(p_scr_day)

    p_media = sub.add_parser('media')
    p_media.add_argument('--media-id')
    p_media.add_argument('--from', dest='from_iso')
    p_media.add_argument('--to', dest='to_iso')
    _add_query_common_flags(p_media)

    p_scenes = sub.add_parser('scenes')
    p_scenes.add_argument('date', help='YYYY-MM-DD in selected --tz')
    p_scenes.add_argument('--all', action='store_true', dest='show_all')
    _add_query_common_flags(p_scenes)

    p_scene = sub.add_parser('scene')
    p_scene.add_argument('scene_id')
    p_scene.add_argument('--no-utterances', action='store_true')
    _add_query_common_flags(p_scene)

    p_cmt = sub.add_parser('commitments')
    p_cmt.add_argument('--direction', choices=('all', 'i_owe', 'owed_to_me', 'third_party'), default='all')
    p_cmt.add_argument('--status', choices=('open', 'done', 'dismissed', 'superseded', 'all'), default='open')
    p_cmt.add_argument('--person', default=None)
    p_cmt.add_argument('--from', dest='from_iso')
    p_cmt.add_argument('--to', dest='to_iso')
    p_cmt.add_argument('--limit', type=int, default=50)
    _add_query_common_flags(p_cmt)

    p_sstat = sub.add_parser('semantic-status')
    _add_query_common_flags(p_sstat)

    p_voc = sub.add_parser('vocab')
    p_voc.add_argument('--status', default=None)
    p_voc.add_argument('--limit', type=int, default=50)
    _add_query_common_flags(p_voc)

    p_facts = sub.add_parser('facts')
    p_facts.add_argument('--q', dest='query_text', default=None)
    p_facts.add_argument('--subject', default=None)
    p_facts.add_argument('--type', dest='fact_type', default=None)
    p_facts.add_argument('--status', default='active')
    p_facts.add_argument('--as-of', dest='as_of_iso', default=None)
    p_facts.add_argument('--history', action='store_true')
    p_facts.add_argument('--limit', type=int, default=50)
    _add_query_common_flags(p_facts)

    return parser.parse_args(argv)


def _run_query_cli(argv):
    args = _parse_query_args(argv)
    if args.exclude_estimated and args.only_estimated:
        print('error: cannot specify both --exclude-estimated and --only-estimated', file=sys.stderr)
        return 2
    cfg = rq.load_ro_config(CONFIG_PATH)
    tz, _, _ = rq.resolve_tz(args.tz, cfg)
    db_path = args.db or DB_PATH
    con = rq.open_ro(db_path)
    try:
        from_str = getattr(args, 'from_iso', None) or getattr(args, 'pos_from', None)
        to_str = getattr(args, 'to_iso', None) or getattr(args, 'pos_to', None)
        utc_from = rq.parse_iso_ms(from_str, tz) if from_str else None
        utc_to = rq.parse_iso_ms(to_str, tz) if to_str else None

        if args.qcmd == 'days':
            res = rq.query_days(
                con, utc_from=utc_from, utc_to=utc_to, tz_mode=args.tz,
                exclude_estimated=args.exclude_estimated, only_estimated=args.only_estimated,
                include_live=args.with_live, cfg=cfg,
            )
        elif args.qcmd == 'day':
            res = rq.query_day(
                con, args.date, tz_mode=args.tz,
                exclude_estimated=args.exclude_estimated, only_estimated=args.only_estimated,
                include_live=args.with_live, with_text=not args.no_text, limit=args.limit, cfg=cfg,
            )
        elif args.qcmd == 'timeline':
            if utc_from is None or utc_to is None:
                print('error: query timeline requires from and to timestamps', file=sys.stderr)
                return 2
            res = rq.query_timeline(
                con, utc_from, utc_to, tz_mode=args.tz,
                exclude_estimated=args.exclude_estimated, only_estimated=args.only_estimated,
                include_live=args.with_live, with_text=not args.no_text, limit=args.limit, cfg=cfg,
            )
        elif args.qcmd == 'search':
            res = rq.query_search(
                con, args.text, utc_from=utc_from, utc_to=utc_to, tz_mode=args.tz,
                exclude_estimated=args.exclude_estimated, only_estimated=args.only_estimated,
                include_live=args.with_live, with_text=not args.no_text, limit=args.limit, cfg=cfg,
                scope=args.scope, app_name=args.app,
            )
        elif args.qcmd == 'screen-day':
            res = rq.query_screen_summary(con, args.date, tz_mode=args.tz, cfg=cfg)
        elif args.qcmd == 'media':
            res = rq.query_media(
                con, media_id=args.media_id, utc_from=utc_from, utc_to=utc_to, tz_mode=args.tz,
                exclude_estimated=args.exclude_estimated, only_estimated=args.only_estimated, cfg=cfg,
            )
        elif args.qcmd in ('scenes', 'scene', 'commitments', 'semantic-status', 'vocab', 'facts'):
            if args.qcmd == 'scenes':
                res = sem_query.query_day_scenes(
                    con, args.date, hide_media_noise=not args.show_all, tz_mode=args.tz, cfg=cfg,
                )
            elif args.qcmd == 'scene':
                res = sem_query.query_scene_detail(
                    con, args.scene_id, include_utterances=not args.no_utterances, tz_mode=args.tz, cfg=cfg,
                )
            elif args.qcmd == 'commitments':
                res = sem_query.query_commitments_radar(
                    con, direction=args.direction, status=args.status, person=args.person,
                    date_from=args.from_iso, date_to=args.to_iso, limit=args.limit, tz_mode=args.tz, cfg=cfg,
                )
            elif args.qcmd == 'semantic-status':
                res = sem_query.query_semantic_status(con)
            elif args.qcmd == 'facts':
                as_of_ms = rq.parse_iso_ms(args.as_of_iso, tz) if args.as_of_iso else None
                res = sem_l3.query_memory_facts(
                    con, query=args.query_text, subject=args.subject, fact_type=args.fact_type,
                    status=args.status, as_of_ms=as_of_ms, include_history=args.history,
                    limit=args.limit, tz_mode=args.tz, cfg=cfg,
                )
            else:
                res = sem_query.query_vocab_candidates(con, status=args.status, limit=args.limit)
        else:
            return 2

        if args.as_json:
            print(json.dumps(res, ensure_ascii=False))
        elif args.qcmd in ('timeline', 'day', 'search'):
            if args.qcmd == 'day':
                print(f"# {res['date']} ({res['tz_label']}), media={res['media_count']}, "
                      f"utterances={res['counts']['total_utterances']}")
            for line in rq.format_timeline_lines(res, with_text=not getattr(args, 'no_text', False), cfg=cfg):
                print(line)
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))
    finally:
        con.close()
    return 0


def _run_timeline_cli(argv):
    parser = argparse.ArgumentParser(prog='reeng_ingest.py timeline')
    parser.add_argument('from_iso')
    parser.add_argument('to_iso')
    parser.add_argument('--tz', choices=('display', 'utc', 'local'), default='display')
    parser.add_argument('--exclude-estimated', action='store_true')
    parser.add_argument('--only-estimated', action='store_true')
    parser.add_argument('--no-text', action='store_true')
    parser.add_argument('--no-live', action='store_true', help="leave out the screen source's unsynced lines")
    parser.add_argument('--json', action='store_true', dest='as_json')
    args = parser.parse_args(argv)
    if args.exclude_estimated and args.only_estimated:
        print('error: cannot specify both --exclude-estimated and --only-estimated', file=sys.stderr)
        return 2
    cfg = rq.load_ro_config(CONFIG_PATH)
    tz, _, _ = rq.resolve_tz(args.tz, cfg)
    utc_from = rq.parse_iso_ms(args.from_iso, tz)
    utc_to = rq.parse_iso_ms(args.to_iso, tz)
    con = rq.open_ro(DB_PATH)
    try:
        timeline(
            con, utc_from, utc_to, with_text=not args.no_text, tz_mode=args.tz,
            exclude_estimated=args.exclude_estimated, only_estimated=args.only_estimated,
            include_live=not args.no_live, as_json=args.as_json, cfg=cfg,
        )
    finally:
        con.close()
    return 0


def _gateway_token_or_exit(ap, a):
    """Return the gateway's Bearer token, or exit with status 2 when none is configured.

    Loopback hosts need it too: a tunnel or proxy in front of the port makes loopback requests come from anywhere.
    """
    from gateway import realtime_api as gw_rt

    try:
        token = gw_rt.load_auth_token(token=a.token, token_env=a.token_env, token_file=a.token_file)
    except (OSError, ValueError) as exc:
        ap.error(f'cannot read --token-file {a.token_file}: {exc}')
    if not token:
        ap.error(
            'the gateway needs a Bearer token and none is configured. Generate one with\n'
            '  python -c "import secrets; print(secrets.token_hex(32))"\n'
            f'and pass it with {a.token_env}=<token>, --token-file <file holding the token>, or --token <token>. '
            'Clients send it as "Authorization: Bearer <token>".'
        )
    return token


def main(argv):
    with contextlib.suppress(AttributeError):
        sys.stdout.reconfigure(encoding='utf-8')     # Windows console code page would choke on titles
    cmd = argv[1] if len(argv) > 1 else 'status'
    if cmd == 'query':
        return _run_query_cli(argv[2:])
    if cmd == 'timeline':
        return _run_timeline_cli(argv[2:])
    if cmd == 'context-block':
        from gateway import context_block as gw_ctx

        ap = argparse.ArgumentParser(prog='reeng_ingest.py context-block')
        ap.add_argument('--q', default='')
        ap.add_argument('--budget-tokens', type=int, default=1200)
        ap.add_argument('--app', dest='app_name', default=None)
        ap.add_argument('--scene', dest='scene_id', default=None)
        ap.add_argument('--tz', choices=('display', 'utc', 'local'), default='display')
        ap.add_argument('--json', action='store_true', dest='as_json')
        a = ap.parse_args(argv[2:])
        cfg = rq.load_ro_config(CONFIG_PATH)
        con_ro = rq.open_ro(DB_PATH)
        try:
            res = gw_ctx.build_context_block(
                con_ro, query=a.q, budget_tokens=a.budget_tokens,
                app_name=a.app_name, scene_id=a.scene_id, tz_mode=a.tz, cfg=cfg,
            )
        finally:
            con_ro.close()
        print(json.dumps(res, ensure_ascii=False) if a.as_json else res['block_text'])
        return 0
    if cmd == 'realtime-serve':
        from gateway import realtime_api as gw_rt

        ap = argparse.ArgumentParser(prog='reeng_ingest.py realtime-serve')
        ap.add_argument('--host', default='127.0.0.1')
        ap.add_argument('--port', type=int, default=8765)
        ap.add_argument('--allow-write', action='store_true')
        ap.add_argument('--mcp-profile', choices=('local', 'cloud'), default='local')
        ap.add_argument('--mcp-only', action='store_true')
        ap.add_argument('--token', default=None)
        ap.add_argument('--token-env', default='REENG_MCP_TOKEN')
        ap.add_argument('--token-file', default=None)
        ap.add_argument('--audit-log', default=None)
        ap.add_argument('--rate-limit-rpm', type=int, default=0)
        a = ap.parse_args(argv[2:])
        if a.mcp_profile == 'cloud' and a.allow_write:
            ap.error('--allow-write is forbidden when --mcp-profile cloud is selected')
        token = _gateway_token_or_exit(ap, a)
        gw_rt.serve_realtime(
            DB_PATH,
            host=a.host,
            port=a.port,
            config_path=CONFIG_PATH,
            allow_write=a.allow_write,
            auth_token=token,
            mcp_profile=a.mcp_profile,
            mcp_only=a.mcp_only,
            audit_log_path=a.audit_log,
            rate_limit_rpm=a.rate_limit_rpm,
        )
        return 0
    if cmd == 'mcp-serve':
        from gateway import realtime_api as gw_rt
        from gateway import reeng_mcp as gw_mcp

        ap = argparse.ArgumentParser(
            prog='reeng_ingest.py mcp-serve', description='Dedicated Streamable HTTP MCP Gateway'
        )
        ap.add_argument('--host', default='127.0.0.1')
        ap.add_argument('--port', type=int, default=8766)
        ap.add_argument('--profile', choices=('local', 'cloud'), default='cloud')
        ap.add_argument('--allow-write', action='store_true')
        ap.add_argument('--allow-cloud-speaker-write', action='store_true')
        ap.add_argument('--token', default=None)
        ap.add_argument('--token-env', default='REENG_MCP_TOKEN')
        ap.add_argument('--token-file', default=None)
        ap.add_argument('--audit-log', default=os.path.join(os.path.dirname(DB_PATH), 'logs', 'mcp_audit.jsonl'))
        ap.add_argument('--rate-limit-rpm', type=int, default=60)
        ap.add_argument('--write-rate-limit-rpm', type=int, default=10)
        a = ap.parse_args(argv[2:])
        if a.profile == 'cloud' and a.allow_write:
            ap.error('--allow-write is forbidden when --profile cloud is selected')
        if a.allow_cloud_speaker_write and a.profile != 'cloud':
            ap.error('--allow-cloud-speaker-write requires --profile cloud')
        token = _gateway_token_or_exit(ap, a)
        c_writes = gw_mcp._CLOUD_PERMITTED_WRITE_TOOLS if a.allow_cloud_speaker_write else None
        gw_rt.serve_realtime(
            DB_PATH,
            host=a.host,
            port=a.port,
            config_path=CONFIG_PATH,
            allow_write=a.allow_write,
            auth_token=token,
            mcp_profile=a.profile,
            mcp_only=True,
            mcp_cloud_write_tools=c_writes,
            audit_log_path=a.audit_log,
            rate_limit_rpm=a.rate_limit_rpm,
            write_rate_limit_rpm=a.write_rate_limit_rpm,
        )
        return 0
    if cmd == 'vec-status':
        from semantic import semantic_vec as sem_vec

        cfg = rq.load_ro_config(CONFIG_PATH)
        con_ro = rq.open_ro(DB_PATH)
        try:
            print(json.dumps(sem_vec.query_vec_status(con_ro, cfg=cfg), ensure_ascii=False, indent=2))
        finally:
            con_ro.close()
        return 0
    if cmd == 'vec-index':
        from semantic import semantic_vec as sem_vec

        ap = argparse.ArgumentParser(
            prog='reeng_ingest.py vec-index', description='Build/sync CPU ONNX semantic embeddings'
        )
        ap.add_argument('--types', default='memory_fact,l2_scene,l0_utterance', help='Comma-separated entity types')
        ap.add_argument('--batch-size', type=int, default=64)
        ap.add_argument('--max-per-type', type=int, default=None)
        ap.add_argument('--model-dir', default=None)
        a = ap.parse_args(argv[2:])
        cfg = config(create=False)
        if a.model_dir:
            cfg = {**cfg, 'embedding_model_dir': a.model_dir}
        emb = sem_vec.get_default_embedder(cfg)
        if emb is None:
            print(
                'error: CPU ONNX embedding model not found (set REENG_EMBED_MODEL_DIR, config.json embedding_model_dir '
                'or --model-dir; default ~/.cache/reeng/models/bge-small-zh-v1.5)',
                file=sys.stderr,
            )
            return 2
        etypes = [t.strip() for t in a.types.split(',') if t.strip()]
        con = db()
        try:
            res = sem_vec.sync_embeddings(
                con,
                emb,
                entity_types=etypes,
                batch_size=a.batch_size,
                max_items_per_type=a.max_per_type,
            )
        finally:
            con.close()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if cmd == 'proactive':
        from semantic import proactive_copilot as sem_pro

        ap = argparse.ArgumentParser(prog='reeng_ingest.py proactive', description='Proactive Memory Copilot CLI')
        ap.add_argument('subcmd', choices=('morning', 'evening', 'check-meeting', 'feed'))
        ap.add_argument('--date', default=None)
        ap.add_argument('--app', dest='app_name', default='')
        ap.add_argument('--title', dest='window_title', default='')
        ap.add_argument('--kind', dest='trigger_kind', default='all')
        ap.add_argument('--limit', type=int, default=20)
        ap.add_argument('--cooldown-min', type=int, default=45)
        ap.add_argument('--force', action='store_true')
        ap.add_argument('--dry-run', action='store_true')
        ap.add_argument('--config', dest='pro_cfg', default=os.path.join(ROOT, 'proactive.json'))
        a = ap.parse_args(argv[2:])
        cfg = rq.load_ro_config(CONFIG_PATH)
        if a.subcmd == 'feed':
            con_ro = rq.open_ro(DB_PATH)
            try:
                res = sem_pro.query_proactive_feed(con_ro, trigger_kind=a.trigger_kind, limit=a.limit, cfg=cfg)
            finally:
                con_ro.close()
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        pcfg: dict = {}
        if a.pro_cfg and os.path.isfile(a.pro_cfg):
            with open(a.pro_cfg, encoding='utf-8-sig') as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                pcfg = loaded
        con = db()
        try:
            if a.subcmd == 'morning':
                res = sem_pro.run_morning_radar(
                    con, date=a.date, channels_cfg=pcfg, force=a.force, dry_run=a.dry_run, cfg=cfg
                )
            elif a.subcmd == 'evening':
                res = sem_pro.run_evening_report(
                    con, date=a.date, channels_cfg=pcfg, force=a.force, dry_run=a.dry_run, cfg=cfg
                )
            else:
                res = sem_pro.trigger_pre_meeting_brief(
                    con,
                    app_name=a.app_name,
                    window_title=a.window_title,
                    cooldown_min=a.cooldown_min,
                    channels_cfg=pcfg,
                    dry_run=a.dry_run,
                    cfg=cfg,
                )
        finally:
            con.close()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if cmd == 'twin':
        ap = argparse.ArgumentParser(prog='reeng_ingest.py twin')
        ap.add_argument(
            'subcmd', choices=('refresh-persona', 'persona', 'memory', 'draft', 'propose', 'approve', 'reject', 'audit')
        )
        ap.add_argument('--q', '--prompt', dest='prompt', default='')
        ap.add_argument('--tier', default=None)
        ap.add_argument('--action-type', dest='action_type', default='draft_reply')
        ap.add_argument('--action-id', dest='action_id', default=None)
        ap.add_argument('--payload', default='{}')
        ap.add_argument('--reason', default='')
        ap.add_argument('--status', default=None)
        ap.add_argument('--tz', choices=('display', 'utc', 'local'), default='display')
        a = ap.parse_args(argv[2:])
        if a.subcmd in ('persona', 'memory', 'draft', 'audit'):
            cfg = rq.load_ro_config(CONFIG_PATH)
            con_ro = rq.open_ro(DB_PATH)
            try:
                if a.subcmd == 'persona':
                    res = sem_twin.load_persona_profile(con_ro, tz_mode=a.tz, cfg=cfg)
                elif a.subcmd == 'memory':
                    res = sem_twin.build_three_layer_memory(con_ro, query=a.prompt, tz_mode=a.tz, cfg=cfg)
                elif a.subcmd == 'draft':
                    res = sem_twin.draft_reply_as_twin(con_ro, a.prompt or 'recent focus', tz_mode=a.tz, cfg=cfg)
                else:
                    res = sem_twin.query_action_audit(con_ro, status=a.status, tier=a.tier, tz_mode=a.tz, cfg=cfg)
            finally:
                con_ro.close()
            print(json.dumps(res, ensure_ascii=False))
            return 0

        payload_obj: dict = {}
        if a.subcmd == 'propose':
            try:
                payload_obj = json.loads(a.payload)
            except ValueError as exc:
                print(f'error: invalid --payload JSON: {exc}', file=sys.stderr)
                return 2
            if not isinstance(payload_obj, dict):
                print('error: --payload must be a JSON object', file=sys.stderr)
                return 2
        elif a.subcmd in ('approve', 'reject') and not a.action_id:
            print('error: --action-id required', file=sys.stderr)
            return 2

        con_rw = db()
        try:
            cfg = config(create=False)
            if a.subcmd == 'refresh-persona':
                res = sem_twin.refresh_persona_profile(con_rw, tz_mode=a.tz, cfg=cfg)
            elif a.subcmd == 'propose':
                res = sem_twin.propose_action(
                    con_rw, tier=(a.tier or 'T1_DRAFT_LOCAL'), action_type=a.action_type,
                    payload=payload_obj, reason=a.reason, requested_by='cli',
                )
            else:
                res = sem_twin.decide_action(con_rw, a.action_id, decision=a.subcmd, reason=a.reason, actor='cli_user')
        finally:
            con_rw.close()
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if cmd == 'vault':
        ap = argparse.ArgumentParser(prog='reeng_ingest.py vault')
        ap.add_argument('subcmd', choices=('export', 'verify', 'restore'))
        ap.add_argument('path', help='Vault directory path')
        ap.add_argument('--db', dest='db_path', default=None, help='Override reeng.db path')
        ap.add_argument('--no-db', action='store_true', help='Skip DB parity check in verify')
        ap.add_argument('--target-db', default=None, help='Destination SQLite DB path for restore')
        ap.add_argument('--target-media', default=None, help='Destination media directory for restore')
        ap.add_argument('--format', dest='table_format', choices=('auto', 'parquet', 'jsonl.gz'), default='auto')
        ap.add_argument('--include-media', action='store_true')
        ap.add_argument('--encrypt-passphrase', default=None)
        ap.add_argument('--encrypt-key-file', default=None)
        ap.add_argument('--l0-only', action='store_true')
        ap.add_argument('--since', default=None)
        ap.add_argument('--no-replay-events', action='store_true')
        ap.add_argument('--no-rebuild-fts', action='store_true')
        ap.add_argument('--overwrite', action='store_true')
        a = ap.parse_args(argv[2:])
        passphrase = a.encrypt_passphrase
        if not passphrase and a.encrypt_key_file:
            with open(a.encrypt_key_file, encoding='utf-8') as kf:
                passphrase = kf.read().strip()
        if a.subcmd == 'export':
            res = svault.export_vault(
                a.db_path or DB_PATH,
                a.path,
                table_format=a.table_format,
                include_media=a.include_media,
                media_root=MEDIA_DIR,
                encrypt_passphrase=passphrase,
                l0_only=a.l0_only,
                since_iso=a.since,
                overwrite=a.overwrite,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get('ok') else 1
        if a.subcmd == 'verify':
            cmp_db = None if a.no_db else (a.db_path or DB_PATH)
            res = svault.verify_vault(
                a.path,
                db_path=cmp_db,
                encrypt_passphrase=passphrase,
                verify_rows=True,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get('ok') else 1
        if not a.target_db:
            print('error: --target-db required for vault restore', file=sys.stderr)
            return 2
        res = svault.restore_vault(
            a.path,
            a.target_db,
            target_media_dir=a.target_media,
            encrypt_passphrase=passphrase,
            replay_events=not a.no_replay_events,
            rebuild_fts=not a.no_rebuild_fts,
            overwrite=a.overwrite,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get('ok') else 1
    if cmd == 'recompute':
        ap = argparse.ArgumentParser(prog='reeng_ingest.py recompute')
        ap.add_argument('subcmd', choices=('plan', 'run', 'rollback', 'status'))
        ap.add_argument('run_id', nargs='?', default=None)
        ap.add_argument('--profile', default=None)
        ap.add_argument('--model', dest='llm_model', default=None)
        ap.add_argument('--llm-url', dest='llm_url', default=None)
        ap.add_argument('--backend-tag', dest='llm_backend_tag', default=None)
        ap.add_argument('--prompt-ver', dest='prompt_ver', default=None)
        ap.add_argument('--l1-rule-ver', dest='l1_rule_ver', default=None)
        ap.add_argument(
            '--layers', default=None, help='Comma-separated: l1,l2,l3,twin,fts (plan also: asr,ocr,diarize)'
        )
        ap.add_argument('--date', action='append', dest='dates', default=None)
        ap.add_argument('--scene', action='append', dest='scenes', default=None)
        ap.add_argument('--since', default=None)
        ap.add_argument('--force', action='store_true')
        ap.add_argument('--no-llm', action='store_true')
        ap.add_argument('--limit', type=int, default=None)
        ap.add_argument('--tz', choices=('display', 'utc', 'local'), default='display')
        a = ap.parse_args(argv[2:])
        if a.subcmd in ('plan', 'run'):
            try:
                a.layers = sem_recompute.parse_layers(a.layers, to_run=a.subcmd == 'run')
            except ValueError as exc:
                ap.error(str(exc))
        overrides = {
            'llm_model': a.llm_model,
            'llm_url': a.llm_url,
            'llm_backend_tag': a.llm_backend_tag,
            'prompt_ver': a.prompt_ver,
            'l1_rule_ver': a.l1_rule_ver,
        }
        if a.subcmd in ('plan', 'status'):
            cfg = rq.load_ro_config(CONFIG_PATH)
            con_ro = rq.open_ro(DB_PATH)
            try:
                if a.subcmd == 'plan':
                    res = sem_recompute.plan_recompute(
                        con_ro,
                        profile_name=a.profile,
                        profile_overrides=overrides,
                        layers=a.layers,
                        dates=a.dates,
                        scene_ids=a.scenes,
                        since_date=a.since,
                        force=a.force,
                        limit=a.limit,
                        tz_mode=a.tz,
                        cfg=cfg,
                    )
                else:
                    res = sem_recompute.list_recompute_runs(con_ro, limit=a.limit or 20)
            finally:
                con_ro.close()
            print(json.dumps(res, ensure_ascii=False))
            return 0
        con_rw = db()
        try:
            cfg = config(create=False)
            if a.subcmd == 'run':
                res = sem_recompute.execute_recompute(
                    con_rw,
                    profile_name=a.profile,
                    profile_overrides=overrides,
                    layers=a.layers,
                    dates=a.dates,
                    scene_ids=a.scenes,
                    since_date=a.since,
                    force=a.force,
                    limit=a.limit,
                    allow_llm=not a.no_llm,
                    pending_dir=screen_source().pending_dir,
                    tz_mode=a.tz,
                    cfg=cfg,
                )
            else:
                if not a.run_id:
                    print('error: run_id required for recompute rollback', file=sys.stderr)
                    return 2
                res = sem_recompute.rollback_recompute(con_rw, a.run_id)
        finally:
            con_rw.close()
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get('ok') else 1
    if cmd == 'worker':
        ap = argparse.ArgumentParser(prog='reeng_ingest.py worker')
        ap.add_argument('--once', action='store_true')
        ap.add_argument('--max-jobs', type=int, default=10)
        ap.add_argument('--poll-sec', type=float, default=15.0)
        ap.add_argument('--no-llm', action='store_true')
        a = ap.parse_args(argv[2:])
        cfg = config(create=False)
        res = sem_worker.run_worker_loop(
            db,
            lock_path=os.path.join(ROOT, 'semantic_worker.lock'),
            once=a.once,
            max_jobs=a.max_jobs,
            poll_sec=a.poll_sec,
            allow_llm=not a.no_llm,
            pending_dir=screen_source().pending_dir,
            cfg=cfg,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0
    con = db()
    try:
        if cmd == 'clock':
            off = measure_win_clock(con)
            print(json.dumps({'win_offset_ms': off}))
        elif cmd == 'backfill-pcm':
            print(json.dumps(backfill_pcm_sha256(con)))
        elif cmd == 'source-sync':
            res = source_sync(con)
            log('source-sync ' + json.dumps(res, ensure_ascii=False)[:4000])
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'screen-reredact':
            res = rss.reredact_screen_spans(con)
            log('screen-reredact ' + json.dumps(res))
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'ocr-enrich':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py ocr-enrich')
            ap.add_argument('--limit', type=int, default=50)
            ap.add_argument('--apps', default=None, help='Comma-separated exe names')
            ap.add_argument('--min-score', type=float, default=rocr.DEFAULT_MIN_SCORE)
            ap.add_argument('--backfill-snap', action='store_true')
            ap.add_argument('--reprocess', action='store_true')
            a = ap.parse_args(argv[2:])
            apps = [x.strip() for x in a.apps.split(',') if x.strip()] if a.apps else None
            res = rocr.enrich_screen_spans(
                con, apps=apps, limit=a.limit, min_score=a.min_score,
                reprocess=a.reprocess, backfill_snap=a.backfill_snap,
                cfg=config(create=False), pending_dir=screen_source().pending_dir,
            )
            log('ocr-enrich ' + json.dumps(res, ensure_ascii=False))
            if res.get('missing'):
                print(f"warning: ocr-enrich skipped: {res['missing']}", file=sys.stderr)
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'diarize-backfill':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py diarize-backfill')
            ap.add_argument('--media-id', default=None)
            ap.add_argument('--device', default=None)
            ap.add_argument('--limit', type=int, default=None)
            ap.add_argument('--force', action='store_true')
            a = ap.parse_args(argv[2:])
            res = rdi.backfill_media_diarization(
                con, media_id=a.media_id, device_id=a.device, limit=a.limit, force=a.force,
                decode_fn=decode, pending_dir=screen_source().pending_dir,
            )
            log('diarize-backfill ' + json.dumps(res, ensure_ascii=False))
            if res.get('missing'):
                print(f"warning: diarize-backfill skipped: {res['missing']}", file=sys.stderr)
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'diarize-win-cluster':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py diarize-win-cluster')
            ap.add_argument(
                '--date', action='append', dest='dates', default=None, help='Display-tz date YYYY-MM-DD (repeatable)'
            )
            ap.add_argument('--days', type=int, default=None, help='Cluster each of the last N full days')
            ap.add_argument('--dry-run', action='store_true')
            ap.add_argument('--link-threshold', type=float, default=rdi.DEFAULT_WIN_CLUSTER_LINK_THRESHOLD)
            ap.add_argument('--min-size', type=int, default=rdi.DEFAULT_WIN_CLUSTER_MIN_SIZE)
            ap.add_argument('--join-threshold', type=float, default=rdi.DEFAULT_WIN_CLUSTER_JOIN_THRESHOLD)
            a = ap.parse_args(argv[2:])
            res = {'ok': True, 'days': [
                run_win_cluster_day(con, d, dry_run=a.dry_run, link_threshold=a.link_threshold,
                                    min_size=a.min_size, join_threshold=a.join_threshold)
                for d in _win_cluster_dates(a.dates, a.days)
            ]}
            log('diarize-win-cluster ' + json.dumps(res, ensure_ascii=False)[:4000])
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'diarize-win':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py diarize-win')
            ap.add_argument('--days', type=float, default=None, help='Look back N days (bypasses watermark)')
            ap.add_argument('--max-chunks', type=int, default=120)
            ap.add_argument('--force', action='store_true')
            ap.add_argument('--no-watermark', action='store_true')
            ap.add_argument('--all-voiceprints', action='store_true')
            ap.add_argument('--init-watermark', action='store_true',
                            help='Advance settings.win_diarize_max_id to current max sp:<id> after backfill')
            a = ap.parse_args(argv[2:])
            since_ms = (now_ms() - int(a.days * 86_400_000)) if a.days is not None else None
            src = screen_source()
            res = rdi.diarize_source_utterances(
                con,
                source=src,
                max_chunks=a.max_chunks,
                since_ms=since_ms,
                force=a.force,
                use_watermark=not a.no_watermark,
                known_only=not a.all_voiceprints,
                decode_fn=decode,
            )
            sel = rdi._source_lines(src)
            if a.init_watermark and sel:
                cur_max = con.execute(
                    f"SELECT MAX({sel[2]}) FROM l0_utterances WHERE {' AND '.join(sel[0])}", sel[1]
                ).fetchone()[0]
                if cur_max is not None:
                    prev_wm = int(rdi._get_setting(con, rdi.WIN_DIARIZE_WM_KEY, '0') or '0')
                    final_wm = max(prev_wm, int(cur_max))
                    rdi._set_setting(con, rdi.WIN_DIARIZE_WM_KEY, str(final_wm))
                    con.commit()
                    res['max_id'] = final_wm
            log('diarize-win ' + json.dumps(res, ensure_ascii=False))
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'rebuild-fts':
            res = rfts.rebuild_fts(con)
            res['l2_fts'] = sem_schema.rebuild_l2_fts(con)
            res['facts_fts'] = sem_schema.rebuild_facts_fts(con)
            log('rebuild-fts ' + json.dumps(res))
            print(json.dumps(res))
        elif cmd == 'l3-distill':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py l3-distill')
            ap.add_argument('--days', type=int, default=30)
            ap.add_argument('--scene', action='append', dest='scenes', default=None)
            ap.add_argument('--force', action='store_true')
            ap.add_argument('--no-llm', action='store_true')
            a = ap.parse_args(argv[2:])
            llm = None
            if not a.no_llm:
                from semantic.llm_client import InklingClient
                llm = InklingClient(cfg=config(create=False))
            res = sem_l3.distill_l3_memory(con, since_days=a.days, scene_ids=a.scenes, llm_client=llm, force=a.force)
            log('l3-distill ' + json.dumps(res, ensure_ascii=False))
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'l3-cleanup':
            ap = argparse.ArgumentParser(
                prog='reeng_ingest.py l3-cleanup',
                description='Retire facts of deleted scenes and stale rerun facts, undo cross-scene supersedes '
                            'edges the current rules reject and restore their victims, archive polluted vocab. '
                            'Back up reeng.db first.',
            )
            ap.add_argument('--apply', action='store_true', help='write changes (default is a dry run)')
            ap.add_argument('--dry-run', action='store_true', help='report only (the default)')
            ap.add_argument('--scene', action='append', dest='scenes', default=None, help='limit to these scenes')
            ap.add_argument('--requeue-scene', action='append', dest='requeue', default=None,
                            help='queue L2 (then L3) again for this scene')
            a = ap.parse_args(argv[2:])
            res = sem_l3.cleanup_stale_facts(
                con, dry_run=a.dry_run or not a.apply, scene_ids=a.scenes, requeue_scene_ids=a.requeue,
            )
            counts = {k: v for k, v in res.items() if not isinstance(v, list)}
            log('l3-cleanup ' + json.dumps(counts, ensure_ascii=False))
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'l2-active-repair':
            ap = argparse.ArgumentParser(
                prog='reeng_ingest.py l2-active-repair',
                description='List scenes with two active base L2 extractions; with --apply keep the one matching the '
                            'scene type and distill its facts again. Back up reeng.db first.',
            )
            ap.add_argument('--apply', action='store_true', help='write changes (default is a dry run)')
            ap.add_argument('--scene', action='append', dest='scenes', default=None, help='limit to these scenes')
            a = ap.parse_args(argv[2:])
            res = sem_db.repair_active_l2(con, dry_run=not a.apply, scene_ids=a.scenes)
            log(f"l2-active-repair dry_run={res['dry_run']} scenes={len(res['scenes'])}")
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'speaker-claims':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py speaker-claims')
            ap.add_argument('--discover', action='store_true')
            ap.add_argument('--auto-apply', action='store_true')
            ap.add_argument('--days', type=int, default=30)
            ap.add_argument('--status', default='pending')
            ap.add_argument('--approve', default=None)
            ap.add_argument('--reject', default=None)
            ap.add_argument('--revert', default=None, help='undo an approved/auto_applied claim back to pending')
            ap.add_argument('--target-ref', default=None)
            ap.add_argument('--score', action='store_true', help='Re-score pending claims (presence, directory)')
            ap.add_argument('--backtest', action='store_true', help='Score decided claims read-only vs the decision')
            a = ap.parse_args(argv[2:])
            if a.score:
                res = sem_claim.sem_score.score_pending_claims(con)
            elif a.backtest:
                res = sem_claim.sem_score.backtest(con)
            elif a.approve:
                res = sem_claim.resolve_speaker_claim(con, a.approve, approve=True, target_speaker_ref=a.target_ref)
            elif a.reject:
                res = sem_claim.resolve_speaker_claim(con, a.reject, approve=False)
            elif a.revert:
                res = sem_claim.revert_speaker_claim(con, a.revert)
            elif a.discover:
                res = sem_claim.discover_speaker_claims(con, days=a.days, auto_apply=a.auto_apply)
            else:
                res = sem_claim.query_speaker_claims(con, status=a.status)
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'people-sync':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py people-sync')
            ap.add_argument('--dry-run', action='store_true', help='Read all DingTalk spans, write nothing, report')
            ap.add_argument('--full', action='store_true', help='Drop all mentions and re-read every span')
            ap.add_argument('--max-spans', type=int, default=sem_people.MAX_SPANS_PER_SYNC)
            ap.add_argument('--sample', type=int, default=30, help='Random directory rows in the dry-run report')
            ap.add_argument('--lookup', default=None, help='Print directory rows for a real name or nickname')
            ap.add_argument('--set', nargs=3, metavar=('KIND', 'SUBJECT', 'VALUE'), default=None,
                            help='Record a decision: spelling WRONG RIGHT | nickname_owner NICK REAL | '
                                 'link NAME spk:REF | status NAME departed[:YYYY-MM-DD]')
            ap.add_argument('--unset', nargs=2, metavar=('KIND', 'SUBJECT'), default=None)
            ap.add_argument('--overrides', action='store_true', help='List recorded decisions')
            a = ap.parse_args(argv[2:])
            if a.set:
                res = sem_people.set_override(con, *a.set)
            elif a.unset:
                res = sem_people.set_override(con, a.unset[0], a.unset[1], None)
            elif a.overrides:
                res = {'ok': True, 'overrides': sem_people.load_overrides(con)}
            elif a.lookup:
                res = {'ok': True, 'people': sem_people.lookup_person(con, a.lookup)}
            else:
                res = sem_people.sync_people(con, dry_run=a.dry_run, full=a.full, max_spans=a.max_spans,
                                             sample=a.sample if a.dry_run else 0)
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'team-minutes':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py team-minutes')
            ap.add_argument('--date', default=None)
            ap.add_argument('--scene', action='append', dest='scenes', default=None)
            ap.add_argument('--promote', default=None, help='Promote a scene_id to L2_shareable_derivative')
            ap.add_argument('--format', choices=('markdown', 'dingtalk_doc'), default='markdown')
            ap.add_argument('--tz', choices=('display', 'utc', 'local'), default='display')
            ap.add_argument('--json', action='store_true', dest='as_json')
            a = ap.parse_args(argv[2:])
            if a.promote:
                res = sem_collab.promote_scene_shareable(con, a.promote)
                print(json.dumps(res, ensure_ascii=False))
            else:
                res = sem_collab.export_team_minutes(
                    con, scene_ids=a.scenes, date=a.date, fmt=a.format, tz_mode=a.tz, cfg=config(create=False),
                )
                print(json.dumps(res, ensure_ascii=False) if a.as_json else res['markdown'])
        elif cmd == 'brief':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py brief')
            ap.add_argument('kind', choices=('pre-meeting', 'morning', 'daily', 'weekly'))
            ap.add_argument('--person', default=None)
            ap.add_argument('--project', default=None)
            ap.add_argument('--date', default=None)
            ap.add_argument('--days', type=int, default=None)
            ap.add_argument('--tz', choices=('display', 'utc', 'local'), default='display')
            ap.add_argument('--json', action='store_true', dest='as_json')
            a = ap.parse_args(argv[2:])
            cfg = config(create=False)
            if a.kind == 'pre-meeting':
                res = sem_collab.generate_pre_meeting_brief(
                    con, person=a.person, project=a.project, days=a.days or 30, tz_mode=a.tz, cfg=cfg,
                )
            elif a.kind == 'morning':
                res = sem_collab.generate_morning_radar(con, date=a.date, tz_mode=a.tz, cfg=cfg)
            else:
                eff_days = a.days if a.days is not None else (7 if a.kind == 'weekly' else 1)
                res = sem_collab.generate_daily_report(con, date=a.date, days=eff_days, tz_mode=a.tz, cfg=cfg)
            print(json.dumps(res, ensure_ascii=False) if a.as_json else res['markdown'])
        elif cmd == 'vocab-review':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py vocab-review')
            ap.add_argument('--candidate', default=None)
            ap.add_argument('--action', choices=('approve', 'reject', 'pin', 'archive'), default='approve')
            ap.add_argument('--canonical', default=None)
            ap.add_argument('--surface', default=None)
            ap.add_argument('--export', default=None, help='Export hotwords JSON path')
            a = ap.parse_args(argv[2:])
            out = {}
            if a.candidate:
                out['review'] = sem_collab.review_vocab_candidate(
                    con, a.candidate, action=a.action, canonical_term=a.canonical, surface_variant=a.surface,
                )
            if a.export is not None or not a.candidate:
                out['export'] = sem_collab.export_approved_hotwords(con, output_path=a.export or None)
            print(json.dumps(out, ensure_ascii=False))
        elif cmd == 'semantic-run':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py semantic-run')
            ap.add_argument('--date', action='append', dest='dates', default=None)
            ap.add_argument('--days', type=int, default=2)
            ap.add_argument('--no-llm', action='store_true')
            ap.add_argument('--max-jobs', type=int, default=20)
            ap.add_argument('--tz', choices=('display', 'utc', 'local'), default='display')
            a = ap.parse_args(argv[2:])
            cfg = config(create=False)
            lock = sem_worker._take_worker_lock(os.path.join(ROOT, 'semantic_worker.lock'))
            if lock is None:
                print(json.dumps({'ok': True, 'skipped': 'another worker instance is already running'}))
                return 0
            with lock:
                l1_res = sem_worker.schedule_l1_windows(
                    con, dates=a.dates, days=a.days, tz_mode=a.tz, cfg=cfg,
                    llm_client=None, enqueue_l2=True,
                )
                w_res = sem_worker.run_worker_once(
                    con, max_jobs=a.max_jobs, allow_llm=not a.no_llm,
                    pending_dir=screen_source().pending_dir, cfg=cfg, tz_mode=a.tz,
                )
            out = {'ok': True, 'l1': l1_res, 'worker': w_res}
            log('semantic-run ' + json.dumps({'l1_scenes': l1_res['total_scenes'], 'worker_done': w_res['done']}))
            print(json.dumps(out, ensure_ascii=False))
        elif cmd == 'override':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py override')
            ap.add_argument('op_type')
            ap.add_argument('--scene', dest='scene_id', default=None)
            ap.add_argument('--payload', required=True)
            ap.add_argument('--override-id', default=None)
            a = ap.parse_args(argv[2:])
            res = sem_db.apply_user_override(
                con, op_type=a.op_type, target_scene_id=a.scene_id,
                payload=json.loads(a.payload), origin_device='cli', override_id=a.override_id,
            )
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'sensor-import':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py sensor-import')
            ap.add_argument('kind', choices=('spans', 'recorder', 'watch'))
            ap.add_argument('source_path')
            ap.add_argument('--device', default=None)
            ap.add_argument('--label', default=None)
            ap.add_argument('--device-kind', default='linux_desktop')
            ap.add_argument('--adapter', default=hypr_sns.ADAPTER_NAME)
            ap.add_argument('--clock-offset-ms', type=int, default=0)
            ap.add_argument('--limit', type=int, default=None)
            ap.add_argument('--dry-run', action='store_true')
            a = ap.parse_args(argv[2:])
            if a.kind == 'spans':
                with open(a.source_path, encoding='utf-8') as sf:
                    raw_text = sf.read().strip()
                if raw_text.startswith('['):
                    spans = json.loads(raw_text)
                else:
                    spans = [json.loads(ln) for ln in raw_text.splitlines() if ln.strip()]
                res = hypr_sns.ingest_sensor_spans(
                    con,
                    spans,
                    device_id=a.device or hypr_sns.DEFAULT_DEVICE_ID,
                    device_label=a.label or hypr_sns.DEFAULT_DEVICE_LABEL,
                    device_kind=a.device_kind,
                    source_adapter=a.adapter,
                )
            elif a.kind == 'recorder':
                cfg_now = config(create=False)
                res = edge_sns.import_recorder_dir(
                    con,
                    a.source_path,
                    device_id=a.device or 'recorder_1',
                    device_label=a.label or 'Voice Recorder',
                    tz_offset_min=int(cfg_now.get('display_utc_offset_min', 480)),
                    clock_offset_ms=a.clock_offset_ms,
                    dry_run=a.dry_run,
                    limit=a.limit,
                )
            else:
                res = edge_sns.import_watch_bundle(con, a.source_path, dry_run=a.dry_run)
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'scout-import':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py scout-import')
            ap.add_argument('rcap_path', nargs='?', default=None, help='Path to a .rcap v1 bundle')
            ap.add_argument('--validate-only', action='store_true', help='Only validate archive integrity & schema')
            ap.add_argument('--dry-run', action='store_true')
            ap.add_argument('--no-audio', action='store_true', help='Skip audio track ASR ingestion')
            ap.add_argument('--run-ocr', action='store_true', help='Run CPU RapidOCR on UIA-sparse frames')
            ap.add_argument('--ocr-min-cjk', type=int, default=40)
            ap.add_argument('--ocr-limit', type=int, default=200)
            ap.add_argument('--clock-offset-ms', type=int, default=None)
            ap.add_argument('--trace', default=None, help='Query workflow trace for an imported session_id')
            a = ap.parse_args(argv[2:])
            if a.trace:
                res = scout_imp.query_scout_trace(con, a.trace)
            elif not a.rcap_path:
                print('error: rcap_path is required unless --trace <session_id> is given', file=sys.stderr)
                return 2
            elif a.validate_only:
                res = scout_imp.validate_rcap_archive(a.rcap_path)
            else:
                res = scout_imp.import_rcap_bundle(
                    con,
                    a.rcap_path,
                    media_root=MEDIA_DIR,
                    dry_run=a.dry_run,
                    ingest_audio=not a.no_audio,
                    run_ocr=a.run_ocr,
                    ocr_min_a11y_cjk=a.ocr_min_cjk,
                    ocr_limit=a.ocr_limit,
                    clock_offset_override_ms=a.clock_offset_ms,
                    pending_dir=screen_source().pending_dir,
                )
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get('ok', True) else 1
        elif cmd == 'speaker-rename':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py speaker-rename')
            ap.add_argument('speaker_ref')
            ap.add_argument('display_name')
            ap.add_argument('--bind-raw', action='append', default=None)
            ap.add_argument('--self', action='store_true', dest='is_self')
            a = ap.parse_args(argv[2:])
            res = sem_db.rename_speaker(
                con, a.speaker_ref, a.display_name, bind_raw_keys=a.bind_raw, is_self=a.is_self,
            )
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'speaker-unbind':
            ap = argparse.ArgumentParser(prog='reeng_ingest.py speaker-unbind')
            ap.add_argument('raw_speaker_key', help='alias key to drop, e.g. mobile:iphone:2 or wincl:25')
            ap.add_argument('--expect-ref', default=None, help='refuse unless the key is bound to this speaker_ref')
            a = ap.parse_args(argv[2:])
            res = sem_db.unbind_speaker_alias(con, a.raw_speaker_key, expected_ref=a.expect_ref)
            print(json.dumps(res, ensure_ascii=False))
        elif cmd == 'file':
            # file <path> [--device iphone] [--adapter slack_voice_memo] [--ref slack:F..] [--upload-ms N]
            #             [--title T] [--meta JSON]
            opts = {}
            side = argv[2] + '.json'                  # sidecar written by the pusher: avoids shell quoting
            if os.path.exists(side):
                with open(side, encoding='utf-8') as f:
                    opts.update(json.load(f))
            opts.update({argv[i][2:]: argv[i + 1] for i in range(3, len(argv) - 1, 2) if argv[i].startswith('--')})
            if isinstance(opts.get('meta'), dict):
                opts['meta'] = json.dumps(opts['meta'], ensure_ascii=False)
            measure_win_clock(con)
            res = ingest_file(con, argv[2], opts.get('device', 'iphone'), opts.get('adapter', 'inbox_file'),
                              opts.get('ref'), title=opts.get('title'),
                              upload_utc_ms=int(opts['upload-ms']) if opts.get('upload-ms') else None,
                              manifest=json.loads(opts['meta']) if opts.get('meta') else None, hint=opts.get('hint'))
            res['reply'] = reply_text(con, res)
            if os.path.dirname(os.path.abspath(argv[2])).lower() == os.path.abspath(INBOX_DIR).lower():
                for p in (argv[2], side):             # the inbox is only a hand-off; media/ keeps the original
                    with contextlib.suppress(OSError):
                        os.remove(p)
            print('RESULT ' + json.dumps(res))
        elif cmd == 'retime':
            # retime <slack:F..|med_..> <start time in the person's zone, e.g. "12-04 15:30">
            res = retime(con, argv[2], ' '.join(argv[3:]))
            row = con.execute('SELECT duration_ms, start_ms FROM media WHERE media_id=?', (res['media_id'],)).fetchone()
            dur = row['duration_ms'] // 1000
            res['reply'] = (f"已改到 {fmt_local(row['start_ms'])}–{fmt_local(row['start_ms'] + dur * 1000)[-8:]}"
                            f"（{config()['display_tz_label']}，按你给的开始时间，±2 分钟）")
            print('RESULT ' + json.dumps(res))
        elif cmd == 'seen':
            # seen <ref> ... -> the refs already ingested
            refs = argv[2:]
            placeholders = ','.join('?' * len(refs))
            done = [r['source_ref'] for r in con.execute(
                f"SELECT source_ref FROM ingest_batches WHERE status='ready' AND source_ref IN ({placeholders})",
                refs)] if refs else []
            print('SEEN ' + json.dumps(done))
        elif cmd == 'status':
            def q(s):
                return con.execute(s).fetchone()[0]

            status_out = {
                'batches_ready': q("SELECT COUNT(*) FROM ingest_batches WHERE status='ready'"),
                'batches_failed': q("SELECT COUNT(*) FROM ingest_batches WHERE status='failed'"),
                'media': q('SELECT COUNT(*) FROM media'), 'utterances': q('SELECT COUNT(*) FROM l0_utterances'),
                'screen_spans': q('SELECT COUNT(*) FROM l0_screen_spans'),
                'screen_frames': q("SELECT COUNT(*) FROM l0_screen_spans WHERE capture_kind='frame'"),
                'screen_rapidocr': q(
                    "SELECT COUNT(*) FROM l0_screen_spans WHERE json_extract(meta_json, '$.rapidocr_done') = 1"
                ),
                'screen_ui': q("SELECT COUNT(*) FROM l0_screen_spans WHERE capture_kind='ui_event'"),
                'utterances_with_tags': q(
                    "SELECT COUNT(*) FROM l0_utterances WHERE (lang IS NOT NULL AND lang != '') "
                    "OR (emotion IS NOT NULL AND emotion != '')"
                ),
                'utterances_mobile_diarized': q(
                    "SELECT COUNT(*) FROM l0_utterances WHERE speaker_ref LIKE 'spk:mobile:%'"
                ),
                'utterances_win_diarized': con.execute(
                    "SELECT COUNT(*) FROM l0_utterances WHERE source_adapter = ? AND speaker_ref != 'spk:unknown'",
                    (screen_source().utterance_adapter,),
                ).fetchone()[0],
                'speaker_voiceprints': q('SELECT COUNT(*) FROM speaker_voiceprints'),
                'fts_utterances': q('SELECT COUNT(*) FROM l0_utterances_fts'),
                'fts_screen': q('SELECT COUNT(*) FROM l0_screen_fts'),
                'reference_clock': q("SELECT value FROM settings WHERE key='reference_clock'"),
                'screen_source': screen_source().name,
                'source_sync': json.loads(
                    q(f"SELECT COALESCE((SELECT value FROM settings WHERE key='{SOURCE_SYNC_KEY}'), 'null')")
                ),
                'win_diarize': json.loads(
                    q("SELECT COALESCE((SELECT value FROM settings WHERE key='win_diarize_last_json'), 'null')")
                ),
                'clock': [
                    dict(r)
                    for r in con.execute(
                        'SELECT device_id, at_utc_ms, offset_ms, uncertainty_ms, method '
                        'FROM clock_observations ORDER BY obs_id DESC LIMIT 5'
                    )
                ],
            }
            if rfts.has_table(con, 'l1_scenes'):
                status_out['scenes'] = q("SELECT COUNT(*) FROM l1_scenes WHERE lifecycle != 'tombstoned'")
                status_out['l2_extractions'] = q('SELECT COUNT(*) FROM l2_extractions WHERE is_active = 1')
                status_out['jobs_queued'] = q("SELECT COUNT(*) FROM job_queue WHERE status IN ('queued', 'deferred')")
            if rfts.has_table(con, 'memory_facts'):
                status_out['memory_facts_active'] = q("SELECT COUNT(*) FROM memory_facts WHERE status = 'active'")
                status_out['memory_edges'] = q('SELECT COUNT(*) FROM memory_edges')
                status_out['speaker_claims_pending'] = q(
                    "SELECT COUNT(*) FROM speaker_claim_candidates WHERE status = 'pending'"
                )
                status_out['vocab_approved'] = q(
                    "SELECT COUNT(*) FROM vocab_candidates WHERE status IN ('approved', 'pinned')"
                )
            if rfts.has_table(con, 'twin_action_audit'):
                status_out['twin_personas'] = q('SELECT COUNT(*) FROM twin_persona_profile')
                status_out['twin_actions_pending'] = q(
                    "SELECT COUNT(*) FROM twin_action_audit WHERE status = 'pending_approval'"
                )
                status_out['twin_actions_executed'] = q(
                    "SELECT COUNT(*) FROM twin_action_audit WHERE status = 'executed'"
                )
                status_out['twin_actions_blocked'] = q(
                    "SELECT COUNT(*) FROM twin_action_audit WHERE status = 'blocked'"
                )
            if rfts.has_table(con, 'l1_screen_spans'):
                status_out['l1_screen_spans'] = q('SELECT COUNT(*) FROM l1_screen_spans')
            if rfts.has_table(con, 'l0_ui_actions'):
                status_out['ui_actions'] = q('SELECT COUNT(*) FROM l0_ui_actions')
            if rfts.has_table(con, 'recompute_runs'):
                status_out['recompute_runs'] = q('SELECT COUNT(*) FROM recompute_runs')
            from semantic import semantic_vec as sem_vec

            # Where the data and the local models were looked for, so a missing variable shows up here
            embed_dir = sem_vec.resolve_embedding_model_dir(config(create=False))
            models = {  # name: (path, found, variable that sets it)
                'ocr_model_dir': (rocr.DEFAULT_MODEL_DIR, rocr.model_dir_ready(),
                                  'REENG_OCR_MODEL_DIR'),
                'speaker_model': (rdi.DEFAULT_SPEAKER_MODEL, os.path.isfile(rdi.DEFAULT_SPEAKER_MODEL),
                                  'REENG_SPEAKER_MODEL'),
                'embed_model_dir': (embed_dir, embed_dir is not None, 'REENG_EMBED_MODEL_DIR'),
            }
            status_out['paths'] = {'data_root': ROOT, 'db': DB_PATH, **{k: v[0] for k, v in models.items()}}
            status_out['models_missing'] = [k for k, (_, found, _) in models.items() if not found]
            for k in status_out['models_missing']:
                where = models[k][0] or 'in none of the usual places'
                print(f'warning: {k} not found ({where}); set {models[k][2]}', file=sys.stderr)
            print(json.dumps(status_out, ensure_ascii=False))
        else:
            print(__doc__)
            return 2
    finally:
        con.close()
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
