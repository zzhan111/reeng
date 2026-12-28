"""reeng_screen.py — redaction, classification and text helpers for l0_screen_spans.

Every writer of screen spans (screen sources, sensors, the .rcap importer, OCR enrichment) runs its text through
these rules before anything reaches reeng.db:
- Sensitive internal/auth URLs are checked before host stripping; remaining URLs are stripped to
  validated lowercase hostname only (internal schemes ignored).
- Password/auth/incognito/financial windows are redacted (`redacted=1`, empty text, excluded from FTS).
- Inline credential patterns (API keys, GitHub/AWS/Slack tokens, JWTs, `password=...`) are scrubbed to `[secret]`.
- Spurious CJK OCR inter-character spaces are normalized (`reeng_fts.normalize_cjk_text`).
`reredact_screen_spans` re-applies the current rules to spans already stored.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sqlite3
import time
import urllib.parse

import reeng_fts as rfts

FRAME_COALESCE_TEXT_LIMIT = 8000

_AUTH_APPS = frozenset({
    '1password.exe', 'bitwarden.exe', 'keepass.exe', 'keepassxc.exe', 'enpass.exe',
    'lastpass.exe', 'dashlane.exe', 'keeper.exe', 'keeperpasswordmanager.exe',
    'protonpass.exe', 'proton pass.exe',
    'credentialuibroker.exe', 'consent.exe', 'logonui.exe', 'authhost.exe',
})
_AUTH_TITLE_RE = re.compile(
    r'(?i)(?:'
    r'\b(?:1password|bitwarden|keepass|lastpass|dashlane|keeper\s*(?:vault|security|password|web\s+vault)|'
    r'proton\s*pass|authenticator|password\s*manager|'
    r'oauth|2fa|mfa|otp|passcode|passwords?|credentials?|verification\s+code|sign[\s_-]?in|log[\s_-]?in)\b|'
    r'密码|验证码|登录验证'
    r')'
)
_PRIVATE_TITLE_RE = re.compile(r'(?i)(?:\b(?:inprivate|incognito|private\s+browsing)\b|无痕|隐私浏览)')
_FINANCE_RE = re.compile(
    r'(?i)(?:\b(?:icbc|cmbchina|ccb\.com|boc\.cn|abchina|alipay|tenpay|paypal)\b|网银|支付密码|证券交易)'
)
_SENSITIVE_URL_RE = re.compile(
    r'(?i)(?:'
    r'^(?:chrome|edge|brave|vivaldi|opera)://(?:password-manager|settings/passwords|settings/autofill|wallet)|'
    r'^about:logins\b|'
    r'(?:^|[/.])(?:1password|bitwarden|lastpass|dashlane|keepersecurity|pass\.proton\.me)(?:[./:?]|$)|'
    r'/(?:password-manager|passwords|logins|signin|sign-in|login)(?:[/?#]|$)'
    r')'
)
_IGNORED_SCHEMES = (
    'about:', 'chrome:', 'edge:', 'file:', 'devtools:', 'chrome-extension:',
    'moz-extension:', 'extension:', 'view-source:', 'data:', 'blob:', 'javascript:',
    'brave:', 'vivaldi:', 'opera:',
)
_HOSTNAME_LABEL_RE = re.compile(r'^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$')
_TLD_RE = re.compile(r'^(?:[a-z]{2,}|xn--[a-z0-9-]+)$')
_BARE_FILENAME_EXT_RE = re.compile(
    r'(?i)\.(?:txt|md|py|js|ts|json|csv|pdf|png|jpg|jpeg|gif|zip|tar|gz|exe|dll|log|sql|docx|xlsx|pptx)$'
)
_ABS_WIN_PATH_RE = re.compile(r'[A-Za-z]:\\[^\s"\'<>|]+')
_CLOCK_RE = re.compile(r'\b\d{1,2}:\d{2}(?::\d{2})?\b')

_SECRET_BODY_PATTERNS = (
    (
        re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)'),
        '[secret_private_key]',
    ),
    (re.compile(r'\b([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^\s/]+)(@[^/\s@]+)'), r'\1[secret]\3'),
    (re.compile(r'\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}'), '[secret]'),
    (re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b'), '[secret]'),
    (re.compile(r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b'), '[secret]'),
    (re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}\b'), '[secret]'),
    (re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b'), '[secret]'),
    (re.compile(r'(?i)\b(Authorization[ \t]*:[ \t]*Basic[ \t]+)([A-Za-z0-9+/]{8,}=*)'), r'\1[secret]'),
    (re.compile(r'(?i)\b(Bearer)[ \t]+[A-Za-z0-9._~+/-]{12,}=*'), r'\1 [secret]'),
    (re.compile(r'(?i)\b(mysql\b[^\n]*?[ \t](?:-p[ \t]*|--password(?:=|[ \t]+)))([^\s"\']+)'), r'\1[secret]'),
    (re.compile(r'(?i)\b(redis-cli\b[^\n]*?[ \t](?:-a[ \t]*|--pass(?:=|[ \t]+)))([^\s"\']+)'), r'\1[secret]'),
    (
        re.compile(
            r'(?i)\b([A-Za-z0-9_]*(?:password|passwd|pwd|api[_-]?key|secret[_-]?key|secret[_-]?access[_-]?key|'
            r'access[_-]?token|secret|token))([ \t]*[=:][ \t]*)(["\']?)([^\s"\'`]{6,})\3'
        ),
        r'\1\2\3[secret]\3',
    ),
    (re.compile(r'(密码|口令|密钥|验证码)[ \t]*(?:[:：=]|是)[ \t]*([^\s"\'`,，。；！？]{4,})'), r'\1：[secret]'),
)

_MEETING_DOMAIN_RE = re.compile(
    r'(?i)(^|\.)(meet\.google\.com|meeting\.tencent\.com|vc\.feishu\.cn|meetings\.feishu\.cn|zoom\.us|teams\.microsoft\.com)$'
)
_MEETING_TITLE_RE = re.compile(
    r'(视频会议|语音通话|视频通话|钉钉会议|飞书会议|腾讯会议|正在通话|会议中|Zoom Meeting|Huddle)'
)
_MEDIA_EDU_DOMAINS = frozenset({'coursera.org', 'udemy.com', 'edx.org', 'khanacademy.org'})
_MEDIA_ENT_DOMAINS = frozenset({
    'bilibili.com', 'youtube.com', 'youtu.be', 'iqiyi.com', 'youku.com', 'douyin.com', 'netflix.com', 'twitch.tv',
    'music.163.com', 'y.qq.com',
})

_IM_APPS = frozenset(
    {'dingtalk.exe', 'weixin.exe', 'wechat.exe', 'feishu.exe', 'lark.exe', 'qq.exe', 'slack.exe', 'wxwork.exe'}
)
_AI_APPS = frozenset({'alma.exe', 'grok bot.exe', 'gemini.exe', 'claude.exe', 'chatgpt.exe', 'cursor.exe'})
_BROWSER_APPS = frozenset({'chrome.exe', 'msedge.exe', 'firefox.exe', 'brave.exe', 'arc.exe'})
_TERMINAL_APPS = frozenset(
    {'windowsterminal.exe', 'cmd.exe', 'powershell.exe', 'pwsh.exe', 'alacritty.exe', 'wezterm-gui.exe'}
)
_EDITOR_APPS = frozenset({
    'code.exe', 'winword.exe', 'excel.exe', 'powerpnt.exe', 'wps.exe', 'et.exe', 'wpp.exe', 'dingtalkdoc.exe',
    'obsidian.exe', 'notion.exe',
})


def _now_ms() -> int:
    return int(time.time() * 1000)


def _setting(con: sqlite3.Connection, key: str, default=None):
    row = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row[0] if row else default


def _set_setting(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        'INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (key, value),
    )


def _is_valid_host(host: str, *, has_scheme: bool = True) -> bool:
    if not host or any(ch.isspace() for ch in host):
        return False
    if host == 'localhost':
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    try:
        ascii_host = host.encode('idna').decode('ascii').lower()
    except UnicodeError:
        return False
    if '.' not in ascii_host:
        return False
    labels = ascii_host.split('.')
    if not all(_HOSTNAME_LABEL_RE.match(lb) for lb in labels):
        return False
    if not _TLD_RE.match(labels[-1]):
        return False
    return has_scheme or not _BARE_FILENAME_EXT_RE.search(ascii_host)


def _extract_host(browser_url: str | None) -> str | None:
    if not browser_url:
        return None
    u = browser_url.strip()
    if not u:
        return None
    low = u.lower()
    if low.startswith(_IGNORED_SCHEMES):
        return None
    has_scheme = '://' in u
    if not has_scheme:
        if any(ch.isspace() for ch in u) or ('.' not in u and not low.startswith('localhost') and '[' not in u):
            return None
        candidate = 'https://' + u
    else:
        scheme = low.split('://', 1)[0]
        if scheme not in ('http', 'https', 'ws', 'wss'):
            return None
        candidate = u
    try:
        parsed = urllib.parse.urlparse(candidate)
        host = (parsed.hostname or '').lower().strip('.')
        return host if _is_valid_host(host, has_scheme=has_scheme) else None
    except ValueError:
        return None


def _scrub_secrets(text: str) -> str:
    if not text:
        return ''
    out = text
    for pat, repl in _SECRET_BODY_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _domain_matches(domain: str | None, pool: frozenset[str]) -> bool:
    if not domain:
        return False
    return any(domain == d or domain.endswith('.' + d) for d in pool)


def _classify(app_name: str, window_title: str, domain: str | None) -> str:
    app_low = (app_name or '').strip().lower()
    if domain and _MEETING_DOMAIN_RE.search(domain):
        return 'meeting_active'
    if app_low == 'wemeetapp.exe':
        if window_title and window_title.strip() not in ('腾讯会议', '腾讯会议 - 登录'):
            return 'meeting_active'
        return 'other'
    if app_low in _IM_APPS:
        if _MEETING_TITLE_RE.search(window_title or ''):
            return 'meeting_active'
        return 'im_chat_main'
    if app_low in _AI_APPS:
        return 'ai_tool'
    if _domain_matches(domain, _MEDIA_EDU_DOMAINS):
        return 'media_edu'
    if _domain_matches(domain, _MEDIA_ENT_DOMAINS):
        return 'media_ent'
    if app_low in _BROWSER_APPS:
        return 'browser'
    if app_low in _TERMINAL_APPS:
        return 'terminal'
    if app_low in _EDITOR_APPS:
        return 'editor'
    return 'other'


def redact_and_classify(
    app_name: str | None,
    window_title: str | None,
    browser_url: str | None = None,
    text_raw: str | None = None,
) -> dict:
    """Apply pre-storage privacy redaction, URL host stripping, secret scrubbing, and CJK normalization."""
    app = (app_name or '').strip() or 'unknown'
    app_low = app.lower()
    raw_title = (window_title or '').strip()
    raw_url = (browser_url or '').strip()
    domain = _extract_host(raw_url)
    raw_body = text_raw or ''

    if _PRIVATE_TITLE_RE.search(raw_title):
        return {
            'app_name': app,
            'window_title': '[private_browsing]',
            'domain': None,
            'category': 'browser' if app_low in _BROWSER_APPS else 'other',
            'text_raw': '',
            'text_clean': '',
            'redacted': 1,
        }
    if _FINANCE_RE.search(raw_title) or (domain and _FINANCE_RE.search(domain)):
        return {
            'app_name': app,
            'window_title': '[redacted_sensitive]',
            'domain': '[redacted]',
            'category': 'other',
            'text_raw': '',
            'text_clean': '',
            'redacted': 1,
        }
    if (
        app_low in _AUTH_APPS
        or _AUTH_TITLE_RE.search(raw_title)
        or (raw_url and _SENSITIVE_URL_RE.search(raw_url))
    ):
        return {
            'app_name': app,
            'window_title': '[redacted_auth]',
            'domain': None,
            'category': 'other',
            'text_raw': '',
            'text_clean': '',
            'redacted': 1,
        }

    cleaned_title = _ABS_WIN_PATH_RE.sub('[path]', raw_title)
    cleaned_title = _scrub_secrets(cleaned_title)
    cleaned_title = rfts.normalize_cjk_text(cleaned_title)[:120]
    scrubbed_raw = _scrub_secrets(raw_body)
    text_clean = rfts.normalize_cjk_text(scrubbed_raw)
    category = _classify(app, cleaned_title, domain)
    return {
        'app_name': app,
        'window_title': cleaned_title,
        'domain': domain,
        'category': category,
        'text_raw': scrubbed_raw,
        'text_clean': text_clean,
        'redacted': 0,
    }


def _coalesce_norm_text(text: str) -> str:
    """Normalize only clock patterns (HH:MM[:SS]) and whitespace for frame coalescing similarity."""
    if not text:
        return ''
    s = _CLOCK_RE.sub('00:00', text)
    return re.sub(r'\s+', ' ', s).strip()


def _text_hash(text: str) -> str:
    norm = _coalesce_norm_text(text)
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()[:16]


def _can_append_lines(
    existing: str,
    addition: str,
    max_len: int = FRAME_COALESCE_TEXT_LIMIT,
) -> tuple[bool, str]:
    """Check whether new lines from addition fit within max_len; return (fits, merged_text)."""
    if not addition or addition == existing:
        return True, existing
    if not existing:
        return (len(addition) <= max_len), addition[:max_len]
    seen = {ln.strip() for ln in existing.splitlines() if ln.strip()}
    new_lines = [ln for ln in addition.splitlines() if ln.strip() and ln.strip() not in seen]
    if not new_lines:
        return True, existing
    combined = existing + '\n' + '\n'.join(new_lines)
    if len(combined) > max_len:
        return False, existing
    return True, combined


def _append_new_lines(existing: str, addition: str, max_len: int = FRAME_COALESCE_TEXT_LIMIT) -> str:
    """Append genuinely new lines from addition capped at max_len."""
    _, merged = _can_append_lines(existing, addition, max_len)
    if merged == existing and addition and existing and len(existing) < max_len:
        seen = {ln.strip() for ln in existing.splitlines() if ln.strip()}
        new_lines = [ln for ln in addition.splitlines() if ln.strip() and ln.strip() not in seen]
        if new_lines:
            return (existing + '\n' + '\n'.join(new_lines))[:max_len]
    return merged


def _char_bigram_similar(a: str, b: str, threshold: float = 0.90) -> bool:
    na = _coalesce_norm_text(a)
    nb = _coalesce_norm_text(b)
    if na == nb:
        return True
    if not na or not nb:
        return False
    if min(len(na), len(nb)) < 12:
        return False
    sa = {na[i : i + 2] for i in range(len(na) - 1)}
    sb = {nb[i : i + 2] for i in range(len(nb) - 1)}
    union = len(sa | sb)
    return (len(sa & sb) / union) >= threshold if union else True




def reredact_screen_spans(con: sqlite3.Connection, *, page_size: int = 500) -> dict:
    """Re-apply current redaction and secret-scrubbing rules locally in bounded pages."""
    t0 = _now_ms()
    outer_tx = con.in_transaction
    scanned = 0
    newly_redacted = 0
    updated = 0
    deleted_fts = 0
    last_rowid = 0
    now = _now_ms()

    while True:
        rows = con.execute(
            'SELECT rowid, span_id, app_name, window_title, domain, category, text_raw, text_clean, meta_json '
            'FROM l0_screen_spans WHERE redacted = 0 AND rowid > ? ORDER BY rowid ASC LIMIT ?',
            (last_rowid, int(page_size)),
        ).fetchall()
        if not rows:
            break
        last_rowid = int(rows[-1]['rowid'])

        changes: list[tuple] = []
        for r in rows:
            scanned += 1
            dom = r['domain']
            synth_url = f'https://{dom}' if dom and dom != '[redacted]' else None
            rc = redact_and_classify(r['app_name'], r['window_title'], synth_url, r['text_raw'])
            meta_json = r['meta_json'] or '{}'
            if rc['redacted']:
                try:
                    meta_obj = json.loads(meta_json)
                except ValueError:
                    meta_obj = {}
                for k in ('snapshot_path', 'snapshot_frame_id', 'rapidocr_snap', 'rapidocr_done'):
                    meta_obj.pop(k, None)
                meta_json = json.dumps(meta_obj, ensure_ascii=False)
            if (
                rc['redacted'] != 0
                or rc['window_title'] != r['window_title']
                or rc['domain'] != dom
                or rc['category'] != r['category']
                or rc['text_raw'] != r['text_raw']
                or rc['text_clean'] != r['text_clean']
            ):
                changes.append((r['span_id'], r['app_name'], rc, meta_json))

        if changes:
            if not outer_tx:
                con.execute('BEGIN IMMEDIATE')
            try:
                for span_id, app_name, rc, meta_json in changes:
                    con.execute(
                        'UPDATE l0_screen_spans SET window_title=?, domain=?, category=?, text_raw=?, text_clean=?, '
                        'redacted=?, meta_json=?, updated_at_ms=? WHERE span_id=?',
                        (rc['window_title'], rc['domain'], rc['category'], rc['text_raw'], rc['text_clean'],
                         rc['redacted'], meta_json, now, span_id),
                    )
                    if rc['redacted']:
                        rfts.delete_screen_fts(con, span_id)
                        newly_redacted += 1
                        deleted_fts += 1
                    else:
                        rfts.upsert_screen_fts(
                            con, span_id, app_name, rc['window_title'], rc['domain'], rc['text_clean']
                        )
                        updated += 1
                if not outer_tx:
                    con.commit()
            except BaseException:
                if not outer_tx and con.in_transaction:
                    con.rollback()
                raise

        if len(rows) < int(page_size):
            break

    return {
        'ok': True,
        'scanned': scanned,
        'newly_redacted': newly_redacted,
        'updated': updated,
        'deleted_fts': deleted_fts,
        'took_ms': _now_ms() - t0,
    }
