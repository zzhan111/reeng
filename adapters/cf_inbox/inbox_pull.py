"""inbox_pull.py: WIN side of the always-on inbox (Cloudflare Worker + R2, see edge/inbox).

One round: ask the inbox for work; for each new recording download it, fuse it with reeng_ingest (time,
SenseVoice transcription, unified timeline), and report the result so the status page shows it (the inbox then
deletes its copy). Start times typed on the status page are applied to recordings already fused.
After the inbox, each round also runs one sync round of the screen source (config.json screen_source; none
by default), then matches new WIN screen-source lines to known voices and OCRs screenshots of Chinese apps.
Task Scheduler runs a round every 5 minutes while someone is signed in (pythonw: no window). Idle cost: one
HTTPS request. Rounds never overlap (lock file). Logs numbers only, never transcript text.

    pythonw inbox_pull.py               one round (what the scheduled task runs)
    python  inbox_pull.py --verbose     one round, saying what it does
Config: <REENG_DATA>/inbox.json  {"url": "https://reeng-inbox.<sub>.workers.dev", "win_key": "..."}
"""
import contextlib
import json
import os
import shutil
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.abspath(os.path.join(_HERE, '..', '..', 'core', 'ingest'))):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import reeng_ingest as ri

CFG_PATH = os.path.join(ri.ROOT, 'inbox.json')
LOCK_PATH = os.path.join(ri.ROOT, 'inbox_pull.lock')
TRIES_PATH = os.path.join(ri.ROOT, 'inbox_tries.json')
MAX_TRIES = 3
VERBOSE = '--verbose' in sys.argv
EXT = {'audio/x-m4a': '.m4a', 'audio/m4a': '.m4a', 'audio/mp4': '.m4a', 'audio/aac': '.aac', 'audio/mpeg': '.mp3',
       'audio/mp3': '.mp3', 'audio/wav': '.wav', 'audio/x-wav': '.wav', 'audio/x-caf': '.caf', 'audio/ogg': '.ogg',
       'audio/webm': '.webm', 'video/mp4': '.mp4', 'video/quicktime': '.mov'}


def say(msg):
    ri.log('inbox: ' + msg)                    # also printed; pythonw has no console, so that goes nowhere


def api(cfg, method, path, body=None, timeout=60):
    req = urllib.request.Request(cfg['url'].rstrip('/') + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={'Authorization': 'Bearer ' + cfg['win_key'],
                                          'Content-Type': 'application/json', 'User-Agent': 'reeng-inbox-pull/1'})
    return urllib.request.urlopen(req, timeout=timeout)


def take_lock():
    f = open(LOCK_PATH, 'a+')  # noqa: SIM115  # kept open for process lifetime to hold file lock
    f.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f                                   # released when the process exits


def asr_ready():
    u = urllib.parse.urlparse(ri.ASR_URL)
    try:
        socket.create_connection((u.hostname, u.port or 80), 2).close()
        return True
    except OSError:
        return False


def summary(con, ref=None, media_id=None):
    row = con.execute('SELECT m.media_id, m.start_ms, m.duration_ms, m.start_source, m.start_uncertainty_ms, '
                      'b.batch_id FROM media m JOIN ingest_batches b ON b.batch_id=m.batch_id WHERE '
                      + ('b.source_ref=?' if ref else 'm.media_id=?') + " AND b.status='ready'",
                      (ref or media_id,)).fetchone()
    if not row:
        return None
    lines = con.execute('SELECT COUNT(*) FROM l0_utterances WHERE ingest_batch_id=?', (row['batch_id'],)).fetchone()[0]
    unc = row['start_uncertainty_ms']
    return {'start': row['start_ms'], 'end': row['start_ms'] + row['duration_ms'], 'lines': lines,
            'source': row['start_source'], 'unc': unc if unc is not None and unc < 3_600_000 else ''}


def ingest(cfg, con, it, ref):
    done = summary(con, ref=ref)
    if done:                                   # fused earlier; only the report back was lost
        return done
    if ri.staged_busy(con, ref):                # being ingested right now: don't download it again
        raise ri.IngestBusy(f'{ref} is being ingested right now; next round')
    ext = EXT.get((it.get('ct') or '').lower(), '.m4a')
    os.makedirs(ri.INBOX_DIR, exist_ok=True)
    path = os.path.join(ri.INBOX_DIR, f"cf_{it['id']}{ext}")
    with api(cfg, 'GET', f"/api/file/{it['id']}", timeout=300) as r, open(path + '.part', 'wb') as f:
        shutil.copyfileobj(r, f, 1 << 20)
    if os.path.getsize(path + '.part') != int(it.get('size') or -1):
        os.remove(path + '.part')
        raise RuntimeError('download incomplete')
    os.replace(path + '.part', path)
    try:
        res = ri.ingest_file(con, path, it.get('device') or 'iphone', 'cf_inbox', ref, title=it.get('name'),
                             upload_utc_ms=int(it['received']),
                             manifest={'inbox_id': it['id'], 'name': it.get('name'), 'device': it.get('device')},
                             hint=it.get('hint') or None)
    finally:
        if os.path.exists(path):
            os.remove(path)
    s = summary(con, media_id=res['media_id']) if 'media_id' in res else summary(con, ref=ref)
    if s is None:
        raise RuntimeError('ingest finished without a result: ' + json.dumps(res)[:200])
    if 'device_offset_ms' in res:
        s['offset'] = res['device_offset_ms']
    return s


def run():
    if not os.path.exists(CFG_PATH):
        say(f'no {CFG_PATH}')
        return 2
    with open(CFG_PATH, encoding='utf-8') as f:
        cfg = json.load(f)
    try:
        with api(cfg, 'GET', '/api/queue', timeout=30) as r:
            items = json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        say(f'inbox unreachable: {e}')
        return 1
    if not items:
        if VERBOSE:
            print('nothing to do')
        return 0
    if not asr_ready():
        say(f'{len(items)} waiting, but SenseVoice is not up yet; next round')
        return 0
    con = ri.db()
    try:
        ri.measure_win_clock(con)
        try:
            with open(TRIES_PATH, encoding='utf-8') as f:
                tries = json.load(f)
        except (OSError, ValueError):
            tries = {}
        for it in sorted(items, key=lambda x: x['id']):
            iid, ref, op = it['id'], 'cf:' + it['id'], it.get('op') or 'ingest'
            try:
                if op == 'retime' and summary(con, ref=ref):
                    ri.retime(con, ref, it.get('hint') or '')
                    s = summary(con, ref=ref)
                else:
                    s = ingest(cfg, con, it, ref)
                with api(cfg, 'POST', f'/api/done/{iid}',
                         {'state': 'fused', 'op': op, 'hint': it.get('hint') or '', 'summary': s}) as r:
                    r.read()
                tries.pop(iid, None)
                say(f"{iid} {op}: {s['lines']} lines, {s['source']}, {round((s['end'] - s['start']) / 1000)} s")
            except ri.IngestBusy as e:             # another process is on it: wait, it is not a failed try
                say(f'{iid} {op}: {e}')
            except Exception as e:  # noqa: BLE001
                con.rollback()                     # never hand a half-done transaction to the next item
                tries[iid] = tries.get(iid, 0) + 1
                say(f'{iid} {op} attempt {tries[iid]} failed: {e}')
                if tries[iid] >= MAX_TRIES:
                    try:
                        with api(cfg, 'POST', f'/api/done/{iid}',
                                 {'state': 'failed', 'op': op,
                                  'hint': it.get('hint') or '', 'error': str(e)[:300]}) as r:
                            r.read()
                        tries.pop(iid, None)
                    except (urllib.error.URLError, OSError):
                        pass
            with open(TRIES_PATH, 'w', encoding='utf-8') as f:
                json.dump(tries, f)
    finally:
        con.close()
    return 0


def _sync(name, fn):
    """Run one sync. One that fails (recorder down, database busy) waits for the next round and stops no other."""
    try:
        con = ri.db()
        try:
            return fn(con)
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001
        say(f'{name} skipped: {e}')
        return None


def main():
    lock = take_lock()                         # held until the process exits
    if lock is None:
        return 0                               # a round is already running (long recordings take minutes)
    with contextlib.suppress(AttributeError):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        rc = run()
    except Exception as e:  # noqa: BLE001  # the syncs below do not need the inbox
        say(f'round failed: {e}')
        rc = 1

    src = ri.screen_source()
    if src.name != 'none':
        res = _sync('source-sync', ri.source_sync) or {}
        r = res.get('transcripts')
        if r and r.get('error'):
            say(f'{src.name} transcripts skipped: {r["error"]}')
        elif r and (VERBOSE or r.get('batch_id') or r.get('skipped')):
            say(f'{src.name} transcripts: ' + (r.get('skipped') or ', '.join(
                f'{k} {r[k]}' for k in ('inserted', 'updated', 'retimed', 'deleted', 'max_id'))))
        sr = res.get('screen')
        if sr:
            fr = sr.get('frames') or {}
            ui = sr.get('ui_events') or {}
            if not sr.get('ok'):
                errs = [f"{k}={v['error']}" for k, v in (('frames', fr), ('ui_events', ui)) if v.get('error')]
                say(f'{src.name} screen warning: ' + ('; '.join(errs) or sr.get('error') or 'unknown failure'))
            if VERBOSE or any(part.get(k) for part in (fr, ui) for k in ('inserted', 'coalesced_existing')):
                say(f"{src.name} screen: frames +{fr.get('inserted', 0)} "
                    f"(coalesced {fr.get('coalesced_existing', 0)}), "
                    f"ui +{ui.get('inserted', 0)} (coalesced {ui.get('coalesced_existing', 0)})")

        wd = _sync('win-diarize', lambda con: ri.rdi.diarize_source_utterances(
            con, source=src, max_chunks=20, initial_lookback_hours=24.0))
        if wd and wd.get('missing'):
            say(f"win-diarize skipped: {wd['missing']}")
        elif wd and (VERBOSE or wd.get('assigned') or wd.get('deferred')):
            say(f"win-diarize: chunks {wd.get('chunks_processed', 0)}, assigned {wd.get('assigned', 0)}, "
                f"deferred {bool(wd.get('deferred', False))}")

    ocr = _sync('ocr-enrich', lambda con: ri.rocr.enrich_screen_spans(con, limit=10, pending_dir=src.pending_dir))
    if ocr and ocr.get('missing'):
        say(f"ocr-enrich skipped: {ocr['missing']}")
    elif VERBOSE and ocr and (ocr.get('enriched') or ocr.get('deferred')):
        say(f"ocr-enrich: enriched {ocr.get('enriched', 0)}, candidates {ocr.get('candidates', 0)}, "
            f"cjk +{ocr.get('total_new_cjk', 0)}")
    return rc


if __name__ == '__main__':
    sys.exit(main())
