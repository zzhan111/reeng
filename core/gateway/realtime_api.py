"""realtime_api.py — Pure-stdlib ThreadingHTTPServer + Streamable HTTP MCP + SSE + RFC 6455 WebSocket Gateway.

Exposes ReEng's Streamable HTTP MCP endpoint (`/mcp` with Bearer auth & cloud privacy profile),
`<250ms` `?mode=ro` Context Block Bus, full-duplex turn/barge-in bridge,
and fail-closed Digital Twin endpoints using only Python's standard library.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import http.server
import ipaddress
import json
import os
import secrets
import sqlite3
import struct
import threading
import time
import urllib.parse
from collections import deque
from typing import Any

import reeng_query as rq
from hyprland_sensor import hyprland_sensor as hypr_sensor
from semantic import digital_twin as twin
from semantic import proactive_copilot as pro
from semantic import recompute as sem_recompute
from semantic import semantic_db as sdb

from . import context_block as ctx_bus
from . import duplex_bridge as dpx
from . import oauth_shim
from . import reeng_mcp as r_mcp

try:
    from vault import sovereign_vault as svault
except ImportError:  # without numpy
    svault = None

_WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
_MAX_WS_PAYLOAD = 4 * 1024 * 1024
_MAX_HTTP_BODY = 2 * 1024 * 1024


def _opt_int(val: Any, default: int) -> int:
    return default if val is None else int(val)


def _opt_float(val: Any, default: float) -> float:
    return default if val is None else float(val)


def _opt_bool(body: dict[str, Any], key: str, default: bool) -> bool:
    return default if body.get(key) is None else sdb.strict_bool(body[key], key)


def _qs_int(qs: dict[str, list[str]], key: str, default: int) -> int:
    raw = (qs.get(key) or [''])[0].strip()
    return default if raw == '' else int(raw)


def _open_rw(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout=15000')
    con.execute('PRAGMA journal_mode=WAL')
    return con


def _ws_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key.strip() + _WS_GUID).encode('ascii')).digest()
    return base64.b64encode(digest).decode('ascii')


def _ws_encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack('!H', n))
    else:
        header.append(127)
        header.extend(struct.pack('!Q', n))
    return bytes(header) + payload


def _recv_exact(sock: Any, n: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < n:
        part = sock.recv(n - len(chunks))
        if not part:
            return None
        chunks.extend(part)
    return bytes(chunks)


def _ws_read_frame(sock: Any) -> tuple[bool, int, bool, bytes] | None:
    hdr = _recv_exact(sock, 2)
    if hdr is None:
        return None
    b1, b2 = hdr[0], hdr[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if ext is None:
            return None
        length = struct.unpack('!H', ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if ext is None:
            return None
        length = struct.unpack('!Q', ext)[0]
    if length > _MAX_WS_PAYLOAD:
        return (True, 0x8, masked, struct.pack('!H', 1009))
    mask_key = _recv_exact(sock, 4) if masked else b''
    if masked and mask_key is None:
        return None
    data = _recv_exact(sock, length) if length > 0 else b''
    if data is None:
        return None
    if masked and mask_key:
        data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
    return (fin, opcode, masked, data)


_MAX_MCP_SESSIONS = 256
_MAX_RATE_CLIENTS = 256
_CORS_ALLOW_METHODS = 'GET, POST, DELETE, OPTIONS'
_CORS_ALLOW_HEADERS = 'Content-Type, Authorization, X-API-Key, Accept, Mcp-Session-Id, MCP-Protocol-Version'
_CORS_EXPOSE_HEADERS = 'Mcp-Session-Id, MCP-Protocol-Version'
TRUSTED_PROXY_HEADERS = ('none', 'cf-connecting-ip', 'x-forwarded-for-rightmost')


def normalize_trusted_proxy_header(value: Any) -> str:
    """Validate the `trusted_proxy_header` setting; a wrong value must stop the gateway, not fall back silently."""
    norm = value.strip().lower() if isinstance(value, str) else None
    if norm not in TRUSTED_PROXY_HEADERS:
        raise ValueError(f'trusted_proxy_header must be one of {", ".join(TRUSTED_PROXY_HEADERS)}; got {value!r}')
    return norm


def _is_loopback(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    mapped = getattr(ip, 'ipv4_mapped', None)
    return ip.is_loopback or bool(mapped and mapped.is_loopback)


class ReEngRealtimeServer(http.server.ThreadingHTTPServer):
    """Threaded stdlib HTTP + Streamable HTTP MCP + SSE + WebSocket server for ReEng gateway."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        db_path: str,
        config_path: str | None = None,
        allow_write: bool = False,
        auth_token: str | None = None,
        auth_tokens: dict[str, str] | None = None,
        mcp_profile: str = 'local',
        mcp_only: bool = False,
        mcp_cloud_write_tools: set[str] | frozenset[str] | list[str] | None = None,
        audit_log_path: str | None = None,
        rate_limit_rpm: int = 0,
        write_rate_limit_rpm: int = 10,
        allowed_origins: set[str] | frozenset[str] | list[str] | None = None,
        oauth_config: dict[str, Any] | None = None,
        trusted_proxy_header: str = 'none',
    ) -> None:
        self.trusted_proxy_header = normalize_trusted_proxy_header(trusted_proxy_header)
        prof = str(mcp_profile or 'local').strip().lower()
        if prof == 'cloud' and allow_write:
            raise ValueError('cloud mcp_profile forbids allow_write=True')
        self.db_path = db_path
        self.config_path = config_path
        self.allow_write = bool(allow_write) if prof == 'local' else False
        tokens_map: dict[str, str] = {}
        if auth_token and str(auth_token).strip():
            tokens_map['default'] = str(auth_token).strip()
        if isinstance(auth_tokens, dict):
            for k, v in auth_tokens.items():
                ks = str(k or '').strip()
                vs = str(v or '').strip()
                if ks and vs:
                    tokens_map[ks] = vs
        self.auth_tokens: dict[str, str] = tokens_map
        self.auth_token = (auth_token or '').strip() or (next(iter(tokens_map.values())) if tokens_map else None)
        self.mcp_profile = prof
        self.mcp_only = bool(mcp_only)
        self.audit_log_path = audit_log_path
        self.rate_limit_rpm = max(0, int(rate_limit_rpm))
        self.write_rate_limit_rpm = max(0, int(write_rate_limit_rpm))
        self.allowed_origins = (
            frozenset(str(o).strip() for o in allowed_origins if str(o).strip())
            if allowed_origins is not None
            else None
        )
        self.oauth: oauth_shim.OAuthShim | None = None
        if isinstance(oauth_config, dict) and oauth_config.get('enabled', True):
            o_label = str(oauth_config.get('label') or '').strip()
            if o_label not in tokens_map:
                raise ValueError(f'oauth label {o_label!r} is not a configured token label')
            self.oauth = oauth_shim.OAuthShim(
                approver_label=o_label,
                approver_secret=tokens_map[o_label],
                public_base_url=oauth_config.get('public_base_url'),
                redirect_prefixes=oauth_config.get('redirect_prefixes'),
            )
        self._oauth_buckets: dict[str, deque[float]] = {}
        self.cfg = rq.load_ro_config(config_path)
        self.mcp_server = r_mcp.ReEngMCPServer(
            db_path,
            cfg=self.cfg,
            allow_write=self.allow_write,
            profile=self.mcp_profile,
            cloud_write_tools=mcp_cloud_write_tools,
        )
        self._mcp_lock = threading.Lock()
        self.mcp_sessions: dict[str, dict[str, Any]] = {}
        self.mcp_closed_sessions: deque[str] = deque(maxlen=512)
        self.mcp_audit_events: deque[dict[str, Any]] = deque(maxlen=200)
        self._rate_buckets: dict[str, deque[float]] = {}
        self._write_rate_buckets: dict[str, deque[float]] = {}
        self.engine = dpx.DuplexCopilotEngine(
            db_path,
            config_path=config_path,
            allow_write=self.allow_write,
        )
        super().__init__(server_address, _RealtimeHandler)

    def create_mcp_session(self, protocol_version: str) -> str:
        sid = secrets.token_hex(16)
        now = time.time()
        with self._mcp_lock:
            if len(self.mcp_sessions) >= _MAX_MCP_SESSIONS:
                oldest = min(self.mcp_sessions.items(), key=lambda kv: kv[1]['created_at'])[0]
                self.mcp_sessions.pop(oldest, None)
            self.mcp_sessions[sid] = {'created_at': now, 'protocol_version': protocol_version}
        return sid

    def close_mcp_session(self, sid: str) -> bool:
        with self._mcp_lock:
            if sid in self.mcp_closed_sessions:
                return False
            self.mcp_sessions.pop(sid, None)
            self.mcp_closed_sessions.append(sid)
            return True

    def is_mcp_session_closed(self, sid: str) -> bool:
        with self._mcp_lock:
            return sid in self.mcp_closed_sessions

    def get_mcp_session(self, sid: str) -> dict[str, Any] | None:
        with self._mcp_lock:
            info = self.mcp_sessions.get(sid)
            return dict(info) if info is not None else None

    def _check_bucket_limit(
        self,
        buckets: dict[str, deque[float]],
        limit_rpm: int,
        client_key: str,
        count: int = 1,
    ) -> tuple[bool, int]:
        if limit_rpm <= 0 or count <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - 60.0
        with self._mcp_lock:
            if len(buckets) >= _MAX_RATE_CLIENTS and client_key not in buckets:
                stale = [k for k, dq in buckets.items() if not dq or dq[-1] < cutoff]
                for k in stale:
                    buckets.pop(k, None)
                if len(buckets) >= _MAX_RATE_CLIENTS:
                    oldest_k = min(buckets.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)[0]
                    buckets.pop(oldest_k, None)
            bucket = buckets.setdefault(client_key, deque())
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) + count > limit_rpm:
                retry_after = max(1, int(60.0 - (now - bucket[0])) + 1) if bucket else 60
                return False, retry_after
            for _ in range(count):
                bucket.append(now)
            return True, 0

    def check_mcp_rate_limit(self, client_key: str) -> tuple[bool, int]:
        return self._check_bucket_limit(self._rate_buckets, self.rate_limit_rpm, client_key, count=1)

    def check_mcp_write_rate_limit(self, client_key: str, count: int = 1) -> tuple[bool, int]:
        return self._check_bucket_limit(self._write_rate_buckets, self.write_rate_limit_rpm, client_key, count=count)

    def record_mcp_audit(self, entry: dict[str, Any]) -> None:
        with self._mcp_lock:
            self.mcp_audit_events.append(entry)
            if self.audit_log_path:
                try:
                    parent = os.path.dirname(os.path.abspath(self.audit_log_path))
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(self.audit_log_path, 'a', encoding='utf-8') as fh:
                        fh.write(json.dumps(entry, ensure_ascii=False) + '\n')
                except OSError:
                    pass


def _oauth_error_page(err: str | None) -> str:
    return f'<!doctype html><meta charset="utf-8"><p>Invalid request: {html.escape(err or "")}</p>'


class _RealtimeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = 15.0

    def setup(self) -> None:
        super().setup()
        if self.connection is not None:
            self.connection.settimeout(self.timeout)

    def log_message(self, format: str, *args: Any) -> None:
        """Log nothing: request lines hold what the user searched for."""

    def _cors_origin(self) -> str | None:
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        origin = (self.headers.get('Origin') or '').strip()
        if not origin:
            return None
        if srv.allowed_origins is not None:
            if '*' in srv.allowed_origins:
                return '*'
            return origin if origin in srv.allowed_origins else None
        if srv.auth_token:
            return origin
        parsed_o = urllib.parse.urlparse(origin)
        if parsed_o.hostname in ('127.0.0.1', 'localhost', '::1'):
            return origin
        return None

    def _write_cors_headers(self) -> None:
        origin = self._cors_origin()
        if origin:
            self.send_header('Access-Control-Allow-Origin', origin)
            if origin != '*':
                self.send_header('Vary', 'Origin')
            self.send_header('Access-Control-Allow-Methods', _CORS_ALLOW_METHODS)
            self.send_header('Access-Control-Allow-Headers', _CORS_ALLOW_HEADERS)
            self.send_header('Access-Control-Expose-Headers', _CORS_EXPOSE_HEADERS)

    def _client_ip(self) -> str:
        """Rate-limit and audit key: the TCP peer, or the header the configured proxy on loopback overwrites."""
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        peer = str(self.client_address[0] if self.client_address else 'unknown')[:64]
        mode = srv.trusted_proxy_header
        if mode == 'none' or not _is_loopback(peer):
            return peer
        if mode == 'cf-connecting-ip':
            claimed = self.headers.get('CF-Connecting-IP') or ''
        else:
            # Tailscale serve/Funnel overwrites X-Forwarded-For; the rightmost entry is the one a proxy appended
            claimed = ','.join(self.headers.get_all('X-Forwarded-For') or []).split(',')[-1]
        try:
            return str(ipaddress.ip_address(claimed.strip()))
        except ValueError:
            return peer

    def _check_auth(self) -> bool:
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        # Fail closed: a server built without tokens (and without OAuth) rejects every request
        expected_map = srv.auth_tokens
        provided = ''
        auth_hdr = (self.headers.get('Authorization') or '').strip()
        if auth_hdr:
            parts = auth_hdr.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == 'bearer':
                provided = parts[1].strip()
        if not provided:
            provided = (self.headers.get('X-API-Key') or '').strip()
        matched_label: str | None = None
        if provided:
            for label, secret in expected_map.items():
                if oauth_shim.same_secret(provided, secret) and matched_label is None:
                    matched_label = label
        if matched_label is None and provided and srv.oauth is not None:
            matched_label = srv.oauth.verify_access(provided)
        if matched_label is not None:
            self._auth_client_label = matched_label
            return True
        challenge = 'Bearer realm="reeng-mcp"'
        if srv.oauth is not None:
            base = srv.oauth.base_url(self.headers.get('Host') or '')
            challenge += f', resource_metadata="{base}/.well-known/oauth-protected-resource"'
        self._send_json(
            401,
            {'ok': False, 'error': 'unauthorized'},
            extra_headers={'WWW-Authenticate': challenge},
            close=True,
        )
        return False

    def _send_html(self, status: int, page: str) -> None:
        body = page.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header(
            'Content-Security-Policy',
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _read_form(self) -> dict[str, str]:
        raw = self._read_raw_body().decode('utf-8', errors='replace')
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    def _handle_oauth_get(self, path: str, qs: dict[str, list[str]]) -> bool:
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        shim = srv.oauth
        if shim is None:
            return False
        base = shim.base_url(self.headers.get('Host') or '')
        if path in ('/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp'):
            self._send_json(200, shim.protected_resource_metadata(base), cors=True)
            return True
        if path == '/.well-known/oauth-authorization-server':
            self._send_json(200, shim.authorization_server_metadata(base), cors=True)
            return True
        if path == '/authorize':
            params = {k: v[0] for k, v in qs.items()}
            client, err = shim.check_authorize_request(params)
            if client is None:
                self._send_html(400, _oauth_error_page(err))
            else:
                self._send_html(200, shim.authorize_page(params, client_name=str(client.get('name') or 'client')))
            return True
        return False

    def _handle_oauth_post(self, path: str) -> bool:
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        shim = srv.oauth
        if shim is None or path not in ('/register', '/authorize', '/token'):
            return False
        allowed, retry_after = srv._check_bucket_limit(srv._oauth_buckets, 20, self._client_ip())
        if not allowed:
            self._send_json(
                429,
                {'error': 'rate_limit_exceeded', 'retry_after': retry_after},
                extra_headers={'Retry-After': str(retry_after)},
                close=True,
            )
            return True
        if path == '/register':
            status, obj = shim.register(self._read_json_body())
            self._send_json(status, obj, cors=True)
        elif path == '/token':
            status, obj = shim.token(self._read_form())
            self._send_json(status, obj, cors=True)
        else:
            params = self._read_form()
            redirect, err = shim.authorize_submit(params)
            if redirect and not oauth_shim.header_safe(redirect):
                # http.server writes header values verbatim, so CR/LF here would start a new header
                self._send_html(400, _oauth_error_page('redirect_uri not allowed'))
            elif redirect:
                self.close_connection = True
                self.send_response(302)
                self.send_header('Location', redirect)
                self.send_header('Content-Length', '0')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                self.end_headers()
            else:
                client, _ = shim.check_authorize_request(params)
                if client is None:
                    self._send_html(400, _oauth_error_page(err))
                else:
                    page = shim.authorize_page(params, client_name=str(client.get('name') or 'client'), error=err)
                    self._send_html(401, page)
        return True

    def _send_json(
        self,
        status: int,
        obj: Any,
        *,
        close: bool = False,
        extra_headers: dict[str, str] | None = None,
        cors: bool = False,
    ) -> None:
        if close or status >= 400:
            self.close_connection = True
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        if cors:
            self._write_cors_headers()
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(
        self,
        status: int,
        *,
        extra_headers: dict[str, str] | None = None,
        cors: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header('Content-Length', '0')
        self.send_header('Cache-Control', 'no-store')
        if cors:
            self._write_cors_headers()
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()

    def _read_raw_body(self) -> bytes:
        raw_hdr = self.headers.get('Content-Length')
        if raw_hdr is None or raw_hdr.strip() == '':
            return b''
        try:
            raw_len = int(raw_hdr.strip())
        except ValueError as exc:
            self.close_connection = True
            raise ValueError('invalid Content-Length header') from exc
        if raw_len < 0:
            self.close_connection = True
            raise ValueError('Content-Length must be >= 0')
        if raw_len == 0:
            return b''
        if raw_len > _MAX_HTTP_BODY:
            self.close_connection = True
            raise ValueError('request body too large')
        raw = self.rfile.read(raw_len)
        if len(raw) < raw_len:
            self.close_connection = True
            raise ValueError('incomplete request body')
        return raw

    def _read_json_any(self) -> Any:
        raw = self._read_raw_body()
        if not raw:
            raise ValueError('empty request body')
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception as exc:
            self.close_connection = True
            raise ValueError(f'invalid JSON body: {exc}') from exc

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_raw_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode('utf-8'))
        except Exception as exc:
            self.close_connection = True
            raise ValueError(f'invalid JSON body: {exc}') from exc
        if not isinstance(data, dict):
            self.close_connection = True
            raise ValueError('JSON body must be an object')
        return data

    def do_OPTIONS(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip('/') or '/'
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        oauth_paths = ('/register', '/token', '/.well-known/oauth-authorization-server',
                       '/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp')
        if path == '/mcp' or (srv.oauth is not None and path in oauth_paths):
            self._send_empty(204, extra_headers={'Access-Control-Max-Age': '600'}, cors=True)
            return
        self._send_json(404, {'ok': False, 'error': 'not_found'})

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip('/') or '/'
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        if path != '/mcp':
            self._send_json(404, {'ok': False, 'error': 'not_found'})
            return
        if not self._check_auth():
            return
        sid = (self.headers.get('Mcp-Session-Id') or '').strip()
        if not sid:
            self._send_json(400, {'ok': False, 'error': 'Mcp-Session-Id header required'}, cors=True)
            return
        if not srv.close_mcp_session(sid):
            self._send_json(404, {'ok': False, 'error': 'session_not_found'}, cors=True)
            return
        self._send_empty(204, cors=True)

    def _handle_mcp_post(self) -> None:
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        if not self._check_auth():
            return
        client_ip = self._client_ip()
        allowed, retry_after = srv.check_mcp_rate_limit(client_ip)
        if not allowed:
            self._send_json(
                429,
                {'ok': False, 'error': 'rate_limit_exceeded', 'retry_after': retry_after},
                extra_headers={'Retry-After': str(retry_after)},
                cors=True,
                close=True,
            )
            return

        req_sid = (self.headers.get('Mcp-Session-Id') or '').strip()
        if req_sid and srv.is_mcp_session_closed(req_sid):
            self._send_json(404, {'ok': False, 'error': 'session_terminated'}, cors=True)
            return

        try:
            payload = self._read_json_any()
        except ValueError as exc:
            self._send_json(400, r_mcp._rpc_error(None, -32700, f'Parse error: {exc}'), cors=True, close=True)
            return

        # Dedicated stricter write rate limit for enabled write tools
        active_names = srv.mcp_server.active_tool_names()
        raw_items = payload if isinstance(payload, list) else [payload]
        write_call_cnt = sum(
            1
            for it in raw_items
            if isinstance(it, dict)
            and it.get('method') == 'tools/call'
            and isinstance(it.get('params'), dict)
            and str(it['params'].get('name') or '') in r_mcp._WRITE_TOOL_NAMES
            and str(it['params'].get('name') or '') in active_names
        )
        if write_call_cnt > 0:
            w_allowed, w_retry = srv.check_mcp_write_rate_limit(client_ip, count=write_call_cnt)
            if not w_allowed:
                self._send_json(
                    429,
                    {'ok': False, 'error': 'write_rate_limit_exceeded', 'retry_after': w_retry},
                    extra_headers={'Retry-After': str(w_retry)},
                    cors=True,
                    close=True,
                )
                return

        t0 = time.perf_counter()
        resp = srv.mcp_server.handle_payload(payload)
        took_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        extra_headers: dict[str, str] = {}
        if (
            isinstance(payload, dict)
            and payload.get('method') == 'initialize'
            and isinstance(resp, dict)
            and 'result' in resp
        ):
            neg_ver = str(resp['result'].get('protocolVersion') or r_mcp.PROTOCOL_VERSION)
            new_sid = srv.create_mcp_session(neg_ver)
            extra_headers['Mcp-Session-Id'] = new_sid
            extra_headers['MCP-Protocol-Version'] = neg_ver
        elif req_sid:
            extra_headers['Mcp-Session-Id'] = req_sid
            sess_info = srv.get_mcp_session(req_sid)
            if sess_info and sess_info.get('protocol_version'):
                extra_headers['MCP-Protocol-Version'] = str(sess_info['protocol_version'])

        resp_bytes = 0 if resp is None else len(json.dumps(resp, ensure_ascii=False).encode('utf-8'))

        # Privacy-safe metadata-only audit (never stores query text or response payload)
        items = payload if isinstance(payload, list) else [payload]
        resp_items = resp if isinstance(resp, list) else ([resp] if isinstance(resp, dict) else [])
        resp_by_id = {r.get('id'): r for r in resp_items if isinstance(r, dict) and 'id' in r}
        for item in items:
            if not isinstance(item, dict):
                continue
            method = str(item.get('method') or '')
            params = item.get('params') if isinstance(item.get('params'), dict) else {}
            tool_name = str(params.get('name') or '') if method == 'tools/call' else None
            targs = (
                params.get('arguments')
                if (method == 'tools/call' and isinstance(params.get('arguments'), dict))
                else {}
            )
            r_obj = resp_by_id.get(item.get('id')) if 'id' in item else None
            is_rpc_err = bool(isinstance(r_obj, dict) and 'error' in r_obj)
            is_tool_err = bool(
                isinstance(r_obj, dict) and isinstance(r_obj.get('result'), dict) and r_obj['result'].get('isError')
            )
            srv.record_mcp_audit({
                'ts_ms': int(time.time() * 1000),
                'client_ip': client_ip,
                'client_label': getattr(self, '_auth_client_label', None),
                'profile': srv.mcp_profile,
                'method': method,
                'tool': tool_name,
                'arg_keys': sorted(str(k) for k in targs),
                'ok': not (is_rpc_err or is_tool_err),
                'is_error': is_rpc_err or is_tool_err,
                'took_ms': took_ms,
                'result_bytes': resp_bytes,
                **({'unimplemented_method': True} if 'id' in item and method not in r_mcp.IMPLEMENTED_METHODS else {}),
            })

        if resp is None:
            self._send_empty(202, extra_headers=extra_headers, cors=True)
            return

        # Streamable HTTP (MCP 2026-07-28): a server that does not implement the
        # requested RPC method MUST answer 404 + JSON-RPC -32601. Clients such as
        # Amp probe `server/discover` first and treat that as "legacy server, use
        # initialize"; a 200 here is reported to the user as a connection error.
        if (
            isinstance(payload, dict)
            and isinstance(resp, dict)
            and isinstance(resp.get('error'), dict)
            and resp['error'].get('code') == -32601
            and str(payload.get('method') or '') not in r_mcp.IMPLEMENTED_METHODS
        ):
            self._send_json(404, resp, extra_headers=extra_headers, cors=True)
            return

        accept_hdr = (self.headers.get('Accept') or '').lower()
        wants_sse_only = (
            'text/event-stream' in accept_hdr and 'application/json' not in accept_hdr and '*/*' not in accept_hdr
        )
        if wants_sse_only:
            sse_body = f"event: message\ndata: {json.dumps(resp, ensure_ascii=False)}\n\n".encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Content-Length', str(len(sse_body)))
            self.send_header('Cache-Control', 'no-cache')
            self._write_cors_headers()
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
            if self.close_connection:
                self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(sse_body)
            return

        self._send_json(200, resp, extra_headers=extra_headers, cors=True)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        path = parsed.path.rstrip('/') or '/'
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]

        try:
            if path == '/health':
                self._send_json(200, {
                    'ok': True,
                    'service': 'reeng-realtime-gateway',
                    'version': r_mcp.SERVER_INFO['version'],
                    'allow_write': srv.allow_write,
                    'ro_default': True,
                    'mcp_enabled': True,
                    'mcp_profile': srv.mcp_profile,
                    'mcp_only': srv.mcp_only,
                    'cloud_write_tools': sorted(srv.mcp_server.cloud_write_tools),
                    'auth_required': bool(srv.auth_token),
                    'active_sessions': len(srv.engine.list_sessions()),
                })
                return

            if path == '/mcp':
                if not self._check_auth():
                    return
                self._send_json(
                    405,
                    {'ok': False, 'error': 'method_not_allowed_use_post_for_streamable_http_mcp'},
                    extra_headers={'Allow': 'POST, DELETE, OPTIONS'},
                    cors=True,
                )
                return

            if self._handle_oauth_get(path, qs):
                return

            if srv.mcp_only:
                self._send_json(404, {'ok': False, 'error': 'not_found'})
                return

            if not self._check_auth():
                return

            if path == '/v1/duplex/config':
                host, port = srv.server_address[:2]
                self._send_json(200, dpx.build_livekit_pipecat_config(
                    host=str(host),
                    port=int(port),
                    allow_writeback=srv.allow_write,
                ))
                return

            if path == '/v1/ws':
                self._handle_websocket()
                return

            if path == '/v1/events':
                self._handle_sse(qs)
                return

            if path == '/v1/context-block':
                q = (qs.get('q') or qs.get('query') or [''])[0]
                budget = _qs_int(qs, 'budget_tokens', 1200)
                app_name = (qs.get('app_name') or [''])[0].strip() or None
                scene_id = (qs.get('scene_id') or [''])[0].strip() or None
                tz_mode = (qs.get('tz') or ['display'])[0]
                con = rq.open_ro(srv.db_path)
                try:
                    res = ctx_bus.build_context_block(
                        con,
                        query=q,
                        budget_tokens=budget,
                        app_name=app_name,
                        scene_id=scene_id,
                        tz_mode=tz_mode,
                        cfg=srv.cfg,
                    )
                finally:
                    con.close()
                self._send_json(200, res)
                return

            if path == '/v1/twin/persona':
                pkey = (qs.get('profile_key') or ['default'])[0]
                tz_mode = (qs.get('tz') or ['display'])[0]
                con = rq.open_ro(srv.db_path)
                try:
                    res = twin.load_persona_profile(con, profile_key=pkey, tz_mode=tz_mode, cfg=srv.cfg)
                finally:
                    con.close()
                self._send_json(200, res)
                return

            if path == '/v1/twin/audit':
                status_f = (qs.get('status') or [''])[0].strip() or None
                tier_f = (qs.get('tier') or [''])[0].strip() or None
                limit = max(1, min(500, _qs_int(qs, 'limit', 50)))
                tz_mode = (qs.get('tz') or ['display'])[0]
                con = rq.open_ro(srv.db_path)
                try:
                    res = twin.query_action_audit(
                        con,
                        status=status_f,
                        tier=tier_f,
                        limit=limit,
                        tz_mode=tz_mode,
                        cfg=srv.cfg,
                    )
                finally:
                    con.close()
                self._send_json(200, res)
                return

            if path == '/v1/vault/parity':
                if svault is None:
                    self._send_json(500, {'ok': False, 'error': 'the vault needs numpy'})
                    return
                con = rq.open_ro(srv.db_path)
                try:
                    res = {'ok': True, 'parity': svault.compute_db_parity(con)}
                finally:
                    con.close()
                self._send_json(200, res)
                return

            if path == '/v1/proactive/feed':
                kind = (qs.get('trigger_kind') or ['all'])[0].strip() or 'all'
                limit = max(1, min(100, _qs_int(qs, 'limit', 20)))
                tz_mode = (qs.get('tz') or ['display'])[0]
                con = rq.open_ro(srv.db_path)
                try:
                    res = pro.query_proactive_feed(
                        con,
                        trigger_kind=kind,
                        limit=limit,
                        tz_mode=tz_mode,
                        cfg=srv.cfg,
                    )
                finally:
                    con.close()
                self._send_json(200, res)
                return

            if path == '/v1/recompute/runs':
                limit = max(1, min(200, _qs_int(qs, 'limit', 20)))
                con = rq.open_ro(srv.db_path)
                try:
                    res = sem_recompute.list_recompute_runs(con, limit=limit)
                finally:
                    con.close()
                self._send_json(200, res)
                return

            self._send_json(404, {'ok': False, 'error': 'not_found'})
        except Exception as exc:  # noqa: BLE001  # a bad request must not end the server
            self._send_json(400, {'ok': False, 'error': str(exc)})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip('/') or '/'
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]

        try:
            if path == '/mcp':
                self._handle_mcp_post()
                return

            if self._handle_oauth_post(path):
                return

            if srv.mcp_only:
                self._send_json(404, {'ok': False, 'error': 'not_found'})
                return

            if not self._check_auth():
                return

            body = self._read_json_body()

            if path == '/v1/turn':
                res = srv.engine.handle_turn(
                    str(body.get('text') or ''),
                    session_id=body.get('session_id'),
                    budget_tokens=_opt_int(body.get('budget_tokens'), 1200),
                    app_name=body.get('app_name'),
                    scene_id=body.get('scene_id'),
                    speaker_ref=str(body.get('speaker_ref') or 'spk:self'),
                    writeback=_opt_bool(body, 'writeback', False),
                    async_writeback=_opt_bool(body, 'async_writeback', False),
                    stream_chunk_chars=_opt_int(body.get('stream_chunk_chars'), 48),
                    chunk_delay_ms=_opt_float(body.get('chunk_delay_ms'), 0.0),
                )
                self._send_json(200, res)
                return

            if path == '/v1/session/barge-in':
                sid = str(body.get('session_id') or '').strip()
                if not sid:
                    self._send_json(400, {'ok': False, 'error': 'session_id required'})
                    return
                res = srv.engine.trigger_barge_in(sid, reason=str(body.get('reason') or 'user_speech'))
                self._send_json(200, res)
                return

            if path == '/v1/twin/draft':
                con = rq.open_ro(srv.db_path)
                try:
                    res = twin.draft_reply_as_twin(
                        con,
                        str(body.get('prompt') or ''),
                        mode=str(body.get('mode') or 'reply'),
                        audience=str(body.get('audience') or 'internal'),
                        budget_tokens=_opt_int(body.get('budget_tokens'), 900),
                        tz_mode=str(body.get('tz') or 'display'),
                        cfg=srv.cfg,
                    )
                finally:
                    con.close()
                self._send_json(200, res)
                return

            if path == '/v1/twin/action':
                tier = str(body.get('tier') or '')
                if tier == twin.T3_EXTERNAL_EXEC:
                    # Audit when writable; always return 403 fail-closed blocked
                    if srv.allow_write:
                        con = _open_rw(srv.db_path)
                        try:
                            res = twin.propose_action(
                                con,
                                tier=tier,
                                action_type=str(body.get('action_type') or 'external_exec'),
                                payload=body.get('payload') if isinstance(body.get('payload'), dict) else {},
                                target_scope=str(body.get('target_scope') or ''),
                                reason=str(body.get('reason') or ''),
                                requested_by=str(body.get('requested_by') or 'gateway'),
                            )
                        finally:
                            con.close()
                    else:
                        res = {
                            'ok': False,
                            'tier': tier,
                            'status': 'blocked',
                            'blocked': True,
                            'executed': False,
                            'error': 'T3_EXTERNAL_EXEC_FAIL_CLOSED',
                        }
                    self._send_json(403, res)
                    return

                if not srv.allow_write:
                    self._send_json(403, {
                        'ok': False,
                        'blocked': True,
                        'executed': False,
                        'error': 'gateway_read_only: start with --allow-write to record twin actions',
                    })
                    return

                con = _open_rw(srv.db_path)
                try:
                    res = twin.propose_action(
                        con,
                        tier=tier,
                        action_type=str(body.get('action_type') or ''),
                        payload=body.get('payload') if isinstance(body.get('payload'), dict) else {},
                        target_scope=str(body.get('target_scope') or ''),
                        reason=str(body.get('reason') or ''),
                        requested_by=str(body.get('requested_by') or 'gateway'),
                        auto_execute_safe=_opt_bool(body, 'auto_execute_safe', True),
                    )
                finally:
                    con.close()
                self._send_json(403 if res.get('blocked') else 200, res)
                return

            if path == '/v1/twin/action/decide':
                if not srv.allow_write:
                    self._send_json(403, {
                        'ok': False,
                        'blocked': True,
                        'executed': False,
                        'error': 'gateway_read_only',
                    })
                    return
                aid = str(body.get('action_id') or '').strip()
                dec = str(body.get('decision') or '').strip()
                con = _open_rw(srv.db_path)
                try:
                    res = twin.decide_action(
                        con,
                        aid,
                        decision=dec,
                        reason=str(body.get('reason') or ''),
                        actor=str(body.get('actor') or 'gateway_user'),
                    )
                finally:
                    con.close()
                self._send_json(403 if res.get('blocked') else 200, res)
                return

            if path == '/v1/sensors/spans':
                if not srv.allow_write:
                    self._send_json(403, {
                        'ok': False,
                        'blocked': True,
                        'error': 'gateway_read_only: start with --allow-write to accept sensor spans',
                    })
                    return
                raw_spans = body.get('spans')
                if not isinstance(raw_spans, list):
                    self._send_json(400, {'ok': False, 'error': 'spans must be a JSON array'})
                    return
                con = _open_rw(srv.db_path)
                try:
                    res = hypr_sensor.ingest_sensor_spans(
                        con,
                        raw_spans,
                        device_id=str(body.get('device_id') or hypr_sensor.DEFAULT_DEVICE_ID),
                        device_label=str(body.get('device_label') or hypr_sensor.DEFAULT_DEVICE_LABEL),
                        device_kind=str(body.get('device_kind') or 'linux_desktop'),
                        source_adapter=str(body.get('source_adapter') or hypr_sensor.ADAPTER_NAME),
                        also_index_l0=_opt_bool(body, 'also_index_l0', True),
                    )
                finally:
                    con.close()
                self._send_json(200, res)
                return

            self._send_json(404, {'ok': False, 'error': 'not_found'})
        except KeyError as exc:
            self._send_json(404, {'ok': False, 'error': str(exc)})
        except Exception as exc:  # noqa: BLE001  # a bad request must not end the server
            self._send_json(400, {'ok': False, 'error': str(exc)})

    def _handle_sse(self, qs: dict[str, list[str]]) -> None:
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        sid = (qs.get('session_id') or [''])[0].strip() or None
        since = _qs_int(qs, 'since', 0)
        once = (qs.get('once') or ['0'])[0] in ('1', 'true', 'yes')
        max_events = _qs_int(qs, 'max_events', 64)
        should_close = once or max_events <= 0
        if should_close:
            self.close_connection = True

        sess = srv.engine.get_or_create_session(sid)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close' if should_close else 'keep-alive')
        self.end_headers()

        def write_sse(event_name: str, data_obj: Any, eid: int | None = None) -> bool:
            try:
                lines = []
                if eid is not None:
                    lines.append(f'id: {eid}')
                lines.append(f'event: {event_name}')
                lines.append(f'data: {json.dumps(data_obj, ensure_ascii=False)}')
                payload = ('\n'.join(lines) + '\n\n').encode('utf-8')
                self.wfile.write(payload)
                self.wfile.flush()
                return True
            except OSError:
                return False

        if not write_sse('session', sess.snapshot()):
            return
        if max_events <= 0:
            return

        sent = 0
        cursor = since
        for ev in sess.events_since(cursor):
            if not write_sse(ev['event'], ev, ev['seq']):
                return
            cursor = ev['seq']
            sent += 1
            if sent >= max_events:
                return

        if once:
            return

        for _ in range(40):
            events = sess.wait_events(cursor, timeout=0.5)
            if not events:
                if not write_sse('ping', {'session_id': sess.session_id}):
                    return
                continue
            for ev in events:
                if not write_sse(ev['event'], ev, ev['seq']):
                    return
                cursor = ev['seq']
                sent += 1
                if sent >= max_events:
                    return

    def _handle_websocket(self) -> None:
        srv: ReEngRealtimeServer = self.server  # type: ignore[assignment]
        key = self.headers.get('Sec-WebSocket-Key')
        if not key or self.headers.get('Upgrade', '').lower() != 'websocket':
            self._send_json(400, {'ok': False, 'error': 'expected WebSocket Upgrade headers'})
            return

        accept = _ws_accept_key(key)
        self.send_response(101, 'Switching Protocols')
        self.send_header('Upgrade', 'websocket')
        self.send_header('Connection', 'Upgrade')
        self.send_header('Sec-WebSocket-Accept', accept)
        self.end_headers()
        self.close_connection = True

        sock = self.connection
        sock.settimeout(None)
        write_lock = threading.Lock()
        sess = srv.engine.get_or_create_session()

        def ws_send(obj: dict[str, Any], opcode: int = 0x1) -> bool:
            raw = json.dumps(obj, ensure_ascii=False).encode('utf-8') if opcode == 0x1 else b''
            frame = _ws_encode_frame(raw, opcode=opcode)
            with write_lock:
                try:
                    sock.sendall(frame)
                    return True
                except OSError:
                    return False

        def send_close(code: int = 1000, *, raw_payload: bytes | None = None) -> None:
            payload = raw_payload if raw_payload is not None else struct.pack('!H', int(code))
            with write_lock, contextlib.suppress(OSError):
                sock.sendall(_ws_encode_frame(payload, opcode=0x8))

        if not ws_send({'type': 'ready', 'session_id': sess.session_id, 'allow_write': srv.allow_write}):
            return

        worker_threads: list[threading.Thread] = []
        frag_opcode: int | None = None
        frag_buf = bytearray()
        try:
            while True:
                frm = _ws_read_frame(sock)
                if frm is None:
                    break
                fin, opcode, masked, data = frm
                if not masked:
                    send_close(1002)
                    break
                if opcode >= 0x8:
                    if not fin or len(data) > 125:
                        send_close(1002)
                        break
                    if opcode == 0x8:  # Close
                        send_close(raw_payload=data[:2] if len(data) >= 2 else b'')
                        break
                    if opcode == 0x9:  # Ping -> Pong
                        with write_lock:
                            sock.sendall(_ws_encode_frame(data, opcode=0xA))
                        continue
                    if opcode == 0xA:  # Pong
                        continue
                    send_close(1002)
                    break

                if opcode == 0x0:  # Continuation frame
                    if frag_opcode is None:
                        send_close(1002)
                        break
                    if len(frag_buf) + len(data) > _MAX_WS_PAYLOAD:
                        send_close(1009)
                        break
                    frag_buf.extend(data)
                    if not fin:
                        continue
                    msg_opcode = frag_opcode
                    msg_bytes = bytes(frag_buf)
                    frag_opcode = None
                    frag_buf.clear()
                elif opcode in (0x1, 0x2):
                    if frag_opcode is not None:
                        send_close(1002)
                        break
                    if not fin:
                        if len(data) > _MAX_WS_PAYLOAD:
                            send_close(1009)
                            break
                        frag_opcode = opcode
                        frag_buf = bytearray(data)
                        continue
                    msg_opcode = opcode
                    msg_bytes = data
                else:
                    send_close(1002)
                    break

                if msg_opcode != 0x1:
                    continue

                try:
                    text_payload = msg_bytes.decode('utf-8')
                except UnicodeDecodeError:
                    send_close(1007)
                    break

                try:
                    msg = json.loads(text_payload)
                except (ValueError, RecursionError) as exc:
                    ws_send({'type': 'error', 'error': f'invalid_json: {exc}'})
                    continue
                if not isinstance(msg, dict):
                    ws_send({'type': 'error', 'error': 'message must be a JSON object'})
                    continue

                mtype = str(msg.get('type') or '').strip()
                if mtype == 'ping':
                    ws_send({'type': 'pong', 'session_id': sess.session_id})
                elif mtype == 'context':
                    con = rq.open_ro(srv.db_path)
                    try:
                        res = ctx_bus.build_context_block(
                            con,
                            query=str(msg.get('query') or ''),
                            budget_tokens=_opt_int(msg.get('budget_tokens'), 1200),
                            app_name=msg.get('app_name'),
                            scene_id=msg.get('scene_id'),
                            cfg=srv.cfg,
                        )
                    finally:
                        con.close()
                    ws_send({'type': 'context_block', **res})
                elif mtype == 'barge_in':
                    target_sid = str(msg.get('session_id') or sess.session_id)
                    ack = srv.engine.trigger_barge_in(target_sid, reason=str(msg.get('reason') or 'ws_barge_in'))
                    ws_send({'type': 'barge_in_ack', **ack})
                elif mtype == 'turn':
                    target_sid = str(msg.get('session_id') or sess.session_id)

                    def _run_ws_turn(payload: dict[str, Any] = msg, sid: str = target_sid) -> None:
                        try:
                            out = srv.engine.handle_turn(
                                str(payload.get('text') or ''),
                                session_id=sid,
                                budget_tokens=_opt_int(payload.get('budget_tokens'), 1200),
                                writeback=_opt_bool(payload, 'writeback', False),
                                stream_chunk_chars=_opt_int(payload.get('stream_chunk_chars'), 48),
                                chunk_delay_ms=_opt_float(payload.get('chunk_delay_ms'), 0.0),
                                on_event=lambda ev: ws_send({'type': 'stream_event', **ev}),
                            )
                            ws_send({'type': 'turn_result', **out})
                        except Exception as exc:  # noqa: BLE001  # the client waits for an answer
                            ws_send({'type': 'error', 'error': str(exc)})

                    th = threading.Thread(target=_run_ws_turn, daemon=True)
                    th.start()
                    worker_threads = [t for t in worker_threads if t.is_alive()] + [th]
                else:
                    ws_send({'type': 'error', 'error': f'unknown message type: {mtype}'})
        except OSError:
            pass
        finally:
            for th in worker_threads:
                th.join(timeout=0.5)


def load_auth_token(
    *,
    token: str | None = None,
    token_env: str = 'REENG_MCP_TOKEN',
    token_file: str | None = None,
) -> str | None:
    """Resolve an HTTP Bearer token from explicit arg, secret file, or environment variable."""
    if token is not None and str(token).strip():
        return str(token).strip()
    if token_file:
        with open(token_file, encoding='utf-8-sig') as fh:
            raw = fh.read().strip()
        if not raw:
            return None
        if raw.startswith('{'):
            obj = json.loads(raw)
            if isinstance(obj, dict):
                val = obj.get('token') or obj.get('mcp_token') or obj.get('bearer_token')
                return str(val).strip() if val else None
        return raw.splitlines()[0].strip() or None
    if token_env:
        env_val = (os.environ.get(token_env) or '').strip()
        if not env_val and token_env == 'REENG_MCP_TOKEN':
            env_val = (os.environ.get('RECALL_MCP_TOKEN') or '').strip()
        if env_val:
            return env_val
    return None


def load_auth_tokens(
    *,
    token: str | None = None,
    token_env: str = 'REENG_MCP_TOKEN',
    token_file: str | None = None,
) -> dict[str, str]:
    """Resolve one or more named HTTP Bearer tokens from explicit arg, JSON/plain file, or env var."""
    out: dict[str, str] = {}
    if token is not None and str(token).strip():
        out['default'] = str(token).strip()
    if token_file:
        with open(token_file, encoding='utf-8-sig') as fh:
            raw = fh.read().strip()
        if raw:
            if raw.startswith('{'):
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    single = obj.get('token') or obj.get('mcp_token') or obj.get('bearer_token')
                    if single and str(single).strip():
                        out.setdefault('default', str(single).strip())
                    multi = obj.get('mcp_tokens') or obj.get('tokens')
                    if isinstance(multi, dict):
                        for k, v in multi.items():
                            ks, vs = str(k or '').strip(), str(v or '').strip()
                            if ks and vs:
                                out[ks] = vs
            else:
                first_line = raw.splitlines()[0].strip()
                if first_line:
                    out.setdefault('default', first_line)
    if not out and token_env:
        env_val = (os.environ.get(token_env) or '').strip()
        if not env_val and token_env == 'REENG_MCP_TOKEN':
            env_val = (os.environ.get('RECALL_MCP_TOKEN') or '').strip()
        if env_val:
            out['default'] = env_val
    return out


def serve_realtime(
    db_path: str,
    *,
    host: str = '127.0.0.1',
    port: int = 8765,
    config_path: str | None = None,
    allow_write: bool = False,
    auth_token: str | None = None,
    auth_tokens: dict[str, str] | None = None,
    mcp_profile: str = 'local',
    mcp_only: bool = False,
    mcp_cloud_write_tools: set[str] | frozenset[str] | list[str] | None = None,
    audit_log_path: str | None = None,
    rate_limit_rpm: int = 0,
    write_rate_limit_rpm: int = 10,
    allowed_origins: set[str] | frozenset[str] | list[str] | None = None,
    oauth_config: dict[str, Any] | None = None,
    trusted_proxy_header: str = 'none',
) -> None:
    """Blocking entrypoint for running ReEngRealtimeServer."""
    if not os.path.exists(db_path):
        # A gateway on a missing database would answer /health and serve empty results, hiding a lost REENG_DATA
        raise FileNotFoundError(f'ReEng database not found: {db_path} (set REENG_DATA to the data directory)')
    srv = ReEngRealtimeServer(
        (host, int(port)),
        db_path=db_path,
        config_path=config_path,
        allow_write=allow_write,
        auth_token=auth_token,
        auth_tokens=auth_tokens,
        mcp_profile=mcp_profile,
        mcp_only=mcp_only,
        mcp_cloud_write_tools=mcp_cloud_write_tools,
        audit_log_path=audit_log_path,
        rate_limit_rpm=rate_limit_rpm,
        write_rate_limit_rpm=write_rate_limit_rpm,
        allowed_origins=allowed_origins,
        oauth_config=oauth_config,
        trusted_proxy_header=trusted_proxy_header,
    )
    try:
        srv.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        srv.engine.flush_writebacks()
        srv.server_close()
