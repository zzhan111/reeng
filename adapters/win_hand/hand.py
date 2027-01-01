"""hand.py - lightweight background "hand" for DingTalk on Windows (reEng step 2).

Reads the UI Automation tree of DingTalk's main window, names unnamed controls with OCR of a PrintWindow
capture, and navigates by posting mouse messages to that window without moving the real cursor or calling
foreground-switching APIs (DingTalk's embedded webview can still occasionally activate itself). Local command
line only: no network, no model calls, no typing, no keys. See README.md.

Commands (each prints one JSON line on stdout and appends it to <work-dir>/actions.jsonl):
  version | doctor | list | where | nav --to 消息|通讯录|工作台 | open-chat --name <conversation>

Windows-only imports (uiautomation, ctypes user32/gdi32/kernel32) live inside WinBackend, so this module imports
and its pure logic is testable on any OS (test_hand.py drives the commands through a fake backend).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import difflib
import hashlib
import json
import os
import re
import struct
import sys
import threading
import time
import unicodedata
import zlib
from dataclasses import dataclass, field
from typing import Any

sys.dont_write_bytecode = True  # leave no __pycache__ in the checkout (git status must stay clean)

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.abspath(os.path.join(_HERE, '..', '..'))
_CORE_INGEST = os.path.join(_REPO, 'core', 'ingest')

# --- exit codes (README "Exit codes") ---------------------------------------------------------------------------
OK, INTERNAL, BAD_ARGS, APP_NOT_RUNNING, WINDOW_UNUSABLE = 0, 1, 2, 3, 4
NOT_FOUND, AMBIGUOUS, REFUSED, NOT_VERIFIED, BLOCKED, ENV_NOT_READY = 5, 6, 7, 8, 9, 10

# DingTalk's own interface words. Only these are printed as they are; every other name is printed as a hash.
# Never add people, groups, companies or conversation titles other than DingTalk's built-in 文件小助手.
PUBLIC_LABELS = frozenset({
    '消息', '通讯录', '工作台', '文件小助手', '钉钉', '千问办公', '钉盘', '日历', '文档', '待办', '会议',
    '邮箱', '搜索', '设置', '更多', '最小化', '最大化', '还原', '关闭',
})
NAV_TARGETS = ('消息', '通讯录', '工作台')
# R2: a target, a matched control's name or any OCR text inside the matched control containing one of these
# (after normalize()) is refused with exit code 7.
DANGER_WORDS = (
    '发送', '发出', '回复', '转发', '删除', '撤回', '清空', '移除', '退出', '解散', '审批', '同意', '拒绝', '通过',
    '驳回', '确认', '提交', '支付', '付款', '转账', '拉黑', '举报',
    'Send', 'Reply', 'Forward', 'Delete', 'Approve', 'Reject', 'Submit', 'Confirm', 'Pay',
)
CLICKABLE_TYPES = frozenset({
    'Button', 'ListItem', 'TreeItem', 'TabItem', 'MenuItem', 'Hyperlink', 'CheckBox', 'RadioButton', 'SplitButton',
})
MAX_CANDIDATES = 5
MAX_MOVE_PX = 4                 # R6: a target that moved more than this between match and click is stale
TOTAL_TIMEOUT_S = 30.0          # whole invocation, then window_unresponsive (or not_verified after a click)
VERIFY_TIMEOUT_S = 3.0          # how long a click has to show its effect
VERIFY_POLL_S = 0.15
CLICK_HOLD_S = 0.05             # between button down and up
BLANK_LUMA = 16                 # a capture whose brightest pixel is below this is blank (e.g. locked mss frames)

WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON = 0x0200, 0x0201, 0x0202, 0x0001

# UIA ClassNames of DingTalk 9.0 (measured on WIN, 2026-12-29)
MAIN_CLASS = 'DtMainFrameView'
NAV_CLASS = 'client_ding::NavigatorView'
NAV_ICON_STRIP_96 = 36  # at 96 DPI, nav icons occupy x=16..32 and labels start at x=41 (gap 33..40)
CONV_LIST_CLASS = 'ConvListView'
CHAT_TITLE_BAR_CLASS = 'dtbiz::im::ChatHeadView'  # the open chat's header (CovnTopAreaBar exists but is 0x0)


class HandError(Exception):
    """A result that ends the command with a non-zero exit code; extra fields go into the JSON line."""

    def __init__(self, code: int, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.extra = extra


# --- names ------------------------------------------------------------------------------------------------------
_ZERO_WIDTH = dict.fromkeys(map(ord, '​‌‍‎‏⁠﻿­'), None)
_BADGE_RE = re.compile(r'\d+\+?')


def compact(text: str | None) -> str:
    """NFKC (full-width to half-width), without zero-width characters or any whitespace."""
    s = unicodedata.normalize('NFKC', text or '').translate(_ZERO_WIDTH)
    return ''.join(s.split())


def normalize(text: str | None) -> str:
    """The form names are compared in (R4): compact() and case-folded."""
    return compact(text).casefold()


def clean_name(text: str | None) -> str:
    """A control's name, or '' when it is only whitespace or a numeric badge such as '99+'."""
    s = compact(text)
    return '' if _BADGE_RE.fullmatch(s) else s


def redact(name: str | None, show: bool = False) -> str:
    """Public labels as they are, anything else '#'+the first 8 hex digits of SHA-256 of clean_name (UTF-8)."""
    s = clean_name(name)
    if not s or show or s in PUBLIC_LABELS:
        return s
    return '#' + hashlib.sha256(s.encode('utf-8')).hexdigest()[:8]


_DANGER_NORMALIZED = tuple((w, normalize(w)) for w in DANGER_WORDS)


def danger_word(*texts: str | None) -> str | None:
    """The first R2 word any text contains, ignoring case, width and whitespace."""
    for t in texts:
        n = normalize(t)
        for word, nw in _DANGER_NORMALIZED:
            if nw in n:
                return word
    return None


# --- geometry ---------------------------------------------------------------------------------------------------
Rect = tuple[int, int, int, int]  # left, top, right, bottom in physical screen pixels


def center(r: Rect) -> tuple[int, int]:
    return (r[0] + r[2]) // 2, (r[1] + r[3]) // 2


def area(r: Rect) -> int:
    return max(0, r[2] - r[0]) * max(0, r[3] - r[1])


def contains_point(r: Rect, p: tuple[int, int]) -> bool:
    return r[0] <= p[0] < r[2] and r[1] <= p[1] < r[3]


def contains_rect(outer: Rect, inner: Rect) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


def moved(a: Rect, b: Rect) -> int:
    return max(abs(x - y) for x, y in zip(a, b, strict=True))


def dpi_scale(monitor_dpi: int, window_dpi: int) -> float:
    """Physical pixels per client unit of the window: 1.0 unless Windows scales a DPI-unaware/system-aware window."""
    if not monitor_dpi or not window_dpi:
        return 1.0
    return monitor_dpi / window_dpi


def to_client(screen: tuple[int, int], origin: tuple[int, int], scale: float = 1.0) -> tuple[int, int]:
    """Screen point (physical) to the window's client coordinates; origin is the client (0,0) on screen."""
    return round((screen[0] - origin[0]) / scale), round((screen[1] - origin[1]) / scale)


def pack_lparam(x: int, y: int) -> int:
    """MAKELPARAM for mouse messages: low word x, high word y, both as 16-bit two's complement."""
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


# --- controls ---------------------------------------------------------------------------------------------------
@dataclass
class Ctl:
    id: int
    type: str                    # UIA control type without the 'Control' suffix, e.g. 'ListItem'
    name: str                    # UIA Name as read (may be empty)
    cls: str
    rect: Rect
    offscreen: bool = False
    leaf: bool = True
    path: tuple[str, ...] = ()   # ClassNames of the ancestors, outermost first
    focused: bool = False        # LegacyIAccessible STATE_SYSTEM_FOCUSED, read only inside the nav bar
    ref: Any = None              # backend handle for re-reading (R6)
    ocr: list[tuple[Rect, str]] = field(default_factory=list)

    def under(self, cls: str) -> bool:
        return cls in self.path


def clickable(c: Ctl, window: Rect) -> bool:
    return (c.type in CLICKABLE_TYPES and c.leaf and not c.offscreen and area(c.rect) > 0
            and contains_rect(window, c.rect))


def assign_ocr(controls: list[Ctl], boxes: list[tuple[Rect, str]], window: Rect) -> int:
    """Give each OCR box to the smallest clickable control containing its centre; returns the unplaced count."""
    targets = [c for c in controls if clickable(c, window)]
    unplaced = 0
    for rect, text in boxes:
        p = center(rect)
        hits = [c for c in targets if contains_point(c.rect, p)]
        if not hits:
            unplaced += 1
            continue
        min(hits, key=lambda c: area(c.rect)).ocr.append((rect, text))
    return unplaced


def ocr_title(c: Ctl) -> str:
    """The control's title: the widest OCR box in its top text line, skipping numeric badges.

    Widest, not leftmost: DingTalk's nav icons sometimes come out as a separate one- or two-glyph box left of
    the label, and conversation rows put a short time stamp on the title's line.
    """
    boxes = [(r, clean_name(t)) for r, t in c.ocr if clean_name(t)]
    if not boxes:
        return ''
    top = min(r[1] for r, _ in boxes)
    line = [(r, t) for r, t in boxes if r[1] <= top + 8]
    return max(line, key=lambda b: (b[0][2] - b[0][0], -b[0][0]))[1]


def name_of(c: Ctl) -> tuple[str, str]:
    """(name, source): the UIA name when it has one, else the OCR title, else ('', 'none')."""
    uia = clean_name(c.name)
    if uia:
        return uia, 'uia'
    title = ocr_title(c)
    return (title, 'ocr') if title else ('', 'none')


def control_json(c: Ctl, show: bool) -> dict:
    name, source = name_of(c)
    return {'id': c.id, 'type': c.type, 'name': redact(name, show), 'source': source, 'rect': list(c.rect)}


def find_region(controls: list[Ctl], cls: str) -> Rect | None:
    for c in controls:
        if c.cls == cls and not c.offscreen and area(c.rect) > 0:
            return c.rect
    return None


def nav_ocr_region(nav: Rect, dpi: int = 96) -> Rect:
    """Trim the left icon strip off the nav bar before OCR so icons cannot merge with labels (E06).

    At 96 DPI, icons end at offset 32 and labels start at 41; trimming 36 px lands in the middle of the gap.
    Leaves narrow bars untrimmed so a collapsed or tiny region never becomes empty.
    """
    trim = round(NAV_ICON_STRIP_96 * (dpi or 96) / 96)
    if nav[2] - nav[0] <= trim + 20:
        return nav
    return nav[0] + trim, nav[1], nav[2], nav[3]


def select_target(controls: list[Ctl], target: str, region: Rect, window: Rect, *, show: bool,
                  types: frozenset[str] | None = None) -> Ctl:
    """R3/R4: the one clickable control in region whose name equals target; raises 5/6 otherwise.

    Substring and near matches only become candidates, never clicks.
    """
    want = normalize(target)
    pool = [c for c in controls if clickable(c, window) and contains_point(region, center(c.rect))
            and (types is None or c.type in types)]
    exact = [c for c in pool if normalize(name_of(c)[0]) == want]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise HandError(AMBIGUOUS, 'ambiguous', candidates=[control_json(c, show) for c in exact[:MAX_CANDIDATES]])
    scored = []
    for c in pool:
        n = normalize(name_of(c)[0])
        if not n:
            continue
        ratio = difflib.SequenceMatcher(None, want, n).ratio()
        if want in n or n in want or ratio >= 0.5:
            scored.append((-(ratio + (1 if (want in n or n in want) else 0)), c.id, c))
    scored.sort(key=lambda t: (t[0], t[1]))
    raise HandError(NOT_FOUND, 'not_found', candidates=[control_json(c, show) for _, _, c in scored[:MAX_CANDIDATES]])


def refuse_if_dangerous(c: Ctl, target: str) -> None:
    """R2 on the matched control: its UIA name and every OCR text inside it."""
    word = danger_word(target, c.name, *(t for _, t in c.ocr))
    if word:
        raise HandError(REFUSED, 'refused', rule='R2')


# --- page and conversation --------------------------------------------------------------------------------------
def nav_target_named(name: str) -> str | None:
    n = normalize(name)
    return next((t for t in NAV_TARGETS if normalize(t) == n), None)


def chat_title(controls: list[Ctl]) -> str | None:
    """The open conversation's title: the leftmost named text in the top line of the chat header, if one is open.

    The header also holds a second, lower line (status or member count) and tags to the right of the title.
    """
    texts = [c for c in controls if c.type == 'Text' and c.under(CHAT_TITLE_BAR_CLASS) and not c.offscreen
             and area(c.rect) > 0 and clean_name(c.name)]
    if not texts:
        return None
    top = min(c.rect[1] for c in texts)
    return clean_name(min((c for c in texts if c.rect[1] <= top + 8), key=lambda c: c.rect[0]).name)


# --- output -----------------------------------------------------------------------------------------------------
def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def repo_commit(repo: str = _REPO) -> str | None:
    """HEAD of the checkout this file runs from, read from .git without running git."""
    git = os.path.join(repo, '.git')
    try:
        with open(os.path.join(git, 'HEAD'), encoding='utf-8') as f:
            head = f.read().strip()
        if not head.startswith('ref: '):
            return head or None
        ref = head[5:]
        path = os.path.join(git, *ref.split('/'))
        if os.path.isfile(path):
            with open(path, encoding='utf-8') as f:
                return f.read().strip() or None
        with open(os.path.join(git, 'packed-refs'), encoding='utf-8') as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    except OSError:
        pass
    return None


def pinned_packages(path: str = os.path.join(_HERE, 'requirements.txt')) -> dict[str, str | None]:
    """Installed versions of the packages requirements.txt pins (None when missing)."""
    from importlib import metadata
    out: dict[str, str | None] = {}
    try:
        with open(path, encoding='utf-8') as f:
            names = [ln.split('==')[0].strip() for ln in f if '==' in ln and not ln.lstrip().startswith('#')]
    except OSError:
        return out
    for name in names:
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out


def png_bytes(rgb_rows: list[bytes], width: int, height: int) -> bytes:
    """Minimal 8-bit RGB PNG encoder (no imaging library needed)."""
    raw = b''.join(b'\x00' + row for row in rgb_rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw, 1)) + chunk(b'IEND', b''))


class Lock:
    """R9: one instance per work-dir. An OS file lock, so a crashed run never leaves it held."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.fh: Any = None

    def acquire(self) -> bool:
        self.fh = open(self.path, 'a+b')  # noqa: SIM115  # held open for the lifetime of the run
        try:
            if os.name == 'nt':
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self) -> None:
        if self.fh is not None:
            with contextlib.suppress(OSError):
                if os.name == 'nt':
                    import msvcrt
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            self.fh.close()
            self.fh = None


TIMING_KEYS = ('uia', 'capture', 'ocr', 'match', 'act', 'verify', 'total')


class Run:
    """One invocation: its backend, clicks, timings and the JSON line it ends with (printed exactly once)."""

    def __init__(self, cmd: str, args: argparse.Namespace, backend: Any = None, *,
                 max_clicks: int = 0, out_stream: Any = None) -> None:
        self.cmd = cmd
        self.args = args
        self.backend = backend
        self.show = bool(getattr(args, 'show_names', False))
        self.max_clicks = max_clicks
        self.clicks = 0
        self.ts = utc_now()
        self.t0 = time.monotonic()
        self.deadline = self.t0 + TOTAL_TIMEOUT_S
        self.timing = dict.fromkeys(TIMING_KEYS, 0.0)
        self.out: dict[str, Any] = {'session_id': None, 'locked': None, 'dpi': None}
        self.window: Any = None
        self.ocr_done: set = set()
        self.out_stream = out_stream
        self._emitted = False
        self._emit_lock = threading.Lock()

    @contextlib.contextmanager
    def timed(self, key: str):
        t = time.monotonic()
        try:
            yield
        finally:
            self.timing[key] += time.monotonic() - t

    def check_deadline(self) -> None:
        if time.monotonic() > self.deadline:
            raise HandError(WINDOW_UNUSABLE, 'window_unresponsive', detail='timeout')

    def result(self, code: int, reason: str, extra: dict | None = None) -> dict:
        if self.clicks and code not in (OK, NOT_VERIFIED):
            # only 0 and 8 may follow a click: anything else after one is "clicked, target not reached"
            extra = {**(extra or {}), 'detail': reason}
            code, reason = NOT_VERIFIED, 'not_verified'
        self.timing['total'] = time.monotonic() - self.t0
        line = {'ok': code == OK, 'code': code, 'reason': reason, 'cmd': self.cmd, 'ts_utc': self.ts,
                'commit': repo_commit(), 'session_id': self.out.get('session_id'), 'locked': self.out.get('locked'),
                'dpi': self.out.get('dpi'), 'model_calls': 0,
                'timing_ms': {k: int(round(v * 1000)) for k, v in self.timing.items()}}
        if self.cmd in ('nav', 'open-chat'):
            line['clicked'] = self.clicks
        for k, v in self.out.items():
            line.setdefault(k, v)
        for k, v in (extra or {}).items():
            line.setdefault(k, v)
        return line

    def emit(self, line: dict) -> bool:
        """Print the line and append it to actions.jsonl; False when a line was already emitted."""
        with self._emit_lock:
            if self._emitted:
                return False
            self._emitted = True
        text = json.dumps(line, ensure_ascii=True, separators=(',', ':'))  # ASCII: readable in any code page
        stream = self.out_stream or sys.stdout
        stream.write(text + '\n')
        stream.flush()
        work = getattr(self.args, 'work_dir', None)
        if work:
            with contextlib.suppress(OSError), open(os.path.join(work, 'actions.jsonl'), 'a', encoding='utf-8') as f:
                f.write(text + '\n')
        return True


# --- steps shared by the commands -------------------------------------------------------------------------------
def base_state(run: Run) -> None:
    """session_id and locked for every command; never fails the command itself."""
    b = run.backend
    with contextlib.suppress(Exception):
        run.out['session_id'], _ = b.session()
    with contextlib.suppress(Exception):
        run.out['locked'] = bool(b.locked())


def open_window(run: Run) -> Any:
    """The usable DingTalk main window, or exit 4 (session, minimized, hung) / 3 (not running)."""
    b = run.backend
    sid, console = b.session()
    if not console:
        raise HandError(WINDOW_UNUSABLE, 'no_interactive_session')
    hwnd = b.find_main()
    if not hwnd:
        raise HandError(APP_NOT_RUNNING, 'app_not_running')
    w = b.window(hwnd)
    run.window = w
    run.out['dpi'] = w.dpi
    if w.iconic:
        raise HandError(WINDOW_UNUSABLE, 'window_minimized')
    if w.hung:
        raise HandError(WINDOW_UNUSABLE, 'window_unresponsive')
    return w


def require_ocr(run: Run) -> None:
    ready, why = run.backend.ocr_ready()
    if not ready:
        raise HandError(ENV_NOT_READY, 'env_not_ready', detail=why)


def read_controls(run: Run, w: Any, *, full: bool = False) -> list[Ctl]:
    with run.timed('uia'):
        ctls = run.backend.controls(w.hwnd, run.deadline, full=full)
    run.check_deadline()
    return ctls


def capture(run: Run, w: Any) -> Any:
    with run.timed('capture'):
        shot = run.backend.capture(w.hwnd)
    if run.backend.blank(shot):
        raise HandError(WINDOW_UNUSABLE, 'window_unresponsive', detail='capture_blank')
    return shot


def ocr_into(run: Run, w: Any, ctls: list[Ctl], region: Rect, shot: Any = None) -> int:
    """OCR region of a capture and give its boxes to the controls (smallest containing one); unplaced count.

    Once per region and control read: a second call for the same pair is a no-op.
    """
    key = (id(ctls), region)
    if key in run.ocr_done:
        return 0
    run.ocr_done.add(key)
    shot = shot if shot is not None else capture(run, w)
    with run.timed('ocr'):
        boxes = run.backend.ocr(shot, region)
    run.check_deadline()
    return assign_ocr(ctls, boxes, w.rect)


def current_page(run: Run, w: Any, ctls: list[Ctl]) -> str:
    """消息 when the conversation list is shown, else the nav item DingTalk marks current (its UIA or OCR name)."""
    if find_region(ctls, CONV_LIST_CLASS):
        return '消息'
    cur = [c for c in ctls if c.focused and c.under(NAV_CLASS) and c.type in CLICKABLE_TYPES and not c.offscreen]
    if len(cur) != 1:
        return 'unknown'
    c = cur[0]
    name = clean_name(c.name)
    if not name:
        if not c.ocr:  # the trimmed nav bar, as matching does: OCR of a tiny crop or untrimmed icons reads differently
            nav = find_region(ctls, NAV_CLASS)
            ocr_into(run, w, ctls, nav_ocr_region(nav, w.monitor_dpi or w.dpi) if nav else c.rect)
        name = ocr_title(c)
    return nav_target_named(name) or 'unknown'


def where_now(run: Run, w: Any) -> tuple[str, str | None, list[Ctl]]:
    ctls = read_controls(run, w)
    page = current_page(run, w, ctls)
    return page, (chat_title(ctls) if page == '消息' else None), ctls


def observe(run: Run, key: str) -> None:
    run.out[f'cursor_{key}'] = run.backend.cursor()
    run.out[f'foreground_{key}'] = run.backend.foreground()


def keep_shot(run: Run, w: Any, key: str) -> None:
    """--keep-shots: save a capture to <work-dir>/shots (stays on this machine) and report its SHA-256."""
    if not getattr(run.args, 'keep_shots', False) or w is None:
        return
    try:
        shot = run.backend.capture(w.hwnd)
        data = run.backend.png(shot)
    except Exception:  # noqa: BLE001  # a missing screenshot must not change the command's result
        run.out.setdefault('shots', {})[key] = None
        return
    shots = os.path.join(run.args.work_dir, 'shots')
    os.makedirs(shots, exist_ok=True)
    name = f"{run.ts.replace(':', '').replace('-', '').replace('.', '')}-{run.cmd}-{key}.png"
    with open(os.path.join(shots, name), 'wb') as f:
        f.write(data)
    run.out.setdefault('shots', {})[key] = {'file': name, 'sha256': hashlib.sha256(data).hexdigest()}


def click(run: Run, w: Any, ctl: Ctl, region: Rect, *, ocr_named: bool) -> None:
    """Post one left click at the control's centre (R5), after the obstruction and freshness checks (R6, R9)."""
    b = run.backend
    if run.clicks >= run.max_clicks:
        raise HandError(INTERNAL, 'internal_error', detail='click_budget')
    w2 = b.window(w.hwnd)
    if w2.iconic:
        raise HandError(WINDOW_UNUSABLE, 'window_minimized')
    if not w2.enabled:
        raise HandError(BLOCKED, 'obstructed', detail='modal')
    rect, uia_name = b.reread(ctl)
    if rect is None or moved(rect, ctl.rect) > MAX_MOVE_PX or clean_name(uia_name) != clean_name(ctl.name):
        raise HandError(BLOCKED, 'stale_target')
    if ocr_named:
        probe = Ctl(id=ctl.id, type=ctl.type, name='', cls=ctl.cls, rect=rect, leaf=True)
        ocr_into(run, w2, [probe], region)  # the crop the match used, so the same text comes out
        if normalize(ocr_title(probe)) != normalize(ocr_title(ctl)):
            raise HandError(BLOCKED, 'stale_target', detail='name_changed')
    pt = center(rect)
    if b.obstructed(w.hwnd, pt):
        raise HandError(BLOCKED, 'obstructed')
    run.check_deadline()
    x, y = to_client(pt, w2.origin, dpi_scale(w2.monitor_dpi, w2.dpi))
    lp = pack_lparam(x, y)
    with run.timed('act'):
        b.post(w.hwnd, WM_MOUSEMOVE, 0, lp)
        b.post(w.hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
        run.clicks += 1
        time.sleep(CLICK_HOLD_S)
        b.post(w.hwnd, WM_LBUTTONUP, 0, lp)
    run.out.setdefault('client_points', []).append([x, y])


def verify(run: Run, w: Any, done) -> tuple[str, str | None]:
    """Poll the page until done(page, chat) or VERIFY_TIMEOUT_S; exit 8 when the click had no such effect."""
    with run.timed('verify'):
        stop = min(time.monotonic() + VERIFY_TIMEOUT_S, run.deadline)
        while True:
            page, chat, _ = where_now(run, w)
            if done(page, chat):
                return page, chat
            if time.monotonic() >= stop:
                run.out['page_after'], run.out['chat_after'] = page, redact(chat, run.show) if chat else None
                raise HandError(NOT_VERIFIED, 'not_verified')
            time.sleep(VERIFY_POLL_S)


def nav_click(run: Run, w: Any, ctls: list[Ctl], target: str) -> tuple[str, str | None]:
    """Find target in the left nav bar (R3/R4), refuse (R2), click once and verify; the (page, chat) reached."""
    region = find_region(ctls, NAV_CLASS)
    if region is None:
        raise HandError(NOT_FOUND, 'not_found', detail='nav_bar_missing')
    ocr_region = nav_ocr_region(region, w.monitor_dpi or w.dpi)
    ocr_into(run, w, ctls, ocr_region)
    with run.timed('match'):
        ctl = select_target(ctls, target, region, w.rect, show=run.show)
        run.out['match'] = control_json(ctl, run.show)
        refuse_if_dangerous(ctl, target)
    click(run, w, ctl, ocr_region, ocr_named=name_of(ctl)[1] == 'ocr')
    return verify(run, w, lambda page, _chat: page == target)


def check_target(target: str, *, nav: bool) -> None:
    if danger_word(target):
        raise HandError(REFUSED, 'refused', rule='R2')
    if nav and nav_target_named(target) is None:
        raise HandError(REFUSED, 'refused', rule='R1')
    if not clean_name(target):
        raise HandError(BAD_ARGS, 'bad_args', detail='empty_name')


# --- commands ---------------------------------------------------------------------------------------------------
def cmd_version(run: Run) -> dict:
    b = run.backend
    out = {'python': sys.version.split()[0], 'packages': pinned_packages(), 'dingtalk_version': None,
           'monitors': None}
    with contextlib.suppress(Exception):
        out['monitors'] = b.monitors()
    with contextlib.suppress(HandError):
        hwnd = b.find_main()
        if hwnd:
            w = b.window(hwnd)
            run.out['dpi'] = w.dpi
            out['monitor_dpi'] = w.monitor_dpi
            out['dingtalk_version'] = b.app_version(hwnd)
    return out


def cmd_doctor(run: Run) -> dict:
    b = run.backend
    checks: dict[str, Any] = {}
    first: HandError | None = None
    sid, console = b.session()
    checks['interactive_session'] = bool(console)
    if not console:
        first = HandError(WINDOW_UNUSABLE, 'no_interactive_session')
    hwnd = b.find_main() if console else None
    checks['dingtalk_window'] = bool(hwnd)
    if hwnd:
        w = b.window(hwnd)
        run.out['dpi'] = w.dpi
        checks.update(minimized=bool(w.iconic), responsive=not w.hung, enabled=bool(w.enabled))
        if first is None and w.iconic:
            first = HandError(WINDOW_UNUSABLE, 'window_minimized')
        if first is None and w.hung:
            first = HandError(WINDOW_UNUSABLE, 'window_unresponsive')
    elif first is None:
        first = HandError(APP_NOT_RUNNING, 'app_not_running')
    ready, why = b.ocr_ready()
    checks['ocr_model_ready'] = ready
    if not ready:
        checks['ocr_detail'] = why
        if first is None:
            first = HandError(ENV_NOT_READY, 'env_not_ready', detail=why)
    if first is not None:
        first.extra['checks'] = checks
        raise first
    return {'checks': checks}


def cmd_list(run: Run) -> dict:
    w = open_window(run)
    require_ocr(run)
    ctls = read_controls(run, w, full=True)
    # OCR the nav bar (without its left icon strip) and the rest of the window separately: a whole-window or
    # untrimmed pass merges nav icons with their labels (measured on WIN: 工作台 read as four characters).
    shot = capture(run, w)
    nav = find_region(ctls, NAV_CLASS)
    if nav is None:
        ocr_into(run, w, ctls, w.rect, shot)
    else:
        left, top, right, bottom = w.rect
        nav_ocr = nav_ocr_region(nav, w.monitor_dpi or w.dpi)
        regions = (nav_ocr, (left, top, right, nav[1]), (nav[2], nav[1], right, bottom), (left, nav[3], nav[2], bottom))
        for region in regions:
            if area(region) > 0:
                ocr_into(run, w, ctls, region, shot)
    with run.timed('match'):
        items = [c for c in ctls if clickable(c, w.rect)]
        sources = [name_of(c)[1] for c in items]
        named_uia, named_ocr = sources.count('uia'), sources.count('ocr')
        stats = {'clickable': len(items), 'named_uia': named_uia, 'named_ocr': named_ocr,
                 'ratio': round((named_uia + named_ocr) / len(items), 4) if items else 0.0}
    return {'page': current_page(run, w, ctls), 'stats': stats,
            'controls': [control_json(c, run.show) for c in items]}


def cmd_where(run: Run) -> dict:
    w = open_window(run)
    require_ocr(run)
    page, chat, _ = where_now(run, w)
    return {'page': page, 'chat': redact(chat, run.show) if chat else None}


def _start_action(run: Run, target: str) -> tuple[Any, str, str | None, list[Ctl]]:
    run.out.update(target=redact(target, run.show), match=None)
    w = open_window(run)
    require_ocr(run)
    observe(run, 'before')
    keep_shot(run, w, 'before')
    page, chat, ctls = where_now(run, w)
    run.out.update(page_before=page, chat_before=redact(chat, run.show) if chat else None)
    return w, page, chat, ctls


def _finish_action(run: Run, page: str, chat: str | None) -> None:
    run.out.update(page_after=page, chat_after=redact(chat, run.show) if chat else None)


def cmd_nav(run: Run) -> dict:
    target = run.args.to
    w, page, chat, ctls = _start_action(run, target)
    if page == target:
        _finish_action(run, page, chat)
        return {'reason': 'already_there'}
    page, chat = nav_click(run, w, ctls, target)
    _finish_action(run, page, chat)
    return {}


def cmd_open_chat(run: Run) -> dict:
    name = run.args.name
    w, page, chat, ctls = _start_action(run, name)
    if page != '消息':
        nav_click(run, w, ctls, '消息')
        page, chat, ctls = where_now(run, w)
    if chat is not None and normalize(chat) == normalize(name):
        _finish_action(run, page, chat)
        return {} if run.clicks else {'reason': 'already_there'}
    region = find_region(ctls, CONV_LIST_CLASS)
    if region is None:
        raise HandError(NOT_FOUND, 'not_found', detail='conversation_list_missing')
    ocr_into(run, w, ctls, region)
    with run.timed('match'):
        ctl = select_target(ctls, name, region, w.rect, show=run.show, types=frozenset({'ListItem'}))
        run.out['match'] = control_json(ctl, run.show)
        refuse_if_dangerous(ctl, name)
    click(run, w, ctl, region, ocr_named=name_of(ctl)[1] == 'ocr')
    page, chat = verify(run, w, lambda p, c: p == '消息' and c is not None and normalize(c) == normalize(name))
    _finish_action(run, page, chat)
    return {}


COMMANDS = {'version': (cmd_version, 0), 'doctor': (cmd_doctor, 0), 'list': (cmd_list, 0),
            'where': (cmd_where, 0), 'nav': (cmd_nav, 1), 'open-chat': (cmd_open_chat, 2)}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # noqa: ARG002  # the message may echo a name: report only that args were bad
        raise HandError(BAD_ARGS, 'bad_args')


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--work-dir', default=os.path.join(os.getcwd(), 'hand-work'),
                        help='where actions.jsonl, the lock and --keep-shots screenshots go (default ./hand-work)')
    common.add_argument('--keep-shots', action='store_true',
                        help='save before/after screenshots to <work-dir>/shots (they never leave this machine)')
    common.add_argument('--show-names', action='store_true',
                        help='print real names instead of hashes (for a person at this machine only)')
    p = _Parser(prog='hand.py', description='Background DingTalk navigation (local only).')
    sub = p.add_subparsers(dest='cmd', required=True, parser_class=_Parser)
    sub.add_parser('version', parents=[common], help='commit, Python, packages, DingTalk version, DPI')
    sub.add_parser('doctor', parents=[common], help='check session, window, lock screen and OCR models')
    sub.add_parser('list', parents=[common], help="list the main window's clickable controls")
    sub.add_parser('where', parents=[common], help='current page and conversation')
    nav = sub.add_parser('nav', parents=[common], help='switch to 消息, 通讯录 or 工作台 (at most 1 click)')
    nav.add_argument('--to', required=True)
    chat = sub.add_parser('open-chat', parents=[common], help='open a conversation by exact name (at most 2 clicks)')
    chat.add_argument('--name', required=True)
    return p


def make_backend() -> Any:
    return WinBackend()


def main(argv: list[str] | None = None, *, backend_factory=None, out_stream: Any = None) -> int:
    backend_factory = backend_factory or make_backend
    args = argparse.Namespace(work_dir=None)
    cmd = (argv if argv is not None else sys.argv[1:])[:1]
    run = Run(cmd[0] if cmd else '', args, out_stream=out_stream)
    lock = None
    timer = None
    try:
        args = build_parser().parse_args(argv)
        run.args, run.cmd = args, args.cmd
        run.show = bool(args.show_names)
        fn, run.max_clicks = COMMANDS[args.cmd]
        if args.cmd == 'nav':
            check_target(args.to, nav=True)
        elif args.cmd == 'open-chat':
            check_target(args.name, nav=False)
        os.makedirs(args.work_dir, exist_ok=True)
        lock = Lock(os.path.join(args.work_dir, 'hand.lock'))
        if not lock.acquire():
            lock = None
            raise HandError(BLOCKED, 'busy')
        timer = threading.Timer(max(0.0, run.deadline - time.monotonic()), _on_timeout, (run,))
        timer.daemon = True
        timer.start()
        run.backend = backend_factory()
        base_state(run)
        extra = fn(run) or {}
        reason = extra.pop('reason', 'ok')
        line = run.result(OK, reason, extra)
    except HandError as e:
        line = run.result(e.code, e.reason, e.extra)
    except Exception as e:  # noqa: BLE001  # report, never a traceback with names in it
        line = run.result(INTERNAL, 'internal_error', {'error': type(e).__name__})
    finally:
        if timer is not None:
            timer.cancel()
    with contextlib.suppress(Exception):
        if run.cmd in ('nav', 'open-chat') and run.window is not None and run.backend is not None:
            observe(run, 'after')
            keep_shot(run, run.window, 'after')
            for k in ('cursor_after', 'foreground_after', 'shots'):
                if k in run.out:
                    line[k] = run.out[k]
    run.emit(line)
    if lock is not None:
        lock.release()
    return line['code']


def _on_timeout(run: Run) -> None:
    """TOTAL_TIMEOUT_S passed: report window_unresponsive (not_verified after a click) and end the process."""
    line = run.result(WINDOW_UNUSABLE, 'window_unresponsive', {'detail': 'timeout'})
    if run.emit(line):
        _exit(line['code'])


_exit = os._exit  # replaced in tests


# --- Windows backend --------------------------------------------------------------------------------------------
@dataclass
class Window:
    hwnd: int
    rect: Rect
    origin: tuple[int, int]      # client (0,0) on screen
    iconic: bool
    enabled: bool
    hung: bool
    dpi: int                     # GetDpiForWindow: the DPI the window's own coordinates are in
    monitor_dpi: int             # effective DPI of the monitor it is on


@dataclass
class Shot:
    pixels: Any                  # numpy uint8 array, height x width x 3, BGR
    origin: tuple[int, int]      # screen position of pixel (0,0)


class WinBackend:
    """Win32 + UI Automation access to DingTalk's main window. Read-only except post() (mouse messages, R5)."""

    _STATE_FOCUSED = 0x4
    _WS_EX_TRANSPARENT = 0x20
    _SKIP_WEB = frozenset({'Document'})  # web content subtrees: only `list` walks them

    def __init__(self) -> None:
        if sys.platform != 'win32':
            raise HandError(ENV_NOT_READY, 'env_not_ready', detail='not_windows')
        try:
            import ctypes
            from ctypes import wintypes

            import uiautomation as auto  # sets this process per-monitor DPI aware: all coordinates are physical
        except ImportError as e:
            raise HandError(ENV_NOT_READY, 'env_not_ready', detail=f'missing_{e.name}') from None
        auto.Logger.SetLogFile('')  # R10: no @AutomationLog.txt in the working directory
        self.auto, self.ctypes, self.wt = auto, ctypes, wintypes
        H = ctypes.c_void_p
        self.H = H
        u = self.user32 = ctypes.WinDLL('user32', use_last_error=True)
        k = self.kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        g = self.gdi32 = ctypes.WinDLL('gdi32')
        RECT, POINT, DWORD, UINT, BOOL = wintypes.RECT, wintypes.POINT, wintypes.DWORD, wintypes.UINT, wintypes.BOOL
        for lib, name, res, argt in (
            (u, 'GetWindowRect', BOOL, [H, ctypes.POINTER(RECT)]),
            (u, 'ClientToScreen', BOOL, [H, ctypes.POINTER(POINT)]),
            (u, 'GetWindowThreadProcessId', DWORD, [H, ctypes.POINTER(DWORD)]),
            (u, 'IsIconic', BOOL, [H]), (u, 'IsWindowEnabled', BOOL, [H]), (u, 'IsWindowVisible', BOOL, [H]),
            (u, 'IsHungAppWindow', BOOL, [H]), (u, 'GetDpiForWindow', UINT, [H]),
            (u, 'MonitorFromWindow', H, [H, DWORD]), (u, 'GetForegroundWindow', H, []),
            (u, 'GetCursorPos', BOOL, [ctypes.POINTER(POINT)]), (u, 'GetSystemMetrics', ctypes.c_int, [ctypes.c_int]),
            (u, 'GetWindowLongW', ctypes.c_long, [H, ctypes.c_int]),
            (u, 'PostMessageW', BOOL, [H, UINT, H, H]),
            (u, 'GetWindowDC', H, [H]), (u, 'ReleaseDC', ctypes.c_int, [H, H]),
            (u, 'PrintWindow', BOOL, [H, H, UINT]),
            (u, 'EnumWindows', BOOL, [H, H]),
            (g, 'CreateCompatibleDC', H, [H]), (g, 'CreateCompatibleBitmap', H, [H, ctypes.c_int, ctypes.c_int]),
            (g, 'SelectObject', H, [H, H]), (g, 'DeleteObject', BOOL, [H]), (g, 'DeleteDC', BOOL, [H]),
            (g, 'GetDIBits', ctypes.c_int, [H, H, UINT, UINT, ctypes.c_void_p, ctypes.c_void_p, UINT]),
            (k, 'GetCurrentProcessId', DWORD, []), (k, 'WTSGetActiveConsoleSessionId', DWORD, []),
            (k, 'ProcessIdToSessionId', BOOL, [DWORD, ctypes.POINTER(DWORD)]),
            (k, 'OpenProcess', H, [DWORD, BOOL, DWORD]), (k, 'CloseHandle', BOOL, [H]),
            (k, 'QueryFullProcessImageNameW', BOOL, [H, DWORD, wintypes.LPWSTR, ctypes.POINTER(DWORD)]),
        ):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, argt
        self._enum_proc = ctypes.WINFUNCTYPE(BOOL, H, H)
        self._engine: Any = None

    # session and processes
    def _session_of(self, pid: int) -> int | None:
        s = self.wt.DWORD()
        return s.value if self.kernel32.ProcessIdToSessionId(pid, self.ctypes.byref(s)) else None

    def session(self) -> tuple[int | None, bool]:
        sid = self._session_of(self.kernel32.GetCurrentProcessId())
        return sid, sid is not None and sid == self.kernel32.WTSGetActiveConsoleSessionId()

    def _processes(self) -> list[tuple[int, str, int]]:
        """(pid, exe name, session id) of every process, from WTS: it needs no handle to the process, so
        SYSTEM processes such as LogonUI.exe are included (ProcessIdToSessionId fails on them)."""
        ctypes, wt = self.ctypes, self.wt

        class WTS_PROCESS_INFOW(ctypes.Structure):
            _fields_ = [('SessionId', wt.DWORD), ('ProcessId', wt.DWORD), ('pProcessName', wt.LPWSTR),
                        ('pUserSid', ctypes.c_void_p)]
        wts = ctypes.WinDLL('wtsapi32')
        buf, count = ctypes.POINTER(WTS_PROCESS_INFOW)(), wt.DWORD()
        if not wts.WTSEnumerateProcessesW(None, 0, 1, ctypes.byref(buf), ctypes.byref(count)):
            raise HandError(INTERNAL, 'internal_error', detail='process_list')
        try:
            return [(buf[i].ProcessId, buf[i].pProcessName or '', buf[i].SessionId) for i in range(count.value)]
        finally:
            wts.WTSFreeMemory(buf)

    def locked(self) -> bool:
        """L state: LogonUI.exe runs in this process's session."""
        sid, _ = self.session()
        return any(exe.lower() == 'logonui.exe' and s == sid for _, exe, s in self._processes())

    def _dingtalk_pids(self) -> set[int]:
        return {pid for pid, exe, _ in self._processes() if exe.lower() == 'dingtalk.exe'}

    def _top_windows(self) -> list[int]:
        """Top-level windows in z-order, topmost first."""
        found: list[int] = []

        def cb(h, _):
            found.append(h)
            return True
        self.user32.EnumWindows(self.ctypes.cast(self._enum_proc(cb), self.H), None)
        return found

    def _pid(self, hwnd: int) -> int:
        p = self.wt.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, self.ctypes.byref(p))
        return p.value

    def _rect(self, hwnd: int) -> Rect:
        r = self.wt.RECT()
        self.user32.GetWindowRect(hwnd, self.ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom

    # window
    def find_main(self) -> int | None:
        """DingTalk's main window: visible, owned by DingTalk.exe, UIA ClassName DtMainFrameView.

        Its Win32 class is Qt's (Qt51511QWindowIcon), shared with a dozen hidden windows of the same process.
        """
        pids = self._dingtalk_pids()
        hits = []
        for h in self._top_windows():
            if self._pid(h) in pids and self.user32.IsWindowVisible(h):
                c = self.auto.ControlFromHandle(h)
                if c is not None and c.ClassName == MAIN_CLASS:
                    hits.append(h)
        return max(hits, key=lambda h: area(self._rect(h))) if hits else None

    def window(self, hwnd: int) -> Window:
        u, ctypes = self.user32, self.ctypes
        org = self.wt.POINT(0, 0)
        u.ClientToScreen(hwnd, ctypes.byref(org))
        mdpi = 0
        with contextlib.suppress(Exception):
            x, y = self.wt.UINT(), self.wt.UINT()
            mon = u.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
            if ctypes.WinDLL('shcore').GetDpiForMonitor(self.H(mon), 0, ctypes.byref(x), ctypes.byref(y)) == 0:
                mdpi = x.value
        dpi = u.GetDpiForWindow(hwnd)
        return Window(hwnd=hwnd, rect=self._rect(hwnd), origin=(org.x, org.y), iconic=bool(u.IsIconic(hwnd)),
                      enabled=bool(u.IsWindowEnabled(hwnd)), hung=bool(u.IsHungAppWindow(hwnd)), dpi=dpi,
                      monitor_dpi=mdpi or dpi)

    def obstructed(self, hwnd: int, pt: tuple[int, int]) -> bool:
        """A visible DingTalk window above the main window in z-order covers pt (menus, dialogs, settings)."""
        pids = self._dingtalk_pids()
        for h in self._top_windows():
            if h == hwnd:
                return False
            if (self._pid(h) in pids and self.user32.IsWindowVisible(h) and not self.user32.IsIconic(h)
                    and not self.user32.GetWindowLongW(h, -20) & self._WS_EX_TRANSPARENT
                    and contains_point(self._rect(h), pt)):
                return True
        return False

    def app_version(self, hwnd: int) -> str | None:
        ctypes, wt = self.ctypes, self.wt
        h = self.kernel32.OpenProcess(0x1000, False, self._pid(hwnd))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            buf = ctypes.create_unicode_buffer(1024)
            n = wt.DWORD(1024)
            if not self.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return None
            path = buf.value
        finally:
            self.kernel32.CloseHandle(h)
        ver = ctypes.WinDLL('version')
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return None
        data = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, data):
            return None
        p, ln = ctypes.c_void_p(), wt.UINT()
        if ver.VerQueryValueW(data, '\\VarFileInfo\\Translation', ctypes.byref(p), ctypes.byref(ln)) and ln.value:
            lang, cp = (ctypes.c_uint16 * 2).from_address(p.value)
            key = f'\\StringFileInfo\\{lang:04x}{cp:04x}\\FileVersion'
            if ver.VerQueryValueW(data, key, ctypes.byref(p), ctypes.byref(ln)) and ln.value:
                return ctypes.wstring_at(p.value, ln.value).rstrip('\x00').strip() or None
        return None

    def monitors(self) -> int:
        return self.user32.GetSystemMetrics(80)  # SM_CMONITORS

    def cursor(self) -> list[int] | None:
        pt = self.wt.POINT()
        return [pt.x, pt.y] if self.user32.GetCursorPos(self.ctypes.byref(pt)) else None

    def foreground(self) -> int | None:
        return self.user32.GetForegroundWindow() or None

    # controls
    def controls(self, hwnd: int, deadline: float, *, full: bool = False) -> list[Ctl]:
        auto = self.auto
        root = auto.ControlFromHandle(hwnd)
        out: list[Ctl] = []
        if root is None:
            return out
        legacy = auto.PatternId.LegacyIAccessiblePattern

        def visit(c: Any, path: tuple[str, ...]) -> None:
            if time.monotonic() > deadline:
                raise HandError(WINDOW_UNUSABLE, 'window_unresponsive', detail='timeout')
            ctype = c.ControlTypeName[:-len('Control')] if c.ControlTypeName.endswith('Control') else c.ControlTypeName
            cls = c.ClassName or ''
            r = c.BoundingRectangle
            kids = [] if (ctype in self._SKIP_WEB and not full) else c.GetChildren()
            ctl = Ctl(id=len(out), type=ctype, name=c.Name or '', cls=cls, rect=(r.left, r.top, r.right, r.bottom),
                      offscreen=bool(c.IsOffscreen), leaf=not kids and ctype not in self._SKIP_WEB, path=path,
                      ref=c)
            if NAV_CLASS in path and ctype in CLICKABLE_TYPES:
                with contextlib.suppress(Exception):
                    p = c.GetPattern(legacy)
                    ctl.focused = bool(p is not None and p.State & self._STATE_FOCUSED)
            out.append(ctl)
            for k in kids:
                visit(k, (*path, cls or ctype))

        visit(root, ())
        return out

    def reread(self, ctl: Ctl) -> tuple[Rect | None, str]:
        try:
            r = ctl.ref.BoundingRectangle
            return (r.left, r.top, r.right, r.bottom), ctl.ref.Name or ''
        except Exception:  # noqa: BLE001  # the element is gone
            return None, ''

    # pixels
    def capture(self, hwnd: int) -> Shot:
        import numpy as np
        u, g, ctypes = self.user32, self.gdi32, self.ctypes
        left, top, right, bottom = self._rect(hwnd)
        w, h = right - left, bottom - top
        hdc = u.GetWindowDC(hwnd)
        mdc = g.CreateCompatibleDC(hdc)
        bmp = g.CreateCompatibleBitmap(hdc, w, h)
        old = g.SelectObject(mdc, bmp)
        try:
            if not u.PrintWindow(hwnd, mdc, 2):  # PW_RENDERFULLCONTENT: works behind other windows and when locked
                raise HandError(WINDOW_UNUSABLE, 'window_unresponsive', detail='capture_failed')
            buf = ctypes.create_string_buffer(w * h * 4)
            bmi = (ctypes.c_uint32 * 10)(40, w, ctypes.c_uint32(-h).value, 1 | (32 << 16), 0, 0, 0, 0, 0, 0)
            g.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        finally:
            g.SelectObject(mdc, old)
            g.DeleteObject(bmp)
            g.DeleteDC(mdc)
            u.ReleaseDC(hwnd, hdc)
        pixels = np.frombuffer(buf.raw, dtype=np.uint8).reshape(h, w, 4)[:, :, :3].copy()
        return Shot(pixels=pixels, origin=(left, top))

    @staticmethod
    def blank(shot: Shot) -> bool:
        return int(shot.pixels.max()) < BLANK_LUMA

    @staticmethod
    def png(shot: Shot) -> bytes:
        rgb = shot.pixels[:, :, ::-1]
        h, w = rgb.shape[:2]
        return png_bytes([rgb[y].tobytes() for y in range(h)], w, h)

    def _ocr_module(self) -> Any:
        if _CORE_INGEST not in sys.path:
            sys.path.insert(0, _CORE_INGEST)
        import reeng_ocr
        return reeng_ocr

    def ocr_ready(self) -> tuple[bool, str]:
        """R7: OCR runs only from models already on disk (REENG_OCR_MODEL_DIR); nothing is downloaded."""
        try:
            rocr = self._ocr_module()
        except ImportError as e:
            return False, f'missing_{e.name}'
        if not rocr.is_available():
            return False, 'missing_rapidocr'
        if not rocr.model_dir_ready():
            return False, 'ocr_model_missing'
        return True, 'ok'

    def ocr(self, shot: Shot, region: Rect) -> list[tuple[Rect, str]]:
        import logging

        import numpy as np
        if self._engine is None:
            rocr = self._ocr_module()
            logging.getLogger('RapidOCR').setLevel(logging.WARNING)
            self._engine = rocr.RapidOCREngine(model_dir=rocr.DEFAULT_MODEL_DIR)
        ox, oy = shot.origin
        h, w = shot.pixels.shape[:2]
        x0, y0 = max(0, region[0] - ox), max(0, region[1] - oy)
        x1, y1 = min(w, region[2] - ox), min(h, region[3] - oy)
        if x1 <= x0 or y1 <= y0:
            return []
        crop = np.ascontiguousarray(shot.pixels[y0:y1, x0:x1])
        boxes = self._engine.extract_boxes(crop)
        return [((r[0] + x0 + ox, r[1] + y0 + oy, r[2] + x0 + ox, r[3] + y0 + oy), text) for r, text, _ in boxes]

    def post(self, hwnd: int, msg: int, wparam: int, lparam: int) -> None:
        if msg not in (WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP):  # R5: mouse messages only
            raise HandError(REFUSED, 'refused', rule='R5')
        if not self.user32.PostMessageW(hwnd, msg, wparam, lparam):
            raise HandError(WINDOW_UNUSABLE, 'window_unresponsive', detail='post_failed')


if __name__ == '__main__':
    sys.exit(main())
