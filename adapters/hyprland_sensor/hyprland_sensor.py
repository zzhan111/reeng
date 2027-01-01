"""hyprland_sensor.py — Omarchy Linux Hyprland IPC window context sensor for ReEng.

Implements the WindowSpan contract from `docs/design/l1-signals-speaker-screen-design.md`:
1. 3-layer streaming compression:
   - Homogeneous coalescing of identical (app_name, window_title, domain, category, redacted) spans
   - Transient Alt-Tab flash debounce (< 3,000 ms non-meeting/non-media focus switches dropped)
   - Independent `alive_special` track from `hyprctl clients -j` so active meeting/media windows
     stay tracked even while focus moves to VSCode / terminal
2. Pre-storage privacy minimization:
   - Reuses `reeng_screen.redact_and_classify` for auth/incognito/finance/secrets
   - Generalizes IM private chat titles (`WeChat (chat)`) unless active call/meeting
   - Strips local Unix/Windows paths & emails and truncates office titles to <= 60 chars
3. Zero external dependencies: listens directly to Hyprland `$HYPRLAND_INSTANCE_SIGNATURE/.socket2.sock`
   via stdlib `socket.AF_UNIX`, supports JSONL spool, direct SQLite ingest, or HTTP push to
   `POST /v1/sensors/spans`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import select
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any


def _ensure_paths() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.abspath(os.path.join(here, '..', '..'))
    for cand in (
        os.path.join(repo_root, 'core', 'ingest'),
        os.path.join(repo_root, 'core'),
        repo_root,
    ):
        if os.path.isdir(cand) and cand not in sys.path:
            sys.path.insert(0, cand)


_ensure_paths()
import reeng_fts as rfts
import reeng_screen as rss
from semantic import schema as sem_schema

ADAPTER_NAME = 'hyprland_ipc'
DEFAULT_DEVICE_ID = 'omarchy'
DEFAULT_DEVICE_LABEL = 'Omarchy Linux (Hyprland)'

MIN_FOCUS_DEBOUNCE_MS = 3_000
MAX_COALESCE_SPAN_MS = 900_000   # 15 min cap per span
ALIVE_POLL_INTERVAL_S = 5.0
MAX_OFFICE_TITLE_CHARS = 60
MAX_UNSENT_SPANS = 5_000
EXIT_PUSH_REJECTED = 3

_LINUX_AUTH_APPS = frozenset({
    '1password', 'bitwarden', 'keepassxc', 'keepass', 'enpass', 'lastpass',
    'dashlane', 'proton-pass', 'protonpass', 'polkit-gnome-authentication-agent-1',
    'hyprpolkitagent',
})
_IM_CHAT_APPS = frozenset({
    'wechat', 'weixin', 'wechat.exe', 'weixin.exe',
    'dingtalk', 'dingtalk.exe', 'com.alibabainc.dingtalk',
    'feishu', 'lark', 'feishu.exe', 'bytedance-feishu',
    'telegram', 'telegramdesktop', 'org.telegram.desktop',
    'qq', 'linuxqq', 'slack', 'discord',
})
_BROWSER_CLASSES = frozenset({
    'chromium', 'google-chrome', 'chrome', 'firefox', 'brave-browser',
    'microsoft-edge', 'vivaldi-stable', 'zen', 'zen-alpha', 'opera',
})
_UNIX_PATH_RE = re.compile(r'(?:^|[\s(\["\'])(/(?:home|Users|tmp|var|etc|opt|mnt|run|srv)/[^\s"\'<>)\]]+)')
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')

# Map known browser title suffixes to host domains when Wayland/Hyprland does not expose URLs
_TITLE_DOMAIN_HINTS: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (re.compile(r'(?i)(bilibili|哔哩哔哩)'), 'bilibili.com', 'media_ent', 'bilibili'),
    (re.compile(r'(?i)\byoutube\b'), 'youtube.com', 'media_ent', 'youtube'),
    (re.compile(r'(?i)\bcoursera\b'), 'coursera.org', 'media_edu', 'coursera'),
    (re.compile(r'(?i)\budemy\b'), 'udemy.com', 'media_edu', 'udemy'),
    (re.compile(r'(?i)google\s+meet'), 'meet.google.com', 'meeting_active', 'google_meet'),
    (re.compile(r'(?i)(腾讯会议|tencent\s+meeting)'), 'meeting.tencent.com', 'meeting_active', 'tencent_meeting'),
    (re.compile(r'(?i)(飞书会议|feishu\s+meeting|lark\s+meeting)'), 'vc.feishu.cn', 'meeting_active', 'feishu_meeting'),
    (re.compile(r'(?i)(钉钉会议|dingtalk\s+meeting)'), 'meeting.dingtalk.com', 'meeting_active', 'dingtalk_meeting'),
    (re.compile(r'(?i)\bzoom\s+meeting\b'), 'zoom.us', 'meeting_active', 'zoom'),
    (re.compile(r'(?i)microsoft\s+teams'), 'teams.microsoft.com', 'meeting_active', 'teams'),
    (re.compile(r'(?i)\bnetflix\b'), 'netflix.com', 'media_ent', 'netflix'),
    (re.compile(r'(?i)\btwitch\b'), 'twitch.tv', 'media_ent', 'twitch'),
    (re.compile(r'(?i)(网易云音乐|qq音乐|spotify)'), 'music.local', 'media_ent', 'music'),
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _infer_domain_and_platform(
    app_name: str, window_title: str, explicit_url: str | None = None
) -> tuple[str | None, str | None, str | None]:
    """Infer host domain, category override, and platform from URL or browser window title."""
    host = rss._extract_host(explicit_url) if explicit_url else None
    low_app = (app_name or '').strip().lower()
    if host:
        if 'bilibili' in host:
            return host, 'media_ent', 'bilibili'
        if 'youtube' in host or host == 'youtu.be':
            return host, 'media_ent', 'youtube'
        if host in ('coursera.org', 'udemy.com', 'edx.org'):
            return host, 'media_edu', host.split('.')[0]
        if any(
            m in host
            for m in ('meet.google.com', 'zoom.us', 'meeting.tencent.com', 'vc.feishu.cn', 'teams.microsoft.com')
        ):
            return host, 'meeting_active', host.split('.')[0]
        return host, None, None

    for pat, dom, cat_hint, plat in _TITLE_DOMAIN_HINTS:
        if pat.search(window_title or ''):
            return dom, cat_hint, plat

    if low_app in ('zoom', 'wemeetapp', 'tencentmeeting', 'dingtalk_meeting'):
        return None, 'meeting_active', low_app
    return None, None, None


def sanitize_hyprland_window(
    app_name: str,
    window_title: str,
    *,
    browser_url: str | None = None,
) -> dict[str, Any]:
    """Apply pre-storage privacy minimization & classification for a Hyprland window event."""
    app = (app_name or '').strip() or 'unknown'
    raw_title = (window_title or '').strip()
    low_app = app.lower()

    # Check Linux auth app classes + the shared screen redaction ruleset (reeng_screen)
    if low_app in _LINUX_AUTH_APPS:
        return {
            'app_name': app,
            'window_title': '[redacted_auth]',
            'domain': None,
            'category': 'auth',
            'platform': None,
            'redacted': True,
        }
    base = rss.redact_and_classify(app, raw_title, browser_url, '')
    if base['redacted']:
        return {
            'app_name': app,
            'window_title': str(base['window_title']),
            'domain': base['domain'],
            'category': str(base['category'] or 'other'),
            'platform': None,
            'redacted': True,
        }

    inferred_dom, cat_hint, plat = _infer_domain_and_platform(app, raw_title, browser_url)
    dom = base['domain'] or inferred_dom
    category = cat_hint or str(base['category'] or 'other')

    # IM private chat title generalization (preserve title only for active call/meeting windows)
    is_meeting = (category == 'meeting_active') or bool(rss._MEETING_TITLE_RE.search(raw_title))
    if is_meeting:
        category = 'meeting_active'
    if low_app in _IM_CHAT_APPS and not is_meeting:
        label = app.split('.')[-1] if '.' in app else app
        return {
            'app_name': app,
            'window_title': f'{label} (chat)',
            'domain': None,
            'category': 'im_chat',
            'platform': label.lower(),
            'redacted': False,
        }

    # Regular office/browser window: strip paths, emails, inline secrets; truncate <= 60 chars
    clean = rss._scrub_secrets(rfts.normalize_cjk_text(raw_title))
    clean = rss._ABS_WIN_PATH_RE.sub('[path]', clean)
    clean = _UNIX_PATH_RE.sub(lambda m: m.group(0).replace(m.group(1), '[path]'), clean)
    clean = _EMAIL_RE.sub('[email]', clean)
    clean = re.sub(r'\s+', ' ', clean).strip()
    if len(clean) > MAX_OFFICE_TITLE_CHARS:
        clean = clean[: MAX_OFFICE_TITLE_CHARS - 1].rstrip() + '…'

    if category == 'other' and low_app in _BROWSER_CLASSES:
        category = 'browser'

    return {
        'app_name': app,
        'window_title': clean,
        'domain': dom,
        'category': category,
        'platform': plat,
        'redacted': False,
    }


def _is_special_category(category: str) -> bool:
    return category in ('meeting_active', 'media_edu', 'media_ent')


def _make_span_id(device_id: str, span_kind: str, start_ms: int, app_name: str, window_title: str) -> str:
    raw = f'{ADAPTER_NAME}|{device_id}|{span_kind}|{start_ms}|{app_name}|{window_title}'
    return f"hyp_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


class HyprlandSpanCollector:
    """Stateful 3-layer WindowSpan compressor for Hyprland IPC focus + alive window events."""

    def __init__(
        self,
        *,
        device_id: str = DEFAULT_DEVICE_ID,
        debounce_ms: int = MIN_FOCUS_DEBOUNCE_MS,
        max_span_ms: int = MAX_COALESCE_SPAN_MS,
    ) -> None:
        self.device_id = device_id
        self.debounce_ms = int(debounce_ms)
        self.max_span_ms = int(max_span_ms)
        self._active_focus: dict[str, Any] | None = None
        self._alive_tracks: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._completed: list[dict[str, Any]] = []

    def _finalize_focus(self, end_ms: int) -> None:
        cur = self._active_focus
        if cur is None:
            return
        eff_end = max(int(cur['start_ms']), int(end_ms))
        dur = eff_end - int(cur['start_ms'])
        self._active_focus = None
        # Layer 2: Drop transient Alt-Tab flashes (< debounce_ms) for non-meeting/non-media windows
        if dur < self.debounce_ms and not _is_special_category(cur['category']):
            return
        cur['end_ms'] = eff_end
        cur['span_id'] = _make_span_id(self.device_id, 'focused', cur['start_ms'], cur['app_name'], cur['window_title'])
        self._completed.append(cur)

    def on_focus_change(
        self,
        app_name: str,
        window_title: str,
        *,
        ts_ms: int | None = None,
        browser_url: str | None = None,
    ) -> list[dict[str, Any]]:
        """Process a foreground window change (`activewindow` / `activewindowv2`)."""
        t = int(ts_ms) if ts_ms is not None else _now_ms()
        san = sanitize_hyprland_window(app_name, window_title, browser_url=browser_url)
        key = (san['app_name'], san['window_title'], san['domain'] or '', san['category'], bool(san['redacted']))

        cur = self._active_focus
        if cur is not None:
            cur_key = (
                cur['app_name'], cur['window_title'], cur['domain'] or '', cur['category'], bool(cur['redacted']),
            )
            # Layer 1: Homogeneous coalescing within max_span_ms
            if cur_key == key and (t - int(cur['start_ms'])) <= self.max_span_ms:
                cur['end_ms'] = max(int(cur['end_ms']), t)
                return self.drain()
            self._finalize_focus(t)

        self._active_focus = {
            'device_id': self.device_id,
            'adapter': ADAPTER_NAME,
            'span_kind': 'focused',
            'start_ms': t,
            'end_ms': t,
            'app_name': san['app_name'],
            'window_title': san['window_title'],
            'domain': san['domain'],
            'category': san['category'],
            'platform': san['platform'],
            'redacted': 1 if san['redacted'] else 0,
        }
        return self.drain()

    def on_clients_snapshot(self, clients: list[dict[str, Any]], *, ts_ms: int | None = None) -> list[dict[str, Any]]:
        """Update Layer 3 independent `alive_special` tracks from `hyprctl clients -j`."""
        t = int(ts_ms) if ts_ms is not None else _now_ms()
        seen_keys: set[tuple[str, str, str]] = set()

        for cli in clients:
            if not isinstance(cli, dict):
                continue
            app = str(cli.get('class') or cli.get('initialClass') or cli.get('app_name') or '')
            title = str(cli.get('title') or cli.get('initialTitle') or cli.get('window_title') or '')
            url = cli.get('browser_url')
            if not app and not title:
                continue
            san = sanitize_hyprland_window(app, title, browser_url=url)
            if san['redacted'] or not _is_special_category(san['category']):
                continue
            k = (san['app_name'], san['window_title'], san['category'])
            seen_keys.add(k)
            existing = self._alive_tracks.get(k)
            if existing is not None and (t - int(existing['start_ms'])) <= self.max_span_ms:
                existing['end_ms'] = max(int(existing['end_ms']), t)
            else:
                if existing is not None:
                    existing['end_ms'] = max(int(existing['end_ms']), t)
                    existing['span_id'] = _make_span_id(
                        self.device_id, 'alive_special', existing['start_ms'], existing['app_name'],
                        existing['window_title'],
                    )
                    self._completed.append(existing)
                self._alive_tracks[k] = {
                    'device_id': self.device_id,
                    'adapter': ADAPTER_NAME,
                    'span_kind': 'alive_special',
                    'start_ms': t,
                    'end_ms': t,
                    'app_name': san['app_name'],
                    'window_title': san['window_title'],
                    'domain': san['domain'],
                    'category': san['category'],
                    'platform': san['platform'],
                    'redacted': 0,
                }

        # Close alive tracks for windows that disappeared
        closed_keys = [k for k in self._alive_tracks if k not in seen_keys]
        for k in closed_keys:
            tr = self._alive_tracks.pop(k)
            tr['end_ms'] = max(int(tr['end_ms']), t)
            tr['span_id'] = _make_span_id(
                self.device_id, 'alive_special', tr['start_ms'], tr['app_name'], tr['window_title'],
            )
            self._completed.append(tr)

        return self.drain()

    def flush(self, *, ts_ms: int | None = None) -> list[dict[str, Any]]:
        """Close all open focus and alive tracks and return completed spans."""
        t = int(ts_ms) if ts_ms is not None else _now_ms()
        self._finalize_focus(t)
        for k in list(self._alive_tracks.keys()):
            tr = self._alive_tracks.pop(k)
            tr['end_ms'] = max(int(tr['end_ms']), t)
            tr['span_id'] = _make_span_id(
                self.device_id, 'alive_special', tr['start_ms'], tr['app_name'], tr['window_title'],
            )
            self._completed.append(tr)
        return self.drain()

    def drain(self) -> list[dict[str, Any]]:
        out = list(self._completed)
        self._completed.clear()
        return out


# ---------------------------------------------------------------------------
# Defense-in-Depth Ingest into reeng.db (l1_screen_spans + l0_screen_spans + FTS5)
# ---------------------------------------------------------------------------


def ingest_sensor_spans(
    con: sqlite3.Connection,
    spans: list[dict[str, Any]],
    *,
    device_id: str = DEFAULT_DEVICE_ID,
    device_label: str = DEFAULT_DEVICE_LABEL,
    device_kind: str = 'linux_desktop',
    source_adapter: str = ADAPTER_NAME,
    also_index_l0: bool = True,
) -> dict[str, Any]:
    """Persist external WindowSpan / wearable context spans idempotently into reeng.db.

    Re-runs pre-storage privacy sanitization defensively so remote sensor payloads can never
    bypass password/incognito/finance/IM redaction rules.
    """
    rfts.ensure_fts_schema(con)
    sem_schema.ensure_semantic_schema(con)
    t_now = _now_ms()
    l1_written = 0
    l0_written = 0
    redacted_count = 0

    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        if rfts.has_table(con, 'devices'):
            con.execute(
                'INSERT OR IGNORE INTO devices (device_id, label, kind, created_at_ms) VALUES (?, ?, ?, ?)',
                (device_id, device_label, device_kind, t_now),
            )

        for raw in spans:
            if not isinstance(raw, dict):
                continue
            dev = str(raw.get('device_id') or device_id)
            adapter = str(raw.get('adapter') or raw.get('source_adapter') or source_adapter)
            kind = str(raw.get('span_kind') or 'focused')
            if kind not in ('focused', 'alive_special'):
                kind = 'focused'
            s_ms = int(raw.get('start_ms') or 0)
            e_ms = max(s_ms, int(raw.get('end_ms') or s_ms))
            if s_ms <= 0:
                continue

            # Always enforce defense-in-depth auth/private/finance redaction on every incoming span
            san = sanitize_hyprland_window(
                str(raw.get('app_name') or ''),
                str(raw.get('window_title') or ''),
                browser_url=raw.get('domain'),
            )
            if san['redacted']:
                app_name = san['app_name']
                win_title = san['window_title']
                dom = san['domain']
                cat = san['category']
                plat = None
                red = 1
            elif adapter == ADAPTER_NAME or raw.get('resanitize', True):
                app_name = san['app_name']
                win_title = san['window_title']
                dom = san['domain'] if san['domain'] is not None else raw.get('domain')
                cat = str(raw.get('category') or san['category'])
                plat = raw.get('platform') or san['platform']
                red = 1 if bool(raw.get('redacted')) else 0
            else:
                app_name = str(raw.get('app_name') or 'sensor')
                win_title = rss._scrub_secrets(str(raw.get('window_title') or ''))[:MAX_OFFICE_TITLE_CHARS]
                dom = raw.get('domain')
                cat = str(raw.get('category') or 'other')
                plat = raw.get('platform')
                red = 1 if bool(raw.get('redacted')) else 0

            if red:
                redacted_count += 1

            span_id = str(raw.get('span_id') or _make_span_id(dev, kind, s_ms, app_name, win_title))

            con.execute(
                'INSERT INTO l1_screen_spans '
                '(span_id, device_id, adapter, span_kind, start_ms, end_ms, app_name, window_title, domain, category, '
                'platform, redacted) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(span_id) DO UPDATE SET '
                'end_ms=MAX(l1_screen_spans.end_ms, excluded.end_ms), window_title=excluded.window_title, '
                'domain=excluded.domain, category=excluded.category, platform=excluded.platform, '
                'redacted=excluded.redacted',
                (span_id, dev, adapter, kind, s_ms, e_ms, app_name, win_title, dom, cat, plat, red),
            )
            l1_written += 1

            # Mirror non-alive focused/context spans into l0_screen_spans + l0_screen_fts for unified search
            if also_index_l0 and kind == 'focused':
                meta_obj = dict(raw.get('meta') or {})
                meta_obj['adapter'] = adapter
                if plat:
                    meta_obj['platform'] = plat
                body_text = '' if red else rss._scrub_secrets(rfts.normalize_cjk_text(str(raw.get('text_clean') or '')))
                con.execute(
                    'INSERT INTO l0_screen_spans '
                    '(span_id, source_adapter, device_id, ingest_batch_id, capture_kind, start_ms, end_ms, '
                    'app_name, window_title, domain, category, text_source, text_raw, text_clean, redacted, meta_json, '
                    'updated_at_ms) '
                    "VALUES (?, ?, ?, NULL, 'ui_event', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    'ON CONFLICT(span_id) DO UPDATE SET '
                    'end_ms=MAX(l0_screen_spans.end_ms, excluded.end_ms), window_title=excluded.window_title, '
                    'domain=excluded.domain, category=excluded.category, text_raw=excluded.text_raw, '
                    'text_clean=excluded.text_clean, '
                    'redacted=excluded.redacted, meta_json=excluded.meta_json, updated_at_ms=excluded.updated_at_ms',
                    (
                        span_id, adapter, dev, s_ms, e_ms, app_name, win_title, dom, cat,
                        adapter, body_text, body_text, red, json.dumps(meta_obj, ensure_ascii=False), t_now,
                    ),
                )
                if red:
                    rfts.delete_screen_fts(con, span_id)
                else:
                    rfts.upsert_screen_fts(con, span_id, app_name, win_title, dom, body_text)
                l0_written += 1

        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise

    return {
        'ok': True,
        'device_id': device_id,
        'source_adapter': source_adapter,
        'l1_written': l1_written,
        'l0_written': l0_written,
        'redacted': redacted_count,
    }


# ---------------------------------------------------------------------------
# Live Hyprland IPC Helpers (Omarchy Linux)
# ---------------------------------------------------------------------------


def find_hyprland_socket2() -> str | None:
    sig = os.environ.get('HYPRLAND_INSTANCE_SIGNATURE')
    if not sig:
        return None
    xdg = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    for cand in (
        os.path.join(xdg, 'hypr', sig, '.socket2.sock'),
        os.path.join('/tmp', 'hypr', sig, '.socket2.sock'),
    ):
        if os.path.exists(cand):
            return cand
    return None


def query_hyprctl_clients(timeout: float = 2.0) -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            ['hyprctl', 'clients', '-j'],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def parse_hyprland_event_line(line: str) -> tuple[str, str] | None:
    s = line.strip()
    if '>>' not in s:
        return None
    ev, payload = s.split('>>', 1)
    return ev.strip(), payload


def load_push_token(token_file: str | None = None) -> str | None:
    """Return the gateway Bearer token from `token_file`, else from REENG_MCP_TOKEN.

    The file holds the token on its first line, or JSON with `mcp_token` / `token` / `bearer_token`, like the
    gateway's own token file. Raises OSError or ValueError when the file cannot be read.
    """
    if token_file:
        with open(token_file, encoding='utf-8-sig') as fh:
            raw = fh.read().strip()
        if raw.startswith('{'):
            obj = json.loads(raw)
            val = (obj.get('mcp_token') or obj.get('token') or obj.get('bearer_token')) if isinstance(obj, dict) else ''
            return str(val or '').strip() or None
        return (raw.splitlines() or [''])[0].strip() or None
    return (os.environ.get('REENG_MCP_TOKEN') or '').strip() or None


class PushRejected(Exception):
    """The gateway answered 401 or 403: retrying with the same token cannot succeed."""

    def __init__(self, status: int, unsent: int) -> None:
        self.status = status
        self.unsent = unsent
        if status == 401:
            fix = 'the gateway did not accept the token; set --token-file or REENG_MCP_TOKEN to the gateway token'
        else:
            fix = ('the gateway refuses writes; start it with --allow-write, or use a token that is allowed to '
                   'write')
        super().__init__(f'push rejected with HTTP {status}, {unsent} spans not sent: {fix}')


def push_spans_http(
    endpoint_url: str,
    spans: list[dict[str, Any]],
    *,
    token: str,
    device_id: str = DEFAULT_DEVICE_ID,
    device_label: str = DEFAULT_DEVICE_LABEL,
    timeout: float = 5.0,
) -> dict[str, Any]:
    body = json.dumps({
        'device_id': device_id,
        'device_label': device_label,
        'device_kind': 'linux_desktop',
        'source_adapter': ADAPTER_NAME,
        'spans': spans,
    }, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        endpoint_url, data=body, method='POST',
        headers={'Content-Type': 'application/json; charset=utf-8', 'Authorization': f'Bearer {token}'},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def run_live_hyprland_sensor(
    *,
    device_id: str = DEFAULT_DEVICE_ID,
    spool_jsonl: str | None = None,
    push_url: str | None = None,
    push_token: str | None = None,
    poll_interval_s: float = ALIVE_POLL_INTERVAL_S,
    duration_s: float | None = None,
) -> dict[str, Any]:
    """Listen to Hyprland IPC socket2 + periodic `hyprctl clients -j` and emit compressed spans.

    Raises PushRejected when the gateway answers 401 or 403.
    """
    if push_url and not push_token:
        raise ValueError('push_url needs push_token')
    sock_path = find_hyprland_socket2()
    if not sock_path:
        raise RuntimeError('HYPRLAND_INSTANCE_SIGNATURE socket2 not found')

    collector = HyprlandSpanCollector(device_id=device_id)
    emitted_total = 0
    unsent: list[dict[str, Any]] = []
    rejected: int | None = None
    started = time.monotonic()
    last_poll = 0.0

    def emit_batch(batch: list[dict[str, Any]]) -> None:
        nonlocal emitted_total, rejected
        if not batch:
            return
        emitted_total += len(batch)
        if spool_jsonl:
            os.makedirs(os.path.dirname(os.path.abspath(spool_jsonl)), exist_ok=True)
            with open(spool_jsonl, 'a', encoding='utf-8') as f:
                for sp in batch:
                    f.write(json.dumps(sp, ensure_ascii=False) + '\n')
        if push_url:
            unsent.extend(batch)
            if rejected is not None:
                return
            try:
                push_spans_http(push_url, unsent, token=push_token, device_id=device_id)
            except OSError as exc:  # the gateway is off or out of reach: send them along with the next batch
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
                    rejected = exc.code  # stop listening: every later push would be refused the same way
                    return
                print(f'push failed, {len(unsent)} spans waiting: {exc}', file=sys.stderr)
                del unsent[:-MAX_UNSENT_SPANS]
            else:
                unsent.clear()

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(sock_path)
    sock.setblocking(False)
    buf = b''
    try:
        while rejected is None:
            now_mono = time.monotonic()
            if duration_s is not None and (now_mono - started) >= duration_s:
                break
            if (now_mono - last_poll) >= poll_interval_s:
                last_poll = now_mono
                emit_batch(collector.on_clients_snapshot(query_hyprctl_clients()))

            rlist, _, _ = select.select([sock], [], [], 1.0)
            if rlist:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk  # a chunk can end inside a character: decode whole lines
                while b'\n' in buf:
                    line, buf = buf.split(b'\n', 1)
                    parsed = parse_hyprland_event_line(line.decode('utf-8', errors='replace'))
                    if not parsed:
                        continue
                    ev, payload = parsed
                    if ev == 'activewindow' and ',' in payload:
                        app, title = payload.split(',', 1)
                        emit_batch(collector.on_focus_change(app, title))
                    elif ev in ('openwindow', 'closewindow'):
                        emit_batch(collector.on_clients_snapshot(query_hyprctl_clients()))
    finally:
        sock.close()
        emit_batch(collector.flush())

    if rejected is not None:
        raise PushRejected(rejected, len(unsent))
    return {'ok': True, 'device_id': device_id, 'spans_emitted': emitted_total}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog='hyprland_sensor.py', description='ReEng Omarchy Hyprland IPC window sensor')
    ap.add_argument('--device', default=DEFAULT_DEVICE_ID)
    ap.add_argument('--spool', default=None, help='Append compressed WindowSpan JSONL to this path')
    ap.add_argument(
        '--push-url', default=None,
        help='Optional ReEng Realtime API URL (e.g. http://win:8765/v1/sensors/spans). Needs a token from '
             '--token-file or REENG_MCP_TOKEN, and the gateway started with --allow-write. The token travels in '
             'clear text over http://, so push only over an encrypted network such as Tailscale or WireGuard.',
    )
    ap.add_argument(
        '--token-file', default=None,
        help='File holding the gateway Bearer token (first line, or JSON with mcp_token/token/bearer_token). '
             'Default: the REENG_MCP_TOKEN environment variable',
    )
    ap.add_argument('--duration', type=float, default=None, help='Optional run duration in seconds')
    args = ap.parse_args(argv)
    token = None
    if args.push_url:
        try:
            token = load_push_token(args.token_file)
        except (OSError, ValueError) as exc:
            ap.error(f'cannot read --token-file {args.token_file}: {exc}')
        if not token:
            ap.error('--push-url needs the gateway Bearer token: set REENG_MCP_TOKEN or pass --token-file <file>')
    try:
        res = run_live_hyprland_sensor(
            device_id=args.device,
            spool_jsonl=args.spool,
            push_url=args.push_url,
            push_token=token,
            duration_s=args.duration,
        )
    except PushRejected as exc:
        print(exc, file=sys.stderr)
        return EXIT_PUSH_REJECTED
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
