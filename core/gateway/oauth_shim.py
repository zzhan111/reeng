"""oauth_shim.py — minimal, stateless, single-user OAuth 2.1 for claude.ai custom connectors.

claude.ai's custom connector UI only offers OAuth or no auth (no static Bearer header), so the cloud
gateway needs an authorization server in front of `/mcp`. This shim implements just enough of
RFC 9728 / RFC 8414 / RFC 7591 / OAuth 2.1 (authorization code + PKCE S256 + refresh) for that:

- Everything is an HMAC-signed blob (client ids, auth codes, access and refresh tokens). No state is
  persisted, so a gateway restart does not log the connector out.
- The signing key is derived from one existing static gateway token (the "approver"). Typing that token
  on the consent page is the only way to obtain an authorization code; rotating it revokes every OAuth
  token at once.
- Redirect URIs are restricted to an allowlist (claude.ai / claude.com by default).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import threading
import time
import urllib.parse
from collections.abc import Iterable
from typing import Any

ACCESS_TTL_S = 3600
REFRESH_TTL_S = 90 * 86400
CODE_TTL_S = 300
CLIENT_TTL_S = 10 * 365 * 86400
DEFAULT_REDIRECT_PREFIXES = ('https://claude.ai/', 'https://claude.com/')
_MAX_USED_CODES = 4096


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def _utf8(text: str) -> bytes:
    return text.encode('utf-8', 'surrogatepass')


def same_secret(given: str, expected: str) -> bool:
    """Constant-time comparison for any text a client sends; `hmac.compare_digest` raises on non-ASCII strings."""
    return hmac.compare_digest(_utf8(given), _utf8(expected))


def header_safe(text: str) -> bool:
    """True when every character is printable ASCII (0x21-0x7E), so the text can go into a header unchanged."""
    return all('!' <= ch <= '~' for ch in text)


def _split_https_url(url: Any) -> urllib.parse.SplitResult | None:
    """Parse an absolute https URL that is safe to redirect to, or return None.

    The character check runs before `urlsplit`, which silently drops TAB, CR and LF, so a URL holding CRLF would
    otherwise parse as a clean one and still reach the Location header unchanged.
    """
    if not isinstance(url, str) or not header_safe(url) or '\\' in url or '#' in url:
        return None
    try:
        split = urllib.parse.urlsplit(url)
        split.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return None
    if split.scheme != 'https' or not split.hostname or '@' in split.netloc:
        return None
    return split


def _origin(split: urllib.parse.SplitResult) -> tuple[str, str, int]:
    return split.scheme, (split.hostname or '').lower(), split.port or 443


def _oauth_error(status: int, code: str, desc: str) -> tuple[int, dict[str, Any]]:
    return status, {'error': code, 'error_description': desc}


class OAuthShim:
    def __init__(
        self,
        *,
        approver_label: str,
        approver_secret: str,
        public_base_url: str | None = None,
        redirect_prefixes: Iterable[str] | None = None,
    ) -> None:
        if not approver_secret:
            raise ValueError('oauth approver secret required')
        self.label = approver_label
        self._passcode = approver_secret
        self._key = hmac.new(approver_secret.encode('utf-8'), b'reeng-oauth-v1', hashlib.sha256).digest()
        self.public_base_url = (public_base_url or '').strip().rstrip('/') or None
        prefixes = tuple(p.strip() if isinstance(p, str) else p for p in (redirect_prefixes or ()))
        self.redirect_prefixes = tuple(p for p in prefixes if p != '') or DEFAULT_REDIRECT_PREFIXES
        self._prefix_parts: list[tuple[tuple[str, str, int], str]] = []
        for p in self.redirect_prefixes:
            split = _split_https_url(p)
            if split is None or split.query:
                raise ValueError(f'oauth redirect_prefixes entry {p!r} must be an https URL without query or fragment')
            self._prefix_parts.append((_origin(split), split.path))
        self._used_codes: dict[str, float] = {}
        self._lock = threading.Lock()

    # ---- signed blobs -------------------------------------------------
    def _mac(self, typ: str, raw: str) -> str:
        return _b64e(hmac.new(self._key, _utf8(f'{typ}.{raw}'), hashlib.sha256).digest())

    def _sign(self, typ: str, payload: dict[str, Any], ttl_s: int) -> str:
        body = dict(payload)
        body.update(exp=int(time.time()) + ttl_s, jti=secrets.token_hex(8))
        raw = _b64e(json.dumps(body, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))
        return f'{raw}.{self._mac(typ, raw)}'

    def _verify(self, typ: str, token: str) -> dict[str, Any] | None:
        raw, sep, sig = (token or '').partition('.')
        if not sep or not raw or not sig:
            return None
        if not same_secret(sig, self._mac(typ, raw)):
            return None
        try:
            body = json.loads(_b64d(raw).decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(body, dict) or int(body.get('exp') or 0) < time.time():
            return None
        return body

    def verify_access(self, token: str) -> str | None:
        body = self._verify('access', token)
        return str(body.get('sub')) if body and body.get('sub') else None

    # ---- discovery ----------------------------------------------------
    def base_url(self, host_header: str) -> str:
        if self.public_base_url:
            return self.public_base_url
        host = (host_header or '').strip() or 'localhost'
        return f'https://{host}'

    def protected_resource_metadata(self, base: str) -> dict[str, Any]:
        return {
            'resource': f'{base}/mcp',
            'authorization_servers': [base],
            'bearer_methods_supported': ['header'],
        }

    def authorization_server_metadata(self, base: str) -> dict[str, Any]:
        return {
            'issuer': base,
            'authorization_endpoint': f'{base}/authorize',
            'token_endpoint': f'{base}/token',
            'registration_endpoint': f'{base}/register',
            'response_types_supported': ['code'],
            'grant_types_supported': ['authorization_code', 'refresh_token'],
            'code_challenge_methods_supported': ['S256'],
            'token_endpoint_auth_methods_supported': ['none'],
        }

    # ---- dynamic client registration (RFC 7591) -----------------------
    def _redirect_ok(self, uri: Any) -> bool:
        """Allowlist check for a redirect URI: same scheme, host and port as a prefix, path on a segment boundary."""
        split = _split_https_url(uri)
        if split is None:
            return False
        if any(seg.lower().replace('%2e', '.') in ('.', '..') for seg in split.path.split('/')):
            return False
        origin = _origin(split)
        for p_origin, p_path in self._prefix_parts:
            if origin != p_origin:
                continue
            base = p_path.rstrip('/')
            if not base or split.path == p_path or split.path.startswith(base + '/'):
                return True
        return False

    def register(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        uris = body.get('redirect_uris')
        if not isinstance(uris, list) or not uris or len(uris) > 8:
            return _oauth_error(400, 'invalid_redirect_uri', 'redirect_uris required')
        if not all(self._redirect_ok(u) for u in uris):
            return _oauth_error(400, 'invalid_redirect_uri', 'redirect_uri not allowed')
        name = str(body.get('client_name') or 'client')[:80]
        client_id = self._sign('client', {'ru': uris, 'name': name}, CLIENT_TTL_S)
        return 201, {
            'client_id': client_id,
            'client_name': name,
            'redirect_uris': uris,
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'],
            'token_endpoint_auth_method': 'none',
        }

    # ---- authorization endpoint ---------------------------------------
    def check_authorize_request(self, params: dict[str, str]) -> tuple[dict[str, Any] | None, str | None]:
        """Validate /authorize params. Returns (client_body, error_text); never redirects on error."""
        client = self._verify('client', params.get('client_id', ''))
        if client is None:
            return None, 'unknown or expired client_id'
        if params.get('redirect_uri') not in client.get('ru', []):
            return None, 'redirect_uri not registered for this client'
        # Clients registered before this check existed still carry their redirect_uri in a 10-year client_id
        if not self._redirect_ok(params.get('redirect_uri')):
            return None, 'redirect_uri not allowed'
        if params.get('response_type') != 'code':
            return None, 'response_type must be code'
        if not params.get('code_challenge') or params.get('code_challenge_method') != 'S256':
            return None, 'PKCE S256 code_challenge required'
        return client, None

    def authorize_page(self, params: dict[str, str], *, client_name: str, error: str | None = None) -> str:
        hidden = ''.join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(params.get(k, ""))}">'
            for k in ('client_id', 'redirect_uri', 'response_type', 'code_challenge', 'code_challenge_method',
                      'state', 'scope', 'resource')
        )
        err = f'<p class="err">{html.escape(error)}</p>' if error else ''
        return (
            '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>ReEng MCP</title><style>body{font:16px system-ui;max-width:26rem;margin:15vh auto;padding:0 1rem}'
            'input{width:100%;box-sizing:border-box;padding:.6rem;margin:.5rem 0;font:inherit}'
            'button{padding:.6rem 1.2rem;font:inherit}.err{color:#b00020}</style>'
            f'<h2>Authorize {html.escape(client_name)}</h2>'
            '<p>Grant this app access to your ReEng memory. Enter the gateway token to approve.</p>'
            f'{err}<form method="post" action="/authorize">{hidden}'
            '<input type="password" name="passcode" placeholder="gateway token" autocomplete="off" autofocus>'
            '<button type="submit">Approve</button></form>'
        )

    def authorize_submit(self, params: dict[str, str]) -> tuple[str | None, str | None]:
        """Returns (redirect_url, error). Error means the passcode (or request) was rejected."""
        client, err = self.check_authorize_request(params)
        if client is None:
            return None, err
        if not same_secret(params.get('passcode', ''), self._passcode):
            return None, 'wrong token'
        code = self._sign('code', {
            'cid': params['client_id'],
            'ru': params['redirect_uri'],
            'cc': params['code_challenge'],
            'sub': self.label,
        }, CODE_TTL_S)
        query = {'code': code}
        if params.get('state'):
            query['state'] = params['state']
        sep = '&' if '?' in params['redirect_uri'] else '?'
        return params['redirect_uri'] + sep + urllib.parse.urlencode(query), None

    # ---- token endpoint -----------------------------------------------
    def _issue(self, client_id: str) -> dict[str, Any]:
        base = {'cid': client_id, 'sub': self.label}
        return {
            'access_token': self._sign('access', base, ACCESS_TTL_S),
            'token_type': 'Bearer',
            'expires_in': ACCESS_TTL_S,
            'refresh_token': self._sign('refresh', base, REFRESH_TTL_S),
        }

    def _claim_code(self, jti: str, exp: int) -> bool:
        now = time.time()
        with self._lock:
            for k in [k for k, v in self._used_codes.items() if v < now]:
                self._used_codes.pop(k, None)
            if jti in self._used_codes or len(self._used_codes) >= _MAX_USED_CODES:
                return False
            self._used_codes[jti] = float(exp)
            return True

    def token(self, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        grant = form.get('grant_type', '')
        client_id = form.get('client_id', '')
        if self._verify('client', client_id) is None:
            return _oauth_error(401, 'invalid_client', 'unknown or expired client_id')
        if grant == 'authorization_code':
            body = self._verify('code', form.get('code', ''))
            if body is None or body.get('cid') != client_id or body.get('ru') != form.get('redirect_uri'):
                return _oauth_error(400, 'invalid_grant', 'invalid or expired code')
            challenge = _b64e(hashlib.sha256(form.get('code_verifier', '').encode('utf-8')).digest())
            if not same_secret(challenge, str(body.get('cc'))):
                return _oauth_error(400, 'invalid_grant', 'PKCE verification failed')
            if not self._claim_code(str(body.get('jti')), int(body.get('exp') or 0)):
                return _oauth_error(400, 'invalid_grant', 'code already used')
            return 200, self._issue(client_id)
        if grant == 'refresh_token':
            body = self._verify('refresh', form.get('refresh_token', ''))
            if body is None or body.get('cid') != client_id:
                return _oauth_error(400, 'invalid_grant', 'invalid or expired refresh_token')
            return 200, self._issue(client_id)
        return _oauth_error(400, 'unsupported_grant_type', 'authorization_code or refresh_token only')
