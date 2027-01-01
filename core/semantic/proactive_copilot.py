"""proactive_copilot.py — Proactive Memory Copilot (Morning Radar, Evening Report, Real-Time Pre-Meeting Brief).

Shifts ReEng from passive pull to proactive push with strict privacy & anti-spam guardrails:
- Idempotent dispatch ledger (`proactive_dispatches` with `dedup_key` + per-target cooldown).
- Privacy-safe by default: excludes `tombstoned`, `local_private_lock`, `declined_must_purge`,
  and `regulated_restricted` scenes, and scrubs inline secrets & absolute local paths.
- Real-time meeting/call window detector for Chinese/global office apps (DingTalk, WeMeet, Feishu,
  WeChat, WXWork, Zoom, Teams, Slack, and browser meeting tabs) augmented with CPU semantic vectors.
- Pure-stdlib multi-channel delivery: Windows native Toast, Linux `notify-send`, DingTalk/Feishu/
  Slack/Bark/Generic Webhooks, plus read-only `query_proactive_feed` for Grok Bot / Alma / Desktop UI.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

import reeng_fts as rfts
import reeng_query as rq

from . import collaboration as collab
from . import l3_engine as l3
from . import schema as sem_schema
from . import semantic_db as sdb
from . import speaker_claim as spk_claim
from .ulid import new_ulid

# Chat apps: a window of theirs is a call only when its title says so
_IM_APPS = frozenset({
    'dingtalk.exe', 'dingtalk',
    'feishu.exe', 'feishu', 'lark.exe', 'lark',
    'weixin.exe', 'wechat.exe', 'wechat',
    'wxwork.exe', 'wxwork',
    'slack.exe', 'slack',
})
_MEETING_APPS = _IM_APPS | {
    'wemeetapp.exe', 'wemeet',
    'zoom.exe', 'zoom',
    'teams.exe', 'ms-teams.exe', 'teams',
}

_BROWSER_APPS = frozenset({
    'chrome.exe', 'chrome', 'msedge.exe', 'msedge', 'firefox.exe', 'firefox',
    'brave.exe', 'brave', 'chromium', 'arc.exe',
})

_AUTH_OR_PRIVATE_TITLE_RE = re.compile(
    r'(?i)(1password|bitwarden|keepass|password|密码|登录|login|oauth|2fa|验证码|无痕|incognito|inprivate|网银|支付宝|银行)'
)

_ACTIVE_CALL_CUE_RE = re.compile(
    r'(?i)(语音通话|视频通话|视频会议|语音会议|腾讯会议|钉钉会议|飞书会议|企业微信会议|正在通话|通话中|会议中|'
    r'Zoom Meeting|Google Meet|Microsoft Teams|Huddle|Call with|Meeting)'
)

_IDLE_TITLES = frozenset({
    '', '钉钉', 'dingtalk', '微信', 'wechat', 'weixin', '飞书', 'feishu', 'lark',
    '企业微信', 'wxwork', '腾讯会议', 'wemeet', 'zoom', 'zoom workplace', 'slack',
    'microsoft teams', '设置', 'settings', '消息', '通讯录', '工作台',
})

_TOPIC_CLEAN_RE = re.compile(
    r'(?i)\b(?:zoom meeting|google meet|microsoft teams|huddle|chrome|edge|firefox)\b'
    r'|(?:腾讯会议|钉钉会议|飞书会议|企业微信会议|钉钉|微信|飞书|企业微信|视频会议|语音会议|语音通话|视频通话|正在通话|通话中|的会议|的通话)'
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _load_known_person_names(con: sqlite3.Connection) -> list[str]:
    if not rfts.has_table(con, 'speaker_registry'):
        return []
    names: list[str] = []
    for r in con.execute(
        "SELECT display_name FROM speaker_registry WHERE is_self = 0 AND name_source IN ('claimed', 'context_inferred')"
    ):
        nm = spk_claim._valid_person_name(r['display_name'])
        if nm and nm not in names:
            names.append(nm)
    names.sort(key=len, reverse=True)
    return names


def detect_meeting_context(
    app_name: str,
    window_title: str,
    *,
    known_people: list[str] | None = None,
) -> dict[str, Any]:
    """Whether `(app_name, window_title)` is an active meeting or call, and with whom or about what."""
    app_raw = str(app_name or '').strip()
    app_low = os.path.basename(app_raw).lower()
    title = str(window_title or '').strip()
    title_low = title.lower()

    if not title or title_low in _IDLE_TITLES:
        return {'is_meeting': False, 'reason': 'idle_or_empty_title'}
    if _AUTH_OR_PRIVATE_TITLE_RE.search(title):
        return {'is_meeting': False, 'reason': 'redacted_auth_or_private'}

    is_mtg_app = app_low in _MEETING_APPS
    is_browser = app_low in _BROWSER_APPS
    has_call_cue = bool(_ACTIVE_CALL_CUE_RE.search(title))

    if is_browser:
        if not has_call_cue:
            return {'is_meeting': False, 'reason': 'browser_non_meeting'}
    elif not is_mtg_app:
        return {'is_meeting': False, 'reason': 'non_meeting_app'}
    elif app_low in _IM_APPS and not has_call_cue:
        return {'is_meeting': False, 'reason': 'im_non_call_window'}

    person = spk_claim._extract_name_from_title(title)

    if not person and known_people:
        for nm in known_people:
            if nm in title:
                person = nm
                break

    cleaned = _TOPIC_CLEAN_RE.sub(' ', title)
    if person:
        cleaned = cleaned.replace(person, ' ')
    cleaned = re.sub(r'[\-\–\—\|:/\\()（）\[\]【】·,，。]+', ' ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    # Strip trailing browser tab suffixes or meeting IDs (pure digits)
    tokens = [t for t in cleaned.split() if len(t) >= 2 and not re.fullmatch(r'[\d\-]+', t)]
    project = ' '.join(tokens[:4]).strip() or None
    if project and spk_claim._valid_person_name(project) is None and len(project) < 2:
        project = None

    target_label = ' / '.join(x for x in (person, project) if x)
    if not target_label:
        return {'is_meeting': False, 'reason': 'no_identifiable_target', 'app_name': app_raw}

    return {
        'is_meeting': True,
        'app_name': app_raw,
        'person': person,
        'project': project,
        'target_label': target_label,
    }


# ---------------------------------------------------------------------------
# Dispatch Persistence & Anti-Spam Cooldown
# ---------------------------------------------------------------------------


def _persist_dispatch(
    con: sqlite3.Connection,
    *,
    dedup_key: str,
    trigger_kind: str,
    title: str,
    summary_text: str,
    markdown: str,
    target_label: str,
    now_ms: int,
) -> tuple[dict[str, Any], bool]:
    """Store a card under its `dedup_key`. Returns `(card, whether it is still to be delivered)`.

    A card that reached somebody stays as it is. One that reached nobody (all channels failed, the process was
    killed, a dry run) is replaced, so that a second run on the same day sends it.
    """
    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        cur = con.execute(
            'INSERT INTO proactive_dispatches '
            '(dispatch_id, dedup_key, trigger_kind, title, summary_text, markdown, target_label, channel_results, '
            'status, privacy_safe, created_at_ms, delivered_at_ms) '
            "VALUES (?, ?, ?, ?, ?, ?, ?, '{}', 'created', 1, ?, NULL) "
            'ON CONFLICT(dedup_key) DO UPDATE SET title = excluded.title, summary_text = excluded.summary_text, '
            'markdown = excluded.markdown, created_at_ms = excluded.created_at_ms '
            "WHERE status IN ('created', 'failed')",
            (
                new_ulid('pdisp_', ts_ms=now_ms), dedup_key, trigger_kind,
                collab._scrub_export_text(title)[:120], collab._scrub_export_text(summary_text)[:400],
                collab._scrub_export_text(markdown), collab._scrub_export_text(target_label)[:80], now_ms,
            ),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise
    row = con.execute('SELECT * FROM proactive_dispatches WHERE dedup_key = ?', (dedup_key,)).fetchone()
    return _row_to_dispatch(row), cur.rowcount > 0


def _update_dispatch_delivery(
    con: sqlite3.Connection,
    dispatch_id: str,
    channel_results: dict[str, Any],
    *,
    now_ms: int,
) -> dict[str, Any]:
    if not channel_results:
        status = 'delivered'
    else:
        oks = [bool(v.get('ok')) if isinstance(v, dict) else (v == 'ok') for v in channel_results.values()]
        if all(oks):
            status = 'delivered'
        elif any(oks):
            status = 'partial'
        else:
            status = 'failed'

    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        con.execute(
            'UPDATE proactive_dispatches SET channel_results=?, status=?, delivered_at_ms=? WHERE dispatch_id=?',
            (
                json.dumps(channel_results, ensure_ascii=False), status,
                now_ms if status in ('delivered', 'partial') else None, dispatch_id,
            ),
        )
        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise
    row = con.execute('SELECT * FROM proactive_dispatches WHERE dispatch_id = ?', (dispatch_id,)).fetchone()
    return _row_to_dispatch(row)


def _row_to_dispatch(row: sqlite3.Row) -> dict[str, Any]:
    try:
        ch_res = json.loads(row['channel_results'] or '{}')
    except (TypeError, ValueError):
        ch_res = {}
    return {
        'dispatch_id': str(row['dispatch_id']),
        'dedup_key': str(row['dedup_key']),
        'trigger_kind': str(row['trigger_kind']),
        'title': str(row['title']),
        'summary_text': str(row['summary_text']),
        'markdown': str(row['markdown']),
        'target_label': str(row['target_label']),
        'channel_results': ch_res,
        'status': str(row['status']),
        'privacy_safe': bool(row['privacy_safe']),
        'created_at_ms': int(row['created_at_ms']),
        'delivered_at_ms': int(row['delivered_at_ms']) if row['delivered_at_ms'] is not None else None,
    }


# ---------------------------------------------------------------------------
# Multi-Channel Delivery (Zero External Dependencies)
# ---------------------------------------------------------------------------


# The script is a constant: titles and bodies come from meetings, chats and webhooks, so they reach PowerShell only
# as data in REENG_TOAST_XML and never as script text.
_WIN_TOAST_PS = (
    "$ErrorActionPreference = 'Stop'; "
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | "
    "Out-Null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | "
    "Out-Null; "
    "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; $doc.LoadXml($env:REENG_TOAST_XML); "
    "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc; "
    "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)"
)
# Characters XML 1.0 does not allow: C0 controls other than tab/LF/CR, lone surrogates, U+FFFE and U+FFFF
_XML_INVALID_RE = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


def _win_toast_xml(title: str, body: str) -> str:
    def text(s: str, limit: int) -> str:
        return _xml_escape(_XML_INVALID_RE.sub('', s)[:limit], {'"': '&quot;', "'": '&apos;'})

    return (
        '<toast><visual><binding template="ToastGeneric">'
        f'<text>{text(title, 80)}</text><text>{text(body, 240)}</text>'
        '</binding></visual></toast>'
    )


def _send_win_toast(title: str, body: str) -> dict[str, Any]:
    if sys.platform != 'win32':
        return {'ok': False, 'skipped': 'not_win32'}
    try:
        proc = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', _WIN_TOAST_PS],
            env={**os.environ, 'REENG_TOAST_XML': _win_toast_xml(title, body)},
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return {'ok': True}
        return {'ok': False, 'error': (proc.stderr or proc.stdout or f'rc={proc.returncode}')[:200]}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': str(exc)[:200]}


def _send_linux_notify(title: str, body: str) -> dict[str, Any]:
    if not shutil.which('notify-send'):
        return {'ok': False, 'skipped': 'notify_send_missing'}
    try:
        proc = subprocess.run(
            ['notify-send', '-a', 'ReEng', title[:80], body[:240]],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return {'ok': proc.returncode == 0, **({'error': proc.stderr[:200]} if proc.returncode != 0 else {})}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': str(exc)[:200]}


def _http_post_json(
    url: str, payload: dict[str, Any], *, headers: dict[str, str] | None = None, timeout: float = 12.0
) -> dict[str, Any]:
    hdrs = {'Content-Type': 'application/json; charset=utf-8', 'User-Agent': 'reeng-proactive/1.0'}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'), headers=hdrs, method='POST'
    )
    host = (urllib.parse.urlparse(url).hostname or '').lower()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ('127.0.0.1', 'localhost', '::1')
        else None
    )
    try:
        ctx_resp = (
            opener.open(req, timeout=timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
        )
        with ctx_resp as resp:
            return {'ok': 200 <= resp.status < 300, 'status': resp.status}
    except urllib.error.HTTPError as err:
        with err:
            return {'ok': False, 'status': err.code, 'error': str(err)[:180]}
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': str(exc)[:180]}


def _send_webhook(wcfg: dict[str, Any], dispatch: dict[str, Any]) -> dict[str, Any]:
    kind = str(wcfg.get('type') or 'generic').strip().lower()
    url = str(wcfg.get('url') or '').strip()
    if not url:
        return {'ok': False, 'error': 'missing_url'}
    title = dispatch['title']
    summary = dispatch['summary_text']
    md = dispatch['markdown']

    if kind == 'dingtalk':
        secret = str(wcfg.get('secret') or '').strip()
        if secret:
            ts = str(int(time.time() * 1000))
            sign_raw = f'{ts}\n{secret}'.encode()
            sig = urllib.parse.quote_plus(
                base64.b64encode(hmac.new(secret.encode('utf-8'), sign_raw, hashlib.sha256).digest()).decode('ascii')
            )
            sep = '&' if '?' in url else '?'
            url = f'{url}{sep}timestamp={ts}&sign={sig}'
        return _http_post_json(url, {'msgtype': 'markdown', 'markdown': {'title': title, 'text': md[:3800]}})

    if kind == 'feishu':
        payload: dict[str, Any] = {'msg_type': 'text', 'content': {'text': f'{title}\n\n{md[:3500]}'}}
        secret = str(wcfg.get('secret') or '').strip()
        if secret:
            ts = str(int(time.time()))
            string_to_sign = f'{ts}\n{secret}'.encode()
            sig = base64.b64encode(hmac.new(string_to_sign, b'', hashlib.sha256).digest()).decode('ascii')
            payload['timestamp'] = ts
            payload['sign'] = sig
        return _http_post_json(url, payload)

    if kind == 'slack':
        return _http_post_json(url, {'text': f'*{title}*\n{md[:3500]}'})

    if kind == 'bark':
        return _http_post_json(url, {'title': title, 'body': summary, 'group': 'ReEng'})

    hdrs = wcfg.get('headers') if isinstance(wcfg.get('headers'), dict) else None
    return _http_post_json(url, {
        'dispatch_id': dispatch['dispatch_id'],
        'trigger_kind': dispatch['trigger_kind'],
        'title': title,
        'summary_text': summary,
        'markdown': md,
        'target_label': dispatch['target_label'],
    }, headers=hdrs)


def deliver_dispatch(dispatch: dict[str, Any], channels_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Deliver a proactive dispatch across configured channels."""
    cfg = channels_cfg or {}
    results: dict[str, Any] = {}
    if cfg.get('win_toast', sys.platform == 'win32'):
        results['win_toast'] = _send_win_toast(dispatch['title'], dispatch['summary_text'])
    if cfg.get('linux_notify', False):
        results['linux_notify'] = _send_linux_notify(dispatch['title'], dispatch['summary_text'])
    for idx, wcfg in enumerate(cfg.get('webhooks') or []):
        if not isinstance(wcfg, dict) or not wcfg.get('enabled', True):
            continue
        wname = str(wcfg.get('name') or f"webhook_{idx + 1}")
        results[wname] = _send_webhook(wcfg, dispatch)
    return results


def _dispatch(
    con: sqlite3.Connection,
    *,
    channels_cfg: dict[str, Any] | None,
    dry_run: bool,
    now_ms: int | None,
    **card: str,
) -> dict[str, Any]:
    """Store a card and deliver it, unless it was delivered before. A dry run only stores it."""
    sem_schema.ensure_semantic_schema(con)
    ts_now = _now_ms() if now_ms is None else int(now_ms)
    disp, to_deliver = _persist_dispatch(con, **card, now_ms=ts_now)
    if not to_deliver:
        return {'ok': True, 'triggered': False, 'reason': 'already_dispatched', 'dispatch': disp}
    if not dry_run:
        ch_res = deliver_dispatch(disp, channels_cfg)
        disp = _update_dispatch_delivery(con, disp['dispatch_id'], ch_res, now_ms=ts_now)
    return {'ok': True, 'triggered': True, 'dispatch': disp}


# ---------------------------------------------------------------------------
# High-Level Trigger Functions
# ---------------------------------------------------------------------------


def run_morning_radar(
    con: sqlite3.Connection,
    *,
    date: str | None = None,
    channels_cfg: dict[str, Any] | None = None,
    force: bool = False,
    dry_run: bool = False,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Generate and deliver the daily 09:00 Morning Commitments Radar (idempotent per day)."""
    cfg = cfg or rq.load_ro_config()
    blocked = sdb.blocked_scene_ids(con)
    radar = collab.generate_morning_radar(con, date=date, exclude_scene_ids=blocked, tz_mode=tz_mode, cfg=cfg)
    tdate = str(radar['date'])
    dedup_key = f'morning_radar:{tdate}' if not force else f'morning_radar:{tdate}:{_now_ms()}'

    title = f"ReEng 晨间承诺雷达 · {tdate}"
    summary = (
        f"逾期 {len(radar['overdue'])} · 今日到期 {len(radar['due_today'])} · "
        f"近7日 {len(radar['upcoming_7d'])} · 待认领说话人 {radar['pending_speaker_claims']}"
    )
    return _dispatch(
        con,
        dedup_key=dedup_key,
        trigger_kind='morning_radar',
        title=title,
        summary_text=summary,
        markdown=radar['markdown'],
        target_label=tdate,
        channels_cfg=channels_cfg,
        dry_run=dry_run,
        now_ms=now_ms,
    )


def run_evening_report(
    con: sqlite3.Connection,
    *,
    date: str | None = None,
    channels_cfg: dict[str, Any] | None = None,
    force: bool = False,
    dry_run: bool = False,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Generate and deliver the daily 18:30 Evidence-Backed Work Report (idempotent per day).

    Before noon it is about the day before: a run that comes late, after midnight or the next morning, would find
    nothing in the day that has just begun, and would use up that day's report.
    """
    cfg = cfg or rq.load_ro_config()
    if date is None:
        tz, _, _ = rq.resolve_tz(tz_mode, cfg)
        ts_now = _now_ms() if now_ms is None else int(now_ms)
        date = dt.datetime.fromtimestamp(ts_now / 1000.0 - 12 * 3600, tz=tz).strftime('%Y-%m-%d')
    blocked = sdb.blocked_scene_ids(con)
    rep = collab.generate_daily_report(
        con, date=date, days=1, exclude_scene_ids=blocked, include_screen=False, tz_mode=tz_mode, cfg=cfg,
    )
    tdate = str(rep['period'])
    dedup_key = f'evening_report:{tdate}' if not force else f'evening_report:{tdate}:{_now_ms()}'

    title = f"ReEng 有据工作日报 · {tdate}"
    summary = (
        f"工作场景 {len(rep['work_scenes'])} 场 · 沉淀事实 {rep['facts_total']} 条 · "
        f"新增未结承诺 {rep['open_commitments_total']} 条"
    )
    return _dispatch(
        con,
        dedup_key=dedup_key,
        trigger_kind='evening_report',
        title=title,
        summary_text=summary,
        markdown=rep['markdown'],
        target_label=tdate,
        channels_cfg=channels_cfg,
        dry_run=dry_run,
        now_ms=now_ms,
    )


def trigger_pre_meeting_brief(
    con: sqlite3.Connection,
    *,
    app_name: str,
    window_title: str,
    cooldown_min: int = 45,
    days: int = 30,
    channels_cfg: dict[str, Any] | None = None,
    dry_run: bool = False,
    embedder: Any = None,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Detect an active meeting/call window and proactively push a 10-second brief (with cooldown & vector recall)."""
    sem_schema.ensure_semantic_schema(con)
    cfg = cfg or rq.load_ro_config()
    ts_now = _now_ms() if now_ms is None else int(now_ms)
    known = _load_known_person_names(con)
    ctx = detect_meeting_context(app_name, window_title, known_people=known)
    if not ctx.get('is_meeting'):
        return {'ok': True, 'triggered': False, 'reason': ctx.get('reason') or 'not_meeting'}

    target_label = str(ctx['target_label'])
    cooldown_ms = max(1, int(cooldown_min)) * 60_000
    recent = con.execute(
        "SELECT dispatch_id, created_at_ms FROM proactive_dispatches "
        "WHERE trigger_kind = 'pre_meeting_brief' AND target_label = ? AND created_at_ms >= ? "
        'ORDER BY created_at_ms DESC LIMIT 1',
        (target_label, ts_now - cooldown_ms),
    ).fetchone()
    if recent is not None:
        return {
            'ok': True,
            'triggered': False,
            'reason': 'cooldown_active',
            'target_label': target_label,
            'last_dispatch_id': str(recent['dispatch_id']),
        }

    blocked = sdb.blocked_scene_ids(con)
    brief = collab.generate_pre_meeting_brief(
        con,
        person=ctx.get('person'),
        project=ctx.get('project'),
        days=days,
        exclude_scene_ids=blocked,
        tz_mode=tz_mode,
        cfg=cfg,
        now_ms=ts_now,
    )

    # Augment with CPU semantic vector recall if exact FTS hits are sparse
    vec_facts: list[dict[str, Any]] = []
    if len(brief['active_facts']) < 3:
        mf_vec = l3.query_memory_facts(
            con,
            query=target_label,
            status='active',
            limit=5,
            exclude_scene_ids=blocked,
            embedder=embedder,
            tz_mode=tz_mode,
            cfg=cfg,
        )
        seen_fids = {f['fact_id'] for f in brief['active_facts']}
        for f in mf_vec.get('facts') or []:
            if f['fact_id'] not in seen_fids:
                vec_facts.append(f)

    total_items = (
        len(brief['open_commitments'])
        + len(brief['active_facts'])
        + len(brief['open_questions'])
        + len(vec_facts)
    )
    if total_items == 0:
        return {'ok': True, 'triggered': False, 'reason': 'no_relevant_memory', 'target_label': target_label}

    md = brief['markdown']
    if vec_facts:
        extra = ['\n## 语义关联历史记忆']
        for vf in vec_facts[:4]:
            extra.append(f"- [{vf['fact_type']}] {vf['object_value']}（{vf['valid_from_iso'][:10]}）")
        md = md.rstrip() + '\n' + '\n'.join(extra) + '\n'

    bucket = ts_now // cooldown_ms
    dedup_key = f'pre_meeting:{target_label}:{bucket}'
    title = f"会前 10 秒简报 · {target_label}"
    summary = (
        f"未结承诺 {len(brief['open_commitments'])} 条 · "
        f"相关事实 {len(brief['active_facts']) + len(vec_facts)} 条 · "
        f"待决问题 {len(brief['open_questions'])} 条"
    )
    res = _dispatch(
        con,
        dedup_key=dedup_key,
        trigger_kind='pre_meeting_brief',
        title=title,
        summary_text=summary,
        markdown=md,
        target_label=target_label,
        channels_cfg=channels_cfg,
        dry_run=dry_run,
        now_ms=ts_now,
    )
    return {**res, 'context': ctx}


def query_proactive_feed(
    con: sqlite3.Connection,
    *,
    trigger_kind: str | None = None,
    limit: int = 20,
    exclude_scene_ids: frozenset[str] | set[str] | None = None,
    tz_mode: str = 'display',
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only feed of recent proactive dispatches (for Grok Bot, Alma, and desktop UI).

    A card does not record the scenes it was made from. With `exclude_scene_ids`, cards made after such a scene began
    and before the user blocked it are left out, because they can quote it.
    """
    cfg = cfg or rq.load_ro_config()
    tz, tz_label, off_min = rq.resolve_tz(tz_mode, cfg)
    if not rfts.has_table(con, 'proactive_dispatches'):
        return {'ok': True, 'tz': tz_mode, 'tz_label': tz_label, 'count': 0, 'items': []}

    where = ["status != 'dismissed'"]
    params: list[Any] = []
    if trigger_kind and trigger_kind != 'all':
        where.append('trigger_kind = ?')
        params.append(trigger_kind)
    unsafe = con.execute(
        'SELECT s.start_ms, MAX(o.created_at_ms) FROM user_overrides o '
        'JOIN l1_scenes s ON s.scene_id = o.target_scene_id '
        "WHERE o.op_type = 'override_governance' AND s.scene_id IN (SELECT value FROM json_each(?)) "
        "GROUP BY s.scene_id",
        (json.dumps(sorted(exclude_scene_ids)),),
    ).fetchall() if exclude_scene_ids else []

    cap = max(1, min(100, int(limit)))
    items: list[dict[str, Any]] = []
    for r in con.execute(
        f"SELECT * FROM proactive_dispatches WHERE {' AND '.join(where)} ORDER BY created_at_ms DESC", params
    ):
        if len(items) >= cap:
            break
        if any(began <= r['created_at_ms'] <= blocked_at for began, blocked_at in unsafe):
            continue
        d = _row_to_dispatch(r)
        d['created_iso'] = rq.fmt_iso_tz(d['created_at_ms'], tz)
        if d['delivered_at_ms'] is not None:
            d['delivered_iso'] = rq.fmt_iso_tz(d['delivered_at_ms'], tz)
        items.append(d)

    return {
        'ok': True,
        'tz': tz_mode,
        'tz_label': tz_label,
        'tz_offset_min': off_min,
        'count': len(items),
        'items': items,
    }
