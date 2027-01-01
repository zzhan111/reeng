"""proactive_meeting_watcher.py — Windowless WIN foreground meeting watcher for auto Pre-Meeting Briefs.

Designed for Windows Task Scheduler (`ReEng Meeting Watcher`, AtLogOn via pythonw.exe):
- Single-instance lock (`proactive_watcher.lock`).
- Uses pure-stdlib `ctypes` Win32 APIs (`GetForegroundWindow`, `GetWindowTextW`, `QueryFullProcessImageNameW`)
  at 4-second poll intervals (<0.1% CPU, 0 MiB VRAM).
- Debounces 2 consecutive polls to ignore Alt-Tab flashes, then triggers `proactive_copilot.trigger_pre_meeting_brief`
  with 45-minute per-target cooldown and privacy-safe delivery.
"""
from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (
    _HERE,
    os.path.abspath(os.path.join(_HERE, '..', '..', 'core', 'ingest')),
    os.path.abspath(os.path.join(_HERE, '..', '..', 'core')),
):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_ingest as ri
from semantic import proactive_copilot as pro
from semantic import worker as sem_worker

CONFIG_JSON = (
    os.environ.get('REENG_PROACTIVE_CONFIG')
    or os.environ.get('RECALL_PROACTIVE_CONFIG')
    or os.path.join(ri.ROOT, 'proactive.json')
)
LOCK_PATH = os.path.join(ri.ROOT, 'proactive_watcher.lock')
LOG_PATH = os.path.join(ri.ROOT, 'logs', 'proactive_watcher.log')


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def _write_log(payload: dict) -> None:
    line = f'{_iso_now()} {json.dumps(payload, ensure_ascii=False)}'
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as fh:
            fh.write(line + '\n')
    except OSError:
        pass
    if '--verbose' in sys.argv:
        print(line, flush=True)


def _load_config() -> dict:
    if not os.path.isfile(CONFIG_JSON):
        return {'win_toast': sys.platform == 'win32', 'webhooks': []}
    try:
        with open(CONFIG_JSON, encoding='utf-8-sig') as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {'win_toast': sys.platform == 'win32', 'webhooks': []}


def get_win_foreground_window() -> tuple[str, str]:
    """Return `(process_exe_name, window_title)` for the current Win32 foreground window."""
    if sys.platform != 'win32':
        return '', ''
    from ctypes import wintypes as w

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    # Without these, ctypes reads every return value as a 32-bit int and truncates 64-bit handles
    for fn, res, args in (
        (user32.GetForegroundWindow, w.HWND, []),
        (user32.GetWindowTextLengthW, ctypes.c_int, [w.HWND]),
        (user32.GetWindowTextW, ctypes.c_int, [w.HWND, w.LPWSTR, ctypes.c_int]),
        (user32.GetWindowThreadProcessId, w.DWORD, [w.HWND, ctypes.POINTER(w.DWORD)]),
        (kernel32.OpenProcess, w.HANDLE, [w.DWORD, w.BOOL, w.DWORD]),
        (kernel32.QueryFullProcessImageNameW, w.BOOL, [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]),
        (kernel32.CloseHandle, w.BOOL, [w.HANDLE]),
    ):
        fn.restype, fn.argtypes = res, args
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return '', ''
    length = user32.GetWindowTextLengthW(hwnd)
    title = ''
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()

    pid = w.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    app_name = ''
    if pid.value:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if hproc:
            try:
                pbuf = ctypes.create_unicode_buffer(512)
                psize = w.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(psize)):
                    app_name = os.path.basename(pbuf.value)
            finally:
                kernel32.CloseHandle(hproc)
    return app_name, title


def main() -> int:
    once = '--once' in sys.argv
    dry_run = '--dry-run' in sys.argv
    lock = sem_worker._take_worker_lock(LOCK_PATH)
    if lock is None:
        _write_log({'ok': True, 'event': 'skipped_lock_held'})
        return 0
    sem_worker.set_below_normal_priority()
    try:
        if not os.path.exists(ri.DB_PATH):
            # without a database every brief would be empty: stop instead of polling forever
            _write_log({'ok': False, 'event': 'missing_database', 'db_path': ri.DB_PATH,
                        'error': 'ReEng database not found (set REENG_DATA to the data directory)'})
            return 1
        pcfg = _load_config()
        wcfg = pcfg.get('meeting_watcher') if isinstance(pcfg.get('meeting_watcher'), dict) else {}
        poll_sec = max(2.0, float(wcfg.get('poll_sec', 4.0)))
        cooldown_min = max(5, int(wcfg.get('cooldown_min', 45)))
        debounce_polls = max(1, int(wcfg.get('debounce_polls', 2)))
        _write_log({
            'ok': True,
            'event': 'starting',
            'poll_sec': poll_sec,
            'cooldown_min': cooldown_min,
            'debounce_polls': debounce_polls,
        })

        last_key = ('', '')
        streak = 0
        cfg = ri.config(create=False)

        while True:
            try:
                app_name, title = get_win_foreground_window()
                cur_key = (app_name.lower(), title)
                if app_name and title and cur_key == last_key:
                    streak += 1
                else:
                    last_key = cur_key
                    streak = 1 if (app_name and title) else 0

                if streak == debounce_polls or (once and app_name and title):
                    # Quick pre-filter before touching SQLite
                    probe = pro.detect_meeting_context(app_name, title)
                    if probe.get('is_meeting'):
                        pcfg = _load_config()
                        con = ri.db()
                        try:
                            res = pro.trigger_pre_meeting_brief(
                                con,
                                app_name=app_name,
                                window_title=title,
                                cooldown_min=cooldown_min,
                                channels_cfg=pcfg,
                                dry_run=dry_run,
                                cfg=cfg,
                            )
                        finally:
                            con.close()
                        if res.get('triggered'):
                            disp = res.get('dispatch') or {}
                            _write_log({
                                'ok': True,
                                'event': 'brief_dispatched',
                                'dispatch_id': disp.get('dispatch_id'),
                                'app_name': app_name,
                                'status': disp.get('status'),
                            })
            except Exception as exc:  # noqa: BLE001
                _write_log({'ok': False, 'event': 'poll_error', 'error': str(exc)[:240]})

            if once:
                break
            time.sleep(poll_sec)
        return 0
    finally:
        with contextlib.suppress(OSError):
            lock.close()


if __name__ == '__main__':
    sys.exit(main())
