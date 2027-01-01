"""Unit tests for hand.py. They run on any OS: the commands drive a fake DingTalk instead of Win32 and UIA.

Chinese names here are DingTalk's public labels or fictional names starting with 测试.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hand  # noqa: E402

WINDOW = (3, 0, 1263, 1032)
ORIGIN = (3, 0)
NAV = (3, 40, 143, 1026)
CONV = (147, 40, 527, 1026)
NAV_PATH = ('DtMainFrameView', 'QWidget', 'QSplitter', 'QWidget', hand.NAV_CLASS)

# nav items: name -> (item rect, OCR box); 消息 is a UIA-named button, the others unnamed ListItems named by OCR
NAV_ITEMS = {
    '消息': ((11, 139, 135, 173), (41, 148, 74, 166)),
    '工作台': ((3, 354, 143, 390), (17, 363, 88, 384)),
    '钉盘': ((3, 390, 143, 426), (42, 401, 74, 418)),
    '通讯录': ((3, 426, 143, 462), (41, 436, 88, 454)),
}


def conv_rows(names: list[str]) -> list[tuple[str, tuple, list]]:
    """Conversation list rows, 60 px each: (name, row rect, OCR lines (box, text): title then preview)."""
    rows = []
    for i, name in enumerate(names):
        top = 100 + 60 * i
        rows.append((name, (147, top, 527, top + 60),
                     [((220, top + 8, 330, top + 26), name), ((220, top + 32, 400, top + 50), '测试预览')]))
    return rows


class FakeDingTalk:
    """Stands in for WinBackend: a DingTalk whose page and open chat change when a posted click lands."""

    def __init__(self, page: str = '钉盘', chat: str | None = '文件小助手',
                 convs: list[str] | None = None) -> None:
        self.page, self.chat = page, chat
        self.convs = conv_rows(convs if convs is not None else ['文件小助手', '测试同事', '测试邮箱助手'])
        self.extra_previews: dict[str, str] = {}   # conversation -> preview text replacing 测试预览
        self.extra: list[hand.Ctl] = []             # extra controls, e.g. a same-named one outside the region
        self.posts: list[tuple[int, int, int]] = []
        self.effective = True                       # whether a click changes the page
        self.shift = 0                              # px the target moves between match and click (R6)
        self.rename = False                         # the target's UIA name changes between match and click
        self.console, self.running, self.iconic, self.hung, self.enabled = True, True, False, False, True
        self.covered = False
        self.ocr_ok = True
        self.dpi = self.monitor_dpi = 96
        self.origin, self.rect = ORIGIN, WINDOW
        self.fail: Exception | None = None
        self.ocr_calls = 0
        self.ocr_regions: list[hand.Rect] = []
        self.ocr_swap_from = None                   # from this OCR call on, 工作台 reads as 测试工作
        self.pollute_untrimmed_nav = False          # simulate E06: untrimmed icon column corrupts 工作台

    # session / window
    def session(self):
        return 1, self.console

    def locked(self):
        return False

    def find_main(self):
        if self.fail:
            raise self.fail
        return 42 if self.running else None

    def window(self, hwnd):
        return hand.Window(hwnd=hwnd, rect=self.rect, origin=self.origin, iconic=self.iconic, enabled=self.enabled,
                           hung=self.hung, dpi=self.dpi, monitor_dpi=self.monitor_dpi)

    def obstructed(self, hwnd, pt):  # noqa: ARG002
        return self.covered

    def app_version(self, hwnd):  # noqa: ARG002
        return '9.0.10.261117008'

    def monitors(self):
        return 1

    def cursor(self):
        return [500, 500]

    def foreground(self):
        return 7

    # controls
    def controls(self, hwnd, deadline, *, full=False):  # noqa: ARG002
        out: list[hand.Ctl] = []

        def add(**kw):
            c = hand.Ctl(id=len(out), **kw)
            c.ref = c.id
            out.append(c)
            return c
        add(type='Window', name='钉钉', cls=hand.MAIN_CLASS, rect=WINDOW, leaf=False)
        add(type='Group', name='', cls=hand.NAV_CLASS, rect=NAV, leaf=False, path=NAV_PATH[:-1])
        for name, (rect, _) in NAV_ITEMS.items():
            if name == '消息':
                add(type='Button', name='消息', cls='client_ding::NavigatorAppItemView', rect=rect,
                    path=(*NAV_PATH, 'NavigatorItem'))
            else:
                add(type='ListItem', name='', cls='', rect=rect, focused=self.page == name,
                    path=(*NAV_PATH, 'client_ding::NavigatorScrollView'))
        if self.page == '消息':
            add(type='Group', name='', cls=hand.CONV_LIST_CLASS, rect=CONV, leaf=False)
            for _, rect, _ in self.convs:
                add(type='ListItem', name='', cls='', rect=rect, path=('DtMainFrameView', hand.CONV_LIST_CLASS))
            if self.chat:
                # measured on WIN: title, a tag to its right on the same line, a second line below
                head = ('DtMainFrameView', hand.CHAT_TITLE_BAR_CLASS, 'QWidget')
                add(type='Text', name='测试标签', cls='QLabel', rect=(677, 48, 715, 62), path=head)
                add(type='Text', name=self.chat, cls='QLabel', rect=(583, 46, 625, 64), path=head)
                add(type='Text', name='测试副标题', cls='QLabel', rect=(583, 65, 773, 81), path=head)
        for c in self.extra:
            add(type=c.type, name=c.name, cls=c.cls, rect=c.rect, path=c.path)
        self._last = out
        return out

    def reread(self, ctl):
        r = ctl.rect
        return (r[0], r[1] + self.shift, r[2], r[3] + self.shift), ('changed' if self.rename else ctl.name)

    # pixels
    def capture(self, hwnd):  # noqa: ARG002
        return 'shot'

    def blank(self, shot):  # noqa: ARG002
        return False

    def png(self, shot):  # noqa: ARG002
        return b'png'

    def ocr_ready(self):
        return (True, 'ok') if self.ocr_ok else (False, 'ocr_model_missing')

    def _boxes(self):
        boxes = [(box, name) for name, (_, box) in NAV_ITEMS.items()]
        if self.page == '消息':
            for name, _, lines in self.convs:
                for box, text in lines:
                    boxes.append((box, self.extra_previews.get(name, text) if text == '测试预览' else text))
        return boxes

    def ocr(self, shot, region):  # noqa: ARG002
        self.ocr_calls += 1
        self.ocr_regions.append(region)
        boxes = self._boxes()
        if self.pollute_untrimmed_nav and region[0] < NAV[0] + 33:
            boxes = [(b, '测试工作台' if t == '工作台' else t) for b, t in boxes]
        if self.ocr_swap_from is not None and self.ocr_calls >= self.ocr_swap_from:
            boxes = [(b, '测试工作' if t == '工作台' else t) for b, t in boxes]
        return [(b, t) for b, t in boxes if hand.contains_point(region, hand.center(b))]

    def post(self, hwnd, msg, wparam, lparam):  # noqa: ARG002
        self.posts.append((msg, wparam, lparam))
        if msg != hand.WM_LBUTTONUP or not self.effective:
            return
        x, y = lparam & 0xFFFF, lparam >> 16
        pt = (x + self.origin[0], y + self.origin[1])
        for name, (rect, _) in NAV_ITEMS.items():
            if hand.contains_point(rect, pt):
                self.page = name
                return
        if self.page == '消息':
            for name, rect, _ in self.convs:
                if hand.contains_point(rect, pt):
                    self.chat = name
                    return

    def downs(self) -> int:
        return sum(1 for m, _, _ in self.posts if m == hand.WM_LBUTTONDOWN)


class CommandCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patch('VERIFY_TIMEOUT_S', 0.2)
        self.patch('VERIFY_POLL_S', 0.01)
        self.patch('CLICK_HOLD_S', 0.0)
        self.dt = FakeDingTalk()

    def patch(self, name, value):
        old = getattr(hand, name)
        setattr(hand, name, value)
        self.addCleanup(setattr, hand, name, old)

    def run_cmd(self, *argv, backend=None):
        out = io.StringIO()
        dt = backend or self.dt
        code = hand.main([*argv, '--work-dir', self.tmp.name], backend_factory=lambda: dt, out_stream=out)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        line = json.loads(lines[0])
        self.assertEqual(line['code'], code)
        return line

    def assert_no_click(self, line):
        self.assertEqual(self.dt.posts, [])
        self.assertEqual(line.get('clicked', 0), 0)


class Names(unittest.TestCase):
    def test_redaction(self):
        self.assertEqual(hand.redact('通讯录'), '通讯录')
        self.assertEqual(hand.redact(' 文件 小助手 '), '文件小助手')
        self.assertEqual(hand.redact('测试同事'), '#' + hashlib.sha256('测试同事'.encode()).hexdigest()[:8])
        self.assertEqual(hand.redact('测试同事', show=True), '测试同事')
        self.assertEqual(hand.redact('99+'), '')

    def test_public_labels_include_required_and_only_interface_words(self):
        self.assertLessEqual({'消息', '通讯录', '工作台', '文件小助手'}, hand.PUBLIC_LABELS)
        self.assertNotIn('\u90ae\u7bb1\u52a9\u624b', hand.PUBLIC_LABELS)  # E08's bot name must come out hashed

    def test_badges_and_whitespace_are_no_name(self):
        for s in ('', '  ', '3', '99+', '​12'):
            self.assertEqual(hand.clean_name(s), '', s)
        self.assertEqual(hand.clean_name(' 测试3\u3000'), '测试3')

    def test_normalize_width_space_zero_width(self):
        self.assertEqual(hand.normalize('ＳＥＮＤ'), 'send')
        self.assertEqual(hand.normalize('通​讯 录'), '通讯录')


class SafetyWords(unittest.TestCase):
    def test_every_r2_word_is_refused_in_every_form(self):
        for word in ('发送', '发出', '回复', '转发', '删除', '撤回', '清空', '移除', '退出', '解散', '审批', '同意',
                     '拒绝', '通过', '驳回', '确认', '提交', '支付', '付款', '转账', '拉黑', '举报',
                     'Send', 'Reply', 'Forward', 'Delete', 'Approve', 'Reject', 'Submit', 'Confirm', 'Pay'):
            spaced = ' '.join(word)
            wide = ''.join(chr(ord(ch) + 0xFEE0) if ch.isascii() else ch for ch in word)
            for form in (word, f'测试{word}测试', spaced, word.upper(), word.lower(), wide):
                self.assertIsNotNone(hand.danger_word(form), form)

    def test_safe_names_pass(self):
        for s in ('消息', '通讯录', '工作台', '文件小助手', '测试同事'):
            self.assertIsNone(hand.danger_word(s), s)


class Geometry(unittest.TestCase):
    def test_measured_example(self):
        self.assertEqual(hand.to_client((73, 419), (3, 0)), (70, 419))

    def test_dpi_scaling(self):
        # a window Windows bitmap-scales: its client units are monitor_dpi/window_dpi physical pixels
        for mdpi, expect in ((96, (150, 75)), (120, (120, 60)), (144, (100, 50)), (192, (75, 38))):
            scale = hand.dpi_scale(mdpi, 96)
            self.assertEqual(hand.to_client((153, 75), (3, 0), scale), expect, mdpi)
        # a DPI-aware window at 150% reports 144 itself: no scaling
        self.assertEqual(hand.dpi_scale(144, 144), 1.0)
        self.assertEqual(hand.dpi_scale(0, 96), 1.0)

    def test_left_secondary_monitor(self):
        x, y = hand.to_client((-1850, 419), (-1920, 0))
        self.assertEqual((x, y), (70, 419))
        x, y = hand.to_client((-1925, 10), (-1920, 0))  # just left of the client area: negative client x
        self.assertEqual((x, y), (-5, 10))

    def test_lparam_packs_negative_coordinates_as_16_bit(self):
        self.assertEqual(hand.pack_lparam(70, 419), (419 << 16) | 70)
        self.assertEqual(hand.pack_lparam(-5, 10), (10 << 16) | 0xFFFB)
        self.assertEqual(hand.pack_lparam(3, -2), (0xFFFE << 16) | 3)


class Ocr(unittest.TestCase):
    def test_box_goes_to_smallest_containing_control(self):
        big = hand.Ctl(id=0, type='ListItem', name='', cls='', rect=(0, 0, 400, 100))
        small = hand.Ctl(id=1, type='Button', name='', cls='', rect=(300, 10, 380, 40))
        unplaced = hand.assign_ocr([big, small], [((310, 15, 370, 35), '测试甲'), ((20, 20, 80, 40), '测试乙'),
                                                  ((900, 900, 950, 950), '测试丙')], (0, 0, 1000, 1000))
        self.assertEqual([t for _, t in small.ocr], ['测试甲'])
        self.assertEqual([t for _, t in big.ocr], ['测试乙'])
        self.assertEqual(unplaced, 1)

    def test_title_is_top_line_and_skips_badges(self):
        c = hand.Ctl(id=0, type='ListItem', name='', cls='', rect=(0, 0, 400, 60))
        c.ocr = [((20, 32, 200, 50), '测试预览'), ((350, 8, 380, 26), '3'), ((20, 8, 120, 26), '测试同事')]
        self.assertEqual(hand.name_of(c), ('测试同事', 'ocr'))

    def test_title_ignores_a_separate_icon_glyph(self):
        # measured on WIN: the 日历 nav item reads as an icon box (22,260,35,271) plus the label (43,257,73,273)
        c = hand.Ctl(id=0, type='ListItem', name='', cls='', rect=(3, 246, 143, 282))
        c.ocr = [((22, 260, 35, 271), '测试'), ((43, 257, 73, 273), '日历')]
        self.assertEqual(hand.ocr_title(c), '日历')

    def test_nav_ocr_region_trims_icon_strip(self):
        self.assertEqual(hand.nav_ocr_region((3, 40, 143, 1026), 96), (39, 40, 143, 1026))
        self.assertEqual(hand.nav_ocr_region((3, 336, 143, 1026), 96), (39, 336, 143, 1026))
        self.assertEqual(hand.nav_ocr_region((0, 0, 175, 900), 120), (45, 0, 175, 900))
        self.assertEqual(hand.nav_ocr_region((0, 0, 210, 900), 144), (54, 0, 210, 900))
        self.assertEqual(hand.nav_ocr_region((0, 0, 280, 900), 192), (72, 0, 280, 900))
        # a narrow bar is left untouched so it never becomes empty
        self.assertEqual(hand.nav_ocr_region((3, 40, 50, 400), 96), (3, 40, 50, 400))


class Static(unittest.TestCase):
    def test_no_forbidden_calls(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'hand.py'), encoding='utf-8') as f:
            src = f.read()
        pattern = (r'SendInput|SetCursorPos|mouse_event|keybd_event|SetForegroundWindow|WM_KEYDOWN|WM_CHAR|'
                   r'WM_SETTEXT|import socket|http\.|urllib|requests|llm_client|openai|llama|screenpipe')
        hits = [f'{i}: {ln}' for i, ln in enumerate(src.splitlines(), 1) if re.search(pattern, ln)]
        self.assertEqual(hits, [])


class Commands(CommandCase):
    def test_line_has_common_fields(self):
        line = self.run_cmd('where')
        for k in ('ok', 'code', 'reason', 'cmd', 'ts_utc', 'commit', 'session_id', 'locked', 'dpi', 'model_calls',
                  'timing_ms'):
            self.assertIn(k, line)
        self.assertEqual(line['model_calls'], 0)
        self.assertEqual(set(line['timing_ms']), set(hand.TIMING_KEYS))
        self.assertTrue(line['ts_utc'].endswith('Z'))
        with open(os.path.join(self.tmp.name, 'actions.jsonl'), encoding='utf-8') as f:
            self.assertEqual(json.loads(f.read().splitlines()[-1]), line)

    def test_output_is_ascii(self):
        out = io.StringIO()
        hand.main(['where', '--work-dir', self.tmp.name], backend_factory=lambda: self.dt, out_stream=out)
        out.getvalue().encode('ascii')

    def test_where_reads_pages(self):
        self.assertEqual(self.run_cmd('where')['page'], 'unknown')  # 钉盘 is not one of the three pages
        self.dt.page = '通讯录'
        self.assertEqual(self.run_cmd('where')['page'], '通讯录')
        self.dt.page = '消息'
        line = self.run_cmd('where')
        self.assertEqual((line['page'], line['chat']), ('消息', '文件小助手'))

    def test_list(self):
        self.dt.page = '消息'
        line = self.run_cmd('list')
        self.assertEqual(line['code'], 0)
        names = [c['name'] for c in line['controls']]
        self.assertLessEqual({'消息', '通讯录', '工作台', '文件小助手'}, set(names))
        self.assertIn('#' + hashlib.sha256('测试同事'.encode()).hexdigest()[:8], names)
        s = line['stats']
        self.assertEqual((s['clickable'], s['named_uia'], s['named_ocr']), (7, 1, 6))
        self.assertEqual(s['ratio'], 1.0)

    # exit 0
    def test_nav_clicks_once_and_verifies(self):
        line = self.run_cmd('nav', '--to', '通讯录')
        self.assertEqual((line['code'], line['reason'], line['clicked']), (0, 'ok', 1))
        self.assertEqual((line['page_before'], line['page_after']), ('unknown', '通讯录'))
        self.assertEqual(line['match']['source'], 'ocr')
        self.assertEqual(line['client_points'], [[70, 444]])
        self.assertEqual([m for m, _, _ in self.dt.posts], [hand.WM_MOUSEMOVE, hand.WM_LBUTTONDOWN, hand.WM_LBUTTONUP])
        self.assertEqual(self.dt.posts[1][1], hand.MK_LBUTTON)
        self.assertEqual(line['cursor_before'], line['cursor_after'])

    def test_already_there_does_not_click(self):
        self.dt.page = '通讯录'
        line = self.run_cmd('nav', '--to', '通讯录')
        self.assertEqual((line['code'], line['reason']), (0, 'already_there'))
        self.assert_no_click(line)

    def test_open_chat_from_another_page_takes_two_clicks(self):
        self.dt.page, self.dt.chat = '工作台', '测试同事'
        line = self.run_cmd('open-chat', '--name', '文件小助手')
        self.assertEqual((line['code'], line['clicked']), (0, 2))
        self.assertEqual((line['page_after'], line['chat_after']), ('消息', '文件小助手'))

    def test_open_chat_already_open(self):
        self.dt.page = '消息'
        line = self.run_cmd('open-chat', '--name', '文件小助手')
        self.assertEqual((line['code'], line['reason']), (0, 'already_there'))
        self.assert_no_click(line)

    # exit 1
    def test_internal_error(self):
        self.dt.fail = RuntimeError('测试同事')
        line = self.run_cmd('where')
        self.assertEqual((line['code'], line['reason']), (1, 'internal_error'))
        self.assertNotIn('测试同事', json.dumps(line, ensure_ascii=False))

    # exit 2
    def test_bad_args(self):
        for argv in (('nav',), ('jump',), ('open-chat', '--name', ' ')):
            line = self.run_cmd(*argv)
            self.assertEqual(line['code'], 2, argv)
        self.assertEqual(self.dt.posts, [])

    # exit 3
    def test_app_not_running(self):
        self.dt.running = False
        self.assertEqual(self.run_cmd('nav', '--to', '通讯录')['reason'], 'app_not_running')
        self.assertEqual(self.dt.posts, [])

    # exit 4
    def test_window_unusable(self):
        cases = (('iconic', True, 'window_minimized'), ('console', False, 'no_interactive_session'),
                 ('hung', True, 'window_unresponsive'))
        for attr, value, reason in cases:
            dt = FakeDingTalk()
            setattr(dt, attr, value)
            line = self.run_cmd('nav', '--to', '通讯录', backend=dt)
            self.assertEqual((line['code'], line['reason'], line['clicked']), (4, reason, 0))
            self.assertEqual(dt.posts, [])
        dt = FakeDingTalk()
        dt.console = False
        self.assertEqual(self.run_cmd('doctor', backend=dt)['reason'], 'no_interactive_session')

    def test_total_timeout(self):
        self.patch('TOTAL_TIMEOUT_S', 0.05)
        exits = []
        self.patch('_exit', exits.append)
        release = threading.Event()
        dt = FakeDingTalk()
        slow = dt.controls

        def hang(*a, **kw):
            release.wait(2)
            return slow(*a, **kw)
        dt.controls = hang
        out = io.StringIO()
        threading.Timer(0.5, release.set).start()
        hand.main(['where', '--work-dir', self.tmp.name], backend_factory=lambda: dt, out_stream=out)
        line = json.loads(out.getvalue().splitlines()[0])
        self.assertEqual((line['code'], line['reason']), (4, 'window_unresponsive'))
        self.assertEqual(exits, [4])

    # exit 5 (R4)
    def test_not_found_keeps_near_names_as_candidates_only(self):
        self.dt.page = '消息'
        line = self.run_cmd('open-chat', '--name', '测试邮箱')
        self.assertEqual((line['code'], line['reason']), (5, 'not_found'))
        self.assert_no_click(line)
        self.assertIn('#' + hashlib.sha256('测试邮箱助手'.encode()).hexdigest()[:8],
                      [c['name'] for c in line['candidates']])

    def test_candidates_at_most_five_and_redacted(self):
        self.dt.page = '消息'
        self.dt.convs = conv_rows([f'测试群{i}' for i in range(8)])
        line = self.run_cmd('open-chat', '--name', '测试群')
        self.assertEqual(line['code'], 5)
        self.assertLessEqual(len(line['candidates']), 5)
        self.assertTrue(all(c['name'].startswith('#') for c in line['candidates']))
        self.assertNotIn('测试群', json.dumps(line, ensure_ascii=False))

    def test_exact_match_ignores_width_space_and_zero_width(self):
        self.dt.page = '消息'
        # 测试同事 with a zero-width and an ideographic space
        line = self.run_cmd('open-chat', '--name', '\u6d4b\u8bd5\u200b\u540c\u4e8b\u3000')
        self.assertEqual((line['code'], line['clicked']), (0, 1))

    # exit 6
    def test_ambiguous(self):
        self.dt.page = '消息'
        self.dt.convs = conv_rows(['测试同事', '测试同事', '文件小助手'])
        line = self.run_cmd('open-chat', '--name', '测试同事')
        self.assertEqual((line['code'], line['reason']), (6, 'ambiguous'))
        self.assert_no_click(line)

    # exit 7 (R1, R2)
    def test_r1_nav_only_accepts_three_pages(self):
        for target in ('日历', '钉盘', '文件小助手'):
            line = self.run_cmd('nav', '--to', target)
            self.assertEqual((line['code'], line['reason'], line.get('rule')), (7, 'refused', 'R1'), target)
        self.assertEqual(self.dt.posts, [])

    def test_r2_target_refused(self):
        for argv in (('nav', '--to', '发送'), ('open-chat', '--name', '发送'), ('open-chat', '--name', '删除'),
                     ('open-chat', '--name', '测试 Ｐａｙ')):
            line = self.run_cmd(*argv)
            self.assertEqual((line['code'], line.get('rule')), (7, 'R2'), argv)
        self.assertEqual(self.dt.posts, [])

    def test_r2_ocr_text_inside_matched_control_refused(self):
        self.dt.page = '消息'
        self.dt.extra_previews['测试同事'] = '测试请审批'
        line = self.run_cmd('open-chat', '--name', '测试同事')
        self.assertEqual((line['code'], line.get('rule')), (7, 'R2'))
        self.assert_no_click(line)

    # R3
    def test_r3_same_name_outside_region_is_not_clicked(self):
        self.dt.page = '消息'
        self.dt.convs = conv_rows(['测试同事'])
        self.dt.chat = '测试同事'
        # a ListItem named like the target in the chat body, outside ConvListView
        self.dt.extra = [hand.Ctl(id=0, type='ListItem', name='文件小助手', cls='', rect=(600, 300, 900, 340))]
        line = self.run_cmd('open-chat', '--name', '文件小助手')
        self.assertEqual(line['code'], 5)
        self.assert_no_click(line)

    def test_r3_nav_ignores_same_name_outside_nav_bar(self):
        self.dt.extra = [hand.Ctl(id=0, type='Button', name='工作台', cls='', rect=(600, 300, 700, 340))]
        line = self.run_cmd('nav', '--to', '工作台')
        self.assertEqual(line['code'], 0)
        self.assertEqual(line['client_points'], [[70, 372]])  # the nav item's centre, not (647, 320)

    # exit 8 (R9: one click, no retry)
    def test_not_verified_after_one_click(self):
        self.dt.effective = False
        line = self.run_cmd('nav', '--to', '工作台')
        self.assertEqual((line['code'], line['reason'], line['clicked']), (8, 'not_verified', 1))
        self.assertEqual(self.dt.downs(), 1)

    def test_open_chat_never_exceeds_two_clicks(self):
        self.dt.effective = False
        self.dt.page = '工作台'
        line = self.run_cmd('open-chat', '--name', '文件小助手')
        self.assertEqual(line['code'], 8)
        self.assertEqual(self.dt.downs(), 1)  # the nav click failed: no second click

    # exit 9 (R6, obstruction, modal, busy)
    def test_r6_target_moved_more_than_4px(self):
        self.dt.shift = 5
        line = self.run_cmd('nav', '--to', '工作台')
        self.assertEqual((line['code'], line['reason']), (9, 'stale_target'))
        self.assert_no_click(line)

    def test_r6_target_moved_4px_still_clicks(self):
        self.dt.shift = 4
        self.assertEqual(self.run_cmd('nav', '--to', '工作台')['code'], 0)

    def test_r6_name_changed(self):
        self.dt.rename = True
        line = self.run_cmd('open-chat', '--name', '文件小助手')  # 消息 is a UIA-named button
        self.assertEqual((line['code'], line['reason']), (9, 'stale_target'))
        self.assert_no_click(line)

    def test_r6_ocr_name_changed_before_click(self):
        self.dt.ocr_swap_from = 2  # call 1 reads the nav bar for page and match, call 2 is the re-check
        line = self.run_cmd('nav', '--to', '工作台')
        self.assertEqual((line['code'], line['reason'], line.get('detail')), (9, 'stale_target', 'name_changed'))
        self.assert_no_click(line)

    def test_nav_reads_the_nav_bar_once_before_the_recheck(self):
        self.run_cmd('nav', '--to', '工作台')
        self.assertEqual(self.dt.ocr_calls, 3)  # page and match share one pass; re-check; verify

    def test_e06_nav_trims_icon_strip_for_ocr(self):
        self.dt.pollute_untrimmed_nav = True
        line = self.run_cmd('nav', '--to', '工作台')
        self.assertEqual((line['code'], line['page_after'], line['clicked']), (0, '工作台', 1))
        self.assertTrue(all(r[0] == NAV[0] + hand.NAV_ICON_STRIP_96 for r in self.dt.ocr_regions))
        self.dt.ocr_regions.clear()
        lst = self.run_cmd('list')
        self.assertEqual(lst['code'], 0)
        self.assertIn('工作台', {c['name'] for c in lst['controls']})
        self.assertIn((NAV[0] + hand.NAV_ICON_STRIP_96, NAV[1], NAV[2], NAV[3]), self.dt.ocr_regions)

    def test_obstructed_and_modal(self):
        for attr, value in (('covered', True), ('enabled', False)):
            dt = FakeDingTalk()
            setattr(dt, attr, value)
            line = self.run_cmd('nav', '--to', '通讯录', backend=dt)
            self.assertEqual((line['code'], line['reason']), (9, 'obstructed'))
            self.assertEqual(dt.posts, [])

    def test_r9_second_instance_is_busy(self):
        lock = hand.Lock(os.path.join(self.tmp.name, 'hand.lock'))
        self.assertTrue(lock.acquire())
        try:
            line = self.run_cmd('nav', '--to', '工作台')
        finally:
            lock.release()
        self.assertEqual((line['code'], line['reason']), (9, 'busy'))
        self.assertEqual(self.dt.posts, [])
        self.assertEqual(self.run_cmd('nav', '--to', '工作台')['code'], 0)

    # exit 10
    def test_env_not_ready(self):
        self.dt.ocr_ok = False
        line = self.run_cmd('nav', '--to', '通讯录')
        self.assertEqual((line['code'], line['reason']), (10, 'env_not_ready'))
        self.assertEqual(self.dt.posts, [])
        if sys.platform != 'win32':
            out = io.StringIO()
            self.assertEqual(hand.main(['doctor', '--work-dir', self.tmp.name], out_stream=out), 10)

    def test_window_dpi_scaling_reaches_the_click(self):
        self.dt.dpi, self.dt.monitor_dpi = 96, 144
        line = self.run_cmd('nav', '--to', '通讯录')
        self.assertEqual(line['client_points'], [[47, 296]])  # (73-3)/1.5, 444/1.5


if __name__ == '__main__':
    unittest.main()
