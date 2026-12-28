"""selftest_overlap.py — acceptance self-test for the time chain, using a throwaway database.

Builds two fake "iPhone memos" from a stretch of WIN microphone audio that has speech, as a different
microphone would hear it (band-limited, quieter, noisy), and ingests them:
  1. export: tagged with a share time 10 min after it ended (what Voice Memos' share sheet does); must be
     found in WIN's mic by audio alone and placed within 100 ms of the truth;
  2. live: tagged with its true UTC start (WIN file time minus WIN's SNTP offset); the match must measure
     the iPhone clock as ~0 (minus the tag's sub-second truncation), within 100 ms.
Also reports how close its lines land to Screenpipe's lines for the same sound.
Prints numbers only, no transcript text.

    python adapters\\screenpipe\\selftest_overlap.py [--keep]      (on WIN, with Screenpipe recording)

REENG_DATA must point at the deployment's data directory: its config.json says where Screenpipe is. The test
itself runs in a fresh temporary directory.
"""
import datetime as dt
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
# core/ingest in the repo; once deployed, reeng_ingest.py sits two levels up next to adapters/
for _p in (os.path.join(_HERE, '..', '..', 'core', 'ingest'), os.path.join(_HERE, '..', '..'),
           os.path.join(_HERE, '..')):
    if os.path.isdir(_p):
        sys.path.insert(0, os.path.abspath(_p))
import reeng_query as rq

DEPLOY_CFG = rq.load_ro_config()       # read before REENG_DATA moves to the throwaway root below
TEST_ROOT = tempfile.mkdtemp(prefix='reeng-selftest-')
os.environ['REENG_DATA'] = TEST_ROOT
import reeng_ingest as ri
import screen_source as ssrc

from screenpipe import client as spc
from screenpipe import source as sp_source

src = sp_source.ScreenpipeSource(DEPLOY_CFG)
ssrc.use(src)

con = ri.db()
win_off = ri.measure_win_clock(con)
print(json.dumps({'sntp_win_offset_ms': win_off}))

# pick a transcribed WIN mic chunk from yesterday with a full minute of neighbours
tok = spc.auth_token(src.cfg)


def sql(q):
    return spc.raw_sql(q, src.cfg, tok)


rows = sql(
    "SELECT c.file_path fp, SUM(length(t.transcription)) n "
    "FROM audio_chunks c JOIN audio_transcriptions t ON t.audio_chunk_id=c.id "
    "WHERE c.file_path LIKE '%(input)%' AND date(c.timestamp,'-5 hours') IN ('2026-12-03','2026-12-04') "
    "GROUP BY c.id ORDER BY n DESC LIMIT 30"
)
names = sorted(os.listdir(src.audio_dir))
pick, best = None, -1.0
for r in rows:                                       # loudest of the most-transcribed chunks
    base = os.path.basename(r['fp'].replace('\\', '/'))
    if base not in names:
        continue
    i = names.index(base)
    seq = [n for n in names[i:i + 6] if (sp_source.recording_start_ms(n) or (0, ''))[1] == 'input'][:4]
    if len(seq) < 4:
        continue
    lvl = float(np.sqrt(np.mean(ri.decode(os.path.join(src.audio_dir, seq[0])) ** 2)))
    if lvl > best:
        pick, best = seq, lvl
if not pick:
    sys.exit('no suitable stretch found')


def ts_of(name):
    return sp_source.recording_start_ms(name)[0]


t0_win = ts_of(pick[0])
span_ms = ts_of(pick[-1]) + 30_000 - t0_win
track = np.zeros(int(span_ms / 1000 * ri.SR), dtype=np.float32)
for n in pick:
    s = ri.decode(os.path.join(src.audio_dir, n))
    a = int((ts_of(n) - t0_win) / 1000 * ri.SR)
    track[a:a + len(s)] = s[: max(0, len(track) - a)]


def make_memo(name, lead_ms, tag_utc_ms, live, seed):
    """A memo as a phone near the speaker would record it, tagged like Voice Memos does.
    live: mvhd modified = created + duration (file written while recording); else written at once (export)."""
    memo_len_ms = min(span_ms - lead_ms - 5_000, 100_000)
    seg = track[int(lead_ms / 1000 * ri.SR): int((lead_ms + memo_len_ms) / 1000 * ri.SR)]
    rms = float(np.sqrt(np.mean(seg ** 2))) + 1e-9
    seg = seg * (0.05 / rms)                                  # about -26 dBFS
    seg = (seg + np.random.default_rng(seed).normal(0, 0.05 * 0.05, len(seg))).astype(np.float32)
    raw = os.path.join(TEST_ROOT, name + '.f32')
    seg.tofile(raw)
    out = os.path.join(TEST_ROOT, name + '.m4a')
    ct = dt.datetime.fromtimestamp(tag_utc_ms // 1000, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000000Z')
    r = subprocess.run([ri.FFMPEG or ri._tool('ffmpeg'), '-v', 'error', '-y', '-f', 'f32le', '-ar', '16000',
                        '-ac', '1', '-i', raw,
                        '-af', 'highpass=f=180,lowpass=f=6500', '-ar', '48000', '-c:a', 'aac', '-b:a', '64k',
                        '-metadata', f'creation_time={ct}', out], capture_output=True)
    if r.returncode:
        sys.exit(r.stderr.decode()[:300])
    if live:
        with open(out, 'rb') as f:
            data = bytearray(f.read())
        i = data.find(b'mvhd')
        created = struct.unpack('>I', data[i + 8:i + 12])[0] if data[i + 4] == 0 else None
        assert created is not None, 'mvhd v1 not expected from ffmpeg'
        struct.pack_into('>I', data, i + 12, created + memo_len_ms // 1000)
        with open(out, 'wb') as f:
            f.write(bytes(data))
    return out


checks = {}

# case 1, export: shared 10 minutes after it ended; the tag says nothing about the start.
true1 = t0_win + 3_100 - win_off
memo = make_memo('export_memo', 3_100, true1 + 100_000 + 600_000, live=False, seed=3)
res = ri.ingest_file(con, memo, 'iphone', 'selftest', 'selftest:export', title='export')
print(json.dumps(res))
checks['export_found_by_audio'] = res.get('start_source') == 'audio_match:win_mic'
checks['export_start_error_ms'] = res and int(ri.dt.datetime.fromisoformat(res['start_utc']).timestamp() * 1000) - true1

# case 2, live: tagged with its true start (1 s resolution) -> also measures the iPhone clock
true2 = t0_win + 7_400 - win_off
sub_second = true2 % 1000
memo = make_memo('live_memo', 7_400, true2, live=True, seed=7)
res2 = ri.ingest_file(con, memo, 'iphone', 'selftest', 'selftest:live', title='live')
print(json.dumps(res2))
checks['live_tag_kind'] = res2.get('tag_kind')
checks['live_iphone_offset_ms'] = res2.get('device_offset_ms')
checks['live_expected_offset_ms (tag truncation)'] = -sub_second

# line alignment of the live memo against Screenpipe, numbers only
mine = [r_['start_ms'] for r_ in con.execute("SELECT u.start_ms FROM l0_utterances u JOIN media m "
                                              "ON u.audio_ref_json LIKE '%' || m.media_id || '%' WHERE m.title='live' "
                                              'ORDER BY u.start_ms')]
sp = (
    [it['start_ms'] for it in src.live_utterances(con, mine[0] - 30_000, mine[-1] + 30_000)
     if it['channel'] == 'mic']
    if mine else []
)
d = sorted(min(abs(m - s) for s in sp) for m in mine) if (mine and sp) else []
checks.update({'live_lines': len(mine), 'screenpipe_lines_nearby': len(sp),
               'nearest_line_gap_ms_p50': d[len(d) // 2] if d else None})
print(json.dumps(checks))
ok = (checks['export_found_by_audio'] and abs(checks['export_start_error_ms']) <= 100
      and checks['live_tag_kind'] == 'live' and checks['live_iphone_offset_ms'] is not None
      and abs(checks['live_iphone_offset_ms'] + sub_second) <= 100)
print('SELFTEST', 'PASS' if ok else 'FAIL')
con.close()
if '--keep' in sys.argv:
    print('kept', TEST_ROOT)
else:
    shutil.rmtree(TEST_ROOT, ignore_errors=True)
