"""proactive_digest.py — Windowless scheduled runner for 09:00 Morning Radar & 18:30 Evening Report.

Designed for Windows Task Scheduler (`ReEng Morning Radar` at 09:00 & `ReEng Evening Report` at 18:30, both in the
display time zone: a trigger set in the machine's own zone fires at another hour, so give its StartBoundary the
offset, as in `2026-12-24T09:00:00+08:00`):
- Loads delivery channels from `<REENG_DATA>/proactive.json` (defaults to Windows Toast + Feed).
- Idempotent per calendar day (safe against retries / wake-from-sleep).
- Logs status metadata only (never logs report content or webhook secrets).
"""
from __future__ import annotations

import argparse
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

CONFIG_JSON = (
    os.environ.get('REENG_PROACTIVE_CONFIG')
    or os.environ.get('RECALL_PROACTIVE_CONFIG')
    or os.path.join(ri.ROOT, 'proactive.json')
)
LOG_PATH = os.path.join(ri.ROOT, 'logs', 'proactive.log')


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


def load_proactive_config() -> dict:
    if not os.path.isfile(CONFIG_JSON):
        return {'win_toast': sys.platform == 'win32', 'webhooks': []}
    with open(CONFIG_JSON, encoding='utf-8-sig') as fh:
        obj = json.load(fh)
    return obj if isinstance(obj, dict) else {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog='proactive_digest.py')
    ap.add_argument('mode', choices=('morning', 'evening'))
    ap.add_argument('--date', default=None)
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--verbose', action='store_true')
    args = ap.parse_args(argv)

    t0 = time.monotonic()
    con = None
    try:
        pcfg = load_proactive_config()
        cfg = ri.config(create=False)
        con = ri.db()
        if args.mode == 'morning':
            res = pro.run_morning_radar(
                con,
                date=args.date,
                channels_cfg=pcfg,
                force=args.force,
                dry_run=args.dry_run,
                cfg=cfg,
            )
        else:
            res = pro.run_evening_report(
                con,
                date=args.date,
                channels_cfg=pcfg,
                force=args.force,
                dry_run=args.dry_run,
                cfg=cfg,
            )
    except Exception as exc:  # noqa: BLE001
        _write_log(
            {'ok': False, 'mode': args.mode, 'error': str(exc)[:240], 'took_ms': int((time.monotonic() - t0) * 1000)}
        )
        return 1
    finally:
        if con is not None:
            con.close()

    disp = res.get('dispatch') or {}
    _write_log({
        'ok': bool(res.get('ok')),
        'mode': args.mode,
        'triggered': bool(res.get('triggered')),
        'reason': res.get('reason'),
        'dispatch_id': disp.get('dispatch_id'),
        'status': disp.get('status'),
        'took_ms': int((time.monotonic() - t0) * 1000),
    })
    return 1 if disp.get('status') == 'failed' else 0


if __name__ == '__main__':
    sys.exit(main())
