"""vault_backup.py — Windowless daily ReEng Sovereign Vault v1 backup & rotation job.

Designed for Windows Task Scheduler (`ReEng Daily Vault`, daily at 03:30 via pythonw.exe):
- Exports `reeng.db` strictly read-only (`?mode=ro`) to `<REENG_DATA>/vaults/daily-YYYY-MM-DD`.
- Verifies manifest file SHA-256s, immutable `events.jsonl`, and table row counts immediately.
- Retains the latest N daily vaults (default 14) and prunes older daily directories cleanly.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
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
from vault import sovereign_vault as svault

VAULTS_DIR = (
    os.environ.get('REENG_VAULTS_DIR')
    or os.environ.get('RECALL_VAULTS_DIR')
    or os.path.join(ri.ROOT, 'vaults')
)
RETAIN_DAYS = int(
    os.environ.get('REENG_VAULT_RETAIN_DAYS')
    or os.environ.get('RECALL_VAULT_RETAIN_DAYS')
    or '14'
)
LOG_PATH = os.path.join(ri.ROOT, 'logs', 'vault_backup.log')


def _iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def _write_log(payload: dict) -> None:
    line = f'{_iso_now()} {json.dumps(payload, ensure_ascii=False)}'
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass
    if '--verbose' in sys.argv:
        print(line, flush=True)


def run_backup(*, retain: int = RETAIN_DAYS) -> dict:
    t0 = time.monotonic()
    cfg = ri.config(create=False)
    tz_off = int(cfg.get('display_utc_offset_min', 480))
    tz = dt.timezone(dt.timedelta(minutes=tz_off))
    day_tag = dt.datetime.now(tz).strftime('%Y-%m-%d')
    out_dir = os.path.join(VAULTS_DIR, f'daily-{day_tag}')
    os.makedirs(VAULTS_DIR, exist_ok=True)

    try:
        exp = svault.export_vault(
            ri.DB_PATH,
            out_dir,
            table_format='auto',
            include_media=False,
            overwrite=True,
        )
        ver = svault.verify_vault(out_dir, db_path=None, verify_rows=True)
        pruned: list[str] = []
        if ver.get('ok'):
            daily_dirs = sorted(
                d for d in os.listdir(VAULTS_DIR)
                if d.startswith('daily-') and os.path.isdir(os.path.join(VAULTS_DIR, d))
            )
            while len(daily_dirs) > max(1, int(retain)):
                old = daily_dirs.pop(0)
                shutil.rmtree(os.path.join(VAULTS_DIR, old), ignore_errors=True)
                pruned.append(old)
        return {
            'ok': bool(exp.get('ok') and ver.get('ok')),
            'vault_dir': out_dir,
            'table_format': exp.get('table_format'),
            'total_rows': exp.get('total_rows', 0),
            'events_count': exp.get('events_count', 0),
            'files_checked': ver.get('files_checked', 0),
            'verify_errors': ver.get('errors') or [],
            'unexported_tables': exp.get('unexported_tables') or {},
            'pruned': pruned,
            'took_ms': int((time.monotonic() - t0) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            'ok': False, 'vault_dir': out_dir, 'error': str(exc)[:300], 'took_ms': int((time.monotonic() - t0) * 1000),
        }


def main() -> int:
    res = run_backup()
    _write_log(res)
    return 0 if res.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
