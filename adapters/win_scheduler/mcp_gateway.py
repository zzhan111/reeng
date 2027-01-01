"""mcp_gateway.py — Windowless daemon launcher for ReEng Cloud Streamable HTTP MCP Gateway.

Designed for Windows Task Scheduler (`ReEng Cloud MCP Gateway`, AtLogOn via pythonw.exe):
- Single-instance lock (`mcp_gateway.lock`) prevents duplicate binds.
- Loads Bearer token and optional settings from `<REENG_DATA>/mcp_gateway.json` (never via CLI args).
- Runs strictly read-only (`profile='cloud'`, `mcp_only=True`, `allow_write=False`) on loopback `127.0.0.1:8766`.
- Logs lifecycle status only (never logs tokens, queries, or response bodies).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (
    _HERE,
    os.path.abspath(os.path.join(_HERE, '..', '..', 'core', 'ingest')),
    os.path.abspath(os.path.join(_HERE, '..', '..', 'core')),
):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_ingest as ri
from gateway import realtime_api as gw_rt
from gateway import reeng_mcp as gw_mcp
from semantic import worker as sem_worker

CONFIG_JSON = (
    os.environ.get('REENG_MCP_GATEWAY_CONFIG')
    or os.environ.get('RECALL_MCP_GATEWAY_CONFIG')
    or os.path.join(ri.ROOT, 'mcp_gateway.json')
)
LOCK_PATH = os.path.join(ri.ROOT, 'mcp_gateway.lock')
LOG_PATH = os.path.join(ri.ROOT, 'logs', 'mcp_gateway.log')
AUDIT_LOG_PATH = os.path.join(ri.ROOT, 'logs', 'mcp_audit.jsonl')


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


def _load_gateway_config() -> dict:
    if not os.path.isfile(CONFIG_JSON):
        return {}
    with open(CONFIG_JSON, encoding='utf-8-sig') as fh:
        obj = json.load(fh)
    return obj if isinstance(obj, dict) else {}


def main() -> int:
    lock = sem_worker._take_worker_lock(LOCK_PATH)
    if lock is None:
        _write_log({'ok': True, 'event': 'skipped_lock_held'})
        return 0
    try:
        gcfg = _load_gateway_config()
        tokens = gw_rt.load_auth_tokens(token_file=CONFIG_JSON if os.path.isfile(CONFIG_JSON) else None)
        if not tokens:
            _write_log({'ok': False, 'event': 'missing_mcp_token', 'config_path': CONFIG_JSON})
            return 2
        host = str(gcfg.get('host') or '127.0.0.1').strip()
        port = int(gcfg.get('port') or 8766)
        profile = str(gcfg.get('profile') or 'cloud').strip().lower()
        if profile != 'cloud':
            _write_log({'ok': False, 'event': 'refused_non_cloud_profile', 'profile': profile})
            return 2
        rate_limit_rpm = int(gcfg.get('rate_limit_rpm', 60))
        write_rate_limit_rpm = int(gcfg.get('write_rate_limit_rpm', 10))
        cloud_speaker_write = bool(gcfg.get('cloud_speaker_write', False))
        c_writes = gw_mcp._CLOUD_PERMITTED_WRITE_TOOLS if cloud_speaker_write else None
        allowed_origins = gcfg.get('allowed_origins')
        oauth_config = gcfg.get('oauth') if isinstance(gcfg.get('oauth'), dict) else None
        trusted_proxy_header = gw_rt.normalize_trusted_proxy_header(gcfg.get('trusted_proxy_header', 'none'))
        _write_log({
            'ok': True,
            'event': 'starting',
            'host': host,
            'port': port,
            'profile': profile,
            'mcp_only': True,
            'token_labels': sorted(tokens.keys()),
            'cloud_write_tools': sorted(c_writes) if c_writes else [],
            'rate_limit_rpm': rate_limit_rpm,
            'write_rate_limit_rpm': write_rate_limit_rpm,
            'oauth_label': (oauth_config or {}).get('label') if oauth_config else None,
            'trusted_proxy_header': trusted_proxy_header,
        })
        gw_rt.serve_realtime(
            ri.DB_PATH,
            host=host,
            port=port,
            config_path=ri.CONFIG_PATH,
            allow_write=False,
            auth_tokens=tokens,
            mcp_profile='cloud',
            mcp_only=True,
            mcp_cloud_write_tools=c_writes,
            audit_log_path=AUDIT_LOG_PATH,
            rate_limit_rpm=rate_limit_rpm,
            write_rate_limit_rpm=write_rate_limit_rpm,
            allowed_origins=allowed_origins if isinstance(allowed_origins, list) else None,
            oauth_config=oauth_config,
            trusted_proxy_header=trusted_proxy_header,
        )
        _write_log({'ok': True, 'event': 'stopped'})
        return 0
    except Exception as exc:  # noqa: BLE001
        _write_log({'ok': False, 'event': 'error', 'error': str(exc)[:300]})
        return 1
    finally:
        with contextlib.suppress(OSError):
            lock.close()


if __name__ == '__main__':
    sys.exit(main())
