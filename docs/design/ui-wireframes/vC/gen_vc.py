#!/usr/bin/env python3
# 版本 C「任务/承诺优先」线稿生成器（只出 SVG，再用 rsvg-convert 转 PNG）
import sys, os
from xml.sax.saxutils import escape

OUT = sys.argv[1]
FONT = "Noto Sans CJK SC, Noto Sans CJK, sans-serif"
INK, DIM, FAINT, LINE, FILL, FILL2 = "#222", "#5c5c5c", "#8f8f8f", "#c9c9c9", "#f6f6f6", "#ececec"
ACC, ACCS = "#3b6fd8", "#e6edfb"     # 选中
AMB, AMBS = "#b97a0a", "#fbf1dc"     # 待确认
OK = "#3d9a6a"
NOTE = "#d0453a"                     # 标注


class S:
    def __init__(self, w, h):
        self.w, self.h, self.o = w, h, []

    def add(self, s): self.o.append(s)

    def rect(self, x, y, w, h, r=0, fill="none", stroke=LINE, sw=1, dash=None, op=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        o = f' opacity="{op}"' if op else ""
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{d}{o}/>')

    def line(self, x1, y1, x2, y2, c=LINE, sw=1, dash=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{c}" stroke-width="{sw}"{d}/>')

    def t(self, x, y, s, fs=12, c=INK, w=400, anchor="start", italic=False):
        st = ' font-style="italic"' if italic else ""
        self.add(f'<text x="{x}" y="{y}" font-family="{FONT}" font-size="{fs}" fill="{c}" font-weight="{w}" text-anchor="{anchor}"{st}>{escape(s)}</text>')

    def circle(self, x, y, r, fill="none", stroke=INK, sw=1):
        self.add(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>')

    def path(self, d, fill="none", stroke=INK, sw=1, dash=None):
        dd = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<path d="{d}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{dd}/>')

    def save(self, name):
        body = "\n".join(self.o)
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" height="{self.h}" viewBox="0 0 {self.w} {self.h}">\n'
               f'<rect width="100%" height="100%" fill="#ffffff"/>\n{body}\n</svg>\n')
        with open(os.path.join(OUT, name), "w") as f:
            f.write(svg)


def tw(s, fs):
    return sum(fs * (0.56 if ord(ch) < 0x2e80 else 1.0) for ch in s)


def pill(g, x, y, s, fs=10, c=DIM, fill=FILL2, stroke=None, h=16, dash=None, w=None):
    ww = w or tw(s, fs) + 10
    g.rect(x, y, ww, h, r=h / 2, fill=fill, stroke=stroke or fill, dash=dash)
    g.t(x + ww / 2, y + h / 2 + fs * 0.36, s, fs, c, anchor="middle")
    return ww


def ev(g, x, y, s, approx=False, sel=False, gone=False):
    """证据胶囊：▶ 14:32；≈ 表示 chunk_approx；原声已清理时只定位不播放"""
    label = ("⌖ " if gone else "▶ ") + ("≈" if approx else "") + s
    c = ACC if sel else (FAINT if gone else DIM)
    return pill(g, x, y, label, 10, c, fill="#ffffff", stroke=ACC if sel else LINE, h=16, dash="2 2" if approx else None)


def badge(g, x, y, s, kind="n"):
    col = {"n": (DIM, FILL2), "g": (FAINT, "#f1f1f1")}[kind]
    return pill(g, x, y, s, 10, col[0], fill=col[1], h=15)


def callout(g, x, y, n):
    g.circle(x, y, 9, fill=NOTE, stroke=NOTE)
    g.t(x, y + 4, str(n), 11, "#fff", 700, "middle")


def dirpill(g, x, y, kind):
    m = {"me": ("我答应", INK, "#ffffff", INK),
         "them": ("对方答应", INK, "#ffffff", DIM),
         "todo": ("待办", DIM, FILL2, FILL2),
         "dec": ("决定", DIM, FILL2, FILL2),
         "q": ("未决", DIM, FILL2, FILL2)}[kind]
    return pill(g, x, y, m[0], 10, m[1], fill=m[2], stroke=m[3], h=16)


def actions(g, x, y, confirm=False):
    """行内操作：✓ 确认/完成 · ✎ 改截止日 · ✕ 忽略（无弹窗）"""
    items = [("✓", OK), ("✎", DIM), ("✕", FAINT)]
    for i, (s, c) in enumerate(items):
        cx = x + i * 20
        g.rect(cx, y, 16, 16, r=4, fill="#fff", stroke=AMB if (confirm and i == 0) else LINE)
        g.t(cx + 8, y + 12, s, 11, c, 600, "middle")


# =====================================================================
# 宽屏：1180×740 窗口 + 右侧标注 + 底部三档/确认流
# =====================================================================
def widescreen():
    g = S(1660, 1110)
    ox, oy = 30, 74
    X = lambda v: ox + v
    Y = lambda v: oy + v
    g.t(30, 32, "版本 C「任务 / 承诺优先」· 完整窗口（wide ≥ 1100，1180×740）", 18, INK, 700)
    g.t(30, 54, "视觉与导航重心：区域 6 默认落在「承诺·待办」账本；场景简报仍在区域 7，承诺组置顶。不新增第 9 个焦点区域、不加侧栏。", 12, DIM)

    g.rect(X(0), Y(0), 1180, 740, r=10, fill="#fff", stroke="#888", sw=1.5)
    # ---- 区域 1 头部 ----
    g.line(X(0), Y(44), X(1180), Y(44))
    g.rect(X(14), Y(14), 16, 16, r=4, stroke=INK)
    g.t(X(38), Y(27), "回听", 15, INK, 700)
    g.t(X(76), Y(27), "完整回溯", 11, FAINT)
    g.circle(X(146), Y(23), 3.5, fill=OK, stroke=OK)
    g.t(X(154), Y(27), "WIN 在线 · 语义缓存 14:52", 11, DIM)
    for i, s in enumerate(["?", "—", "✕"]):
        g.t(X(1120 + i * 22), Y(27), s, 13, DIM, anchor="middle")
    # ---- 区域 2/3 筛选条 ----
    g.line(X(0), Y(90), X(1180), Y(90))
    g.rect(X(14), Y(52), 300, 30, r=6, fill=FILL, stroke=LINE)
    g.t(X(26), Y(71), "⌕  搜索 原句 / 承诺 / 待办 / 决定 / 实体", 11, FAINT)
    g.rect(X(326), Y(54), 150, 26, r=6, stroke=LINE)
    g.t(X(338), Y(71), "11月28日 周五  ▾", 11, INK)
    xs = X(488)
    for i, s in enumerate(["全部", "麦", "系统"]):
        g.rect(xs, Y(54), 46, 26, fill=ACCS if i == 0 else "#fff", stroke=LINE)
        g.t(xs + 23, Y(71), s, 11, ACC if i == 0 else DIM, anchor="middle")
        xs += 46
    g.rect(X(640), Y(60), 14, 14, r=3, stroke=FAINT)
    g.t(X(660), Y(72), "只看有字", 11, DIM)
    g.rect(X(732), Y(60), 14, 14, r=3, fill=ACC, stroke=ACC)
    g.t(X(739), Y(71), "✓", 10, "#fff", 700, "middle")
    g.t(X(752), Y(72), "隐藏噪音与媒体", 11, DIM)
    callout(g, X(842), Y(67), 1)

    # ---- 区域 4 日历栏 ----
    g.line(X(228), Y(94), X(228), Y(684))
    g.t(X(16), Y(118), "2026 年 11 月", 12, INK, 600)
    wd = "一二三四五六日"
    for i, ch in enumerate(wd):
        g.t(X(24 + i * 28), Y(142), ch, 10, FAINT, anchor="middle")
    d = 1
    start = 6  # 11/1 是周日
    for cell in range(35):
        r, c = divmod(cell, 7)
        if cell < start or d > 30:
            continue
        cx, cy = X(24 + c * 28), Y(162 + r * 24)
        if d == 28:
            g.rect(cx - 11, cy - 13, 22, 19, r=5, fill=ACC, stroke=ACC)
            g.t(cx, cy, str(d), 10, "#fff", 700, "middle")
        else:
            g.t(cx, cy, str(d), 10, INK if d <= 30 else FAINT, anchor="middle")
        d += 1
    g.t(X(16), Y(312), "近几天", 11, FAINT)
    for i, (a, b) in enumerate([("今天 11/30", "1 小时 · 2 段"), ("昨天 11/29", "无录音"), ("11/28 周五", "6 小时 · 9 段"), ("11/27 周四", "4 小时 · 6 段")]):
        yy = Y(330 + i * 34)
        if i == 2:
            g.rect(X(10), yy - 4, 208, 30, r=6, fill=ACCS, stroke=ACCS)
        g.t(X(18), yy + 10, a, 11, INK, 600 if i == 2 else 400)
        g.t(X(18), yy + 23, b, 10, FAINT)
    g.t(X(16), Y(660), "（区域 4 不改：vC 不在日历上加承诺角标，", 9, FAINT)
    g.t(X(16), Y(673), "  跨天账本属 L3 预留）", 9, FAINT)

    # ---- 全天条 ----
    g.t(X(242), Y(112), "11月28日 周五 · 录了 6 小时 12 分 · 9 段 · 7 段有字", 11, DIM)
    def hx(h):  # 0..24 → 全天条 x
        return X(264) + (902 * h / 24)
    g.rect(X(264), Y(122), 902, 11, r=2, fill=FILL, stroke=FILL)
    g.rect(X(264), Y(136), 902, 11, r=2, fill=FILL, stroke=FILL)
    for a, b in [(9.2, 9.6), (11.1, 11.25), (14.5, 15.12), (15.66, 16.33), (16.75, 17.5)]:
        g.rect(hx(a), Y(122), hx(b) - hx(a), 11, r=2, fill="#9a9a9a", stroke="#9a9a9a")
    for a, b in [(14.5, 15.12), (15.66, 16.33), (16.75, 17.5)]:
        g.rect(hx(a), Y(136), hx(b) - hx(a), 11, r=2, fill="#cfcfcf", stroke="#cfcfcf")
    g.t(X(244), Y(132), "◖", 10, DIM)
    g.t(X(244), Y(146), "◗", 10, DIM)
    for h in range(0, 25, 3):
        g.t(hx(h), Y(162), f"{h:02d}", 9, FAINT, anchor="middle")
    g.rect(hx(14), Y(118), hx(18) - hx(14), 33, r=4, fill="none", stroke=ACC, sw=1.5)

    # ---- 放大时间线 + 场景顶边线 ----
    g.t(X(242), Y(196), "14:00 – 18:00", 13, INK, 700)
    g.t(X(350), Y(196), "拖动平移 · 滚轮缩放 · 双击从此处播放", 10, FAINT)
    bx = X(940)
    for i, s in enumerate(["1 小时", "4 小时", "全天"]):
        g.rect(bx, Y(184), 52, 20, fill=ACCS if i == 1 else "#fff", stroke=LINE)
        g.t(bx + 26, Y(198), s, 10, ACC if i == 1 else DIM, anchor="middle")
        bx += 52
    g.rect(X(1102), Y(184), 64, 20, r=4, stroke=LINE)
    g.t(X(1134), Y(198), "压缩空白", 10, DIM, anchor="middle")
    def tx(h):  # 14..18
        return X(264) + 902 * (h - 14) / 4
    for h in [14, 14.5, 15, 15.5, 16, 16.5, 17, 17.5, 18]:
        lab = f"{int(h):02d}:{'30' if h % 1 else '00'}"
        g.t(tx(h), Y(212), lab, 9, FAINT, anchor="middle")
        g.line(tx(h), Y(216), tx(h), Y(330), "#eeeeee")
    # 场景顶边线（3px 极淡）+ 承诺/待办证据刻痕 ◆
    scenes = [(14.5, 15.12, "通话 · 确认第二档报价单…", INK), (15.66, 16.33, "会议 · 例会 Q1 排期", INK), (16.75, 17.5, "媒体 · 播客（仅标题）", FAINT)]
    for a, b, lab, c in scenes:
        g.rect(tx(a), Y(222), tx(b) - tx(a), 3, fill="#bdbdbd" if c == INK else "#e3e3e3", stroke="none")
        g.line(tx(a), Y(219), tx(a), Y(229), "#9a9a9a")
        g.t(tx(a) + 4, Y(237), lab, 9, DIM if c == INK else FAINT)
    for h, kind in [(14.54, "me"), (14.78, "them"), (15.92, "q")]:
        col = AMB if kind == "q" else INK
        g.path(f"M{tx(h)} {Y(217)} l4 5 l-4 5 l-4 -5 z", fill="#fff" if kind == "q" else col, stroke=col)
    g.rect(X(242), Y(244), 14, 48, stroke="none")
    g.t(X(246), Y(272), "◖", 11, DIM)
    g.t(X(246), Y(318), "◗", 11, DIM)
    for a, b in [(14.5, 15.12), (15.66, 16.33), (16.75, 17.5)]:
        g.rect(tx(a), Y(246), tx(b) - tx(a), 36, r=3, fill="#a5a5a5", stroke="#a5a5a5")
        g.rect(tx(a), Y(288), tx(b) - tx(a), 36, r=3, fill="#d4d4d4", stroke="#d4d4d4")
    # 播放头
    g.line(tx(14.535), Y(242), tx(14.535), Y(330), ACC, 1.5)
    # 悬停提示
    g.rect(tx(14.62), Y(252), 238, 40, r=6, fill="#fff", stroke="#999")
    g.t(tx(14.62) + 10, Y(268), "通话 · 确认第二档报价单与下周三安装交付", 10, INK, 600)
    g.t(tx(14.62) + 10, Y(283), "◆ 承诺 2 · 待办 1 · 待确认 1", 10, DIM)
    callout(g, tx(15.12) + 14, Y(226), 2)

    # ---- 区域 6：账本 / 场景 / 原始片段 ----
    g.line(X(610), Y(356), X(610), Y(684))
    seg = [("承诺·待办 5", True), ("场景 6", False), ("原始片段 9", False)]
    sx = X(242)
    for s, on in seg:
        w = 124 if on else 112
        g.rect(sx, Y(356), w, 26, fill=ACCS if on else "#fff", stroke=ACC if on else LINE)
        g.t(sx + w / 2, Y(373), s, 11, ACC if on else DIM, 600 if on else 400, "middle")
        sx += w
    callout(g, X(600), Y(369), 3)

    # 分组：待确认置顶
    y = Y(392)
    def ghead(y, s, c=FAINT, extra=None):
        g.t(X(244), y + 12, s, 10, c, 600)
        if extra:
            g.t(X(600), y + 12, extra, 10, FAINT, anchor="end")
        return y + 16

    y = ghead(y, "● 待确认 · 2", AMB, "依次确认  ⏎ 听证据")
    # 待确认行 1
    g.rect(X(242), y, 360, 36, r=6, fill=AMBS, stroke=AMB, dash="4 3")
    xx = X(250) + dirpill(g, X(250), y + 5, "them") + 6
    g.t(xx, y + 17, "周一前给出 Q1 接口排期", 12, INK)
    g.t(X(250), y + 31, "说话人未识别 → 我 · 12/1 周一 · 会议 15:40", 10, DIM)
    ev(g, X(470), y + 19, "15:55")
    actions(g, X(540), y + 4, confirm=True)
    g.t(X(596), y + 31, "说话人未识别", 9, AMB, anchor="end")
    y += 39
    # 待确认行 2
    g.rect(X(242), y, 360, 36, r=6, fill=AMBS, stroke=AMB, dash="4 3")
    xx = X(250) + dirpill(g, X(250), y + 5, "me") + 6
    g.t(xx, y + 17, "把接口文档发给同事 B", 12, INK)
    g.t(X(250), y + 31, "我 → 同事 B · 明天 · 会议 15:40", 10, DIM)
    ev(g, X(470), y + 19, "16:02", approx=True)
    actions(g, X(540), y + 4, confirm=True)
    g.t(X(596), y + 31, "≈ 近似时间", 9, AMB, anchor="end")
    y += 41
    callout(g, X(236), Y(410), 4)

    y = ghead(y, "我答应 · 1")
    g.rect(X(242), y, 360, 36, r=6, fill=ACCS, stroke=ACCS)
    g.rect(X(242), y + 6, 3, 24, r=1.5, fill=ACC, stroke=ACC)
    xx = X(252) + dirpill(g, X(252), y + 5, "me") + 6
    g.t(xx, y + 17, "收到样板后确认颜色", 12, INK, 600)
    xx2 = xx + tw("收到样板后确认颜色", 12) + 6
    badge(g, xx2, y + 6, "＋待办")
    g.t(X(252), y + 31, "我 → 说话人 2 · 收到后（模糊）· 通话 14:30", 10, DIM)
    ev(g, X(470), y + 19, "14:32", sel=True)
    actions(g, X(540), y + 4)
    y += 41
    y = ghead(y, "对方答应 · 1")
    g.rect(X(242), y, 360, 36, r=6, fill=FILL, stroke=LINE)
    xx = X(250) + dirpill(g, X(250), y + 5, "them") + 6
    g.t(xx, y + 17, "发出修改版报价单到邮箱", 12, INK)
    g.t(X(250), y + 31, "说话人 2 → 我 · 今天 16:00 · 通话 14:30", 10, DIM)
    ev(g, X(470), y + 19, "14:46")
    actions(g, X(540), y + 4)
    y += 41
    y = ghead(y, "我的待办 · 1")
    g.rect(X(242), y, 360, 36, r=6, fill=FILL, stroke=LINE)
    g.rect(X(250), y + 6, 13, 13, r=3, stroke=DIM)
    g.t(X(270), y + 17, "周五前把报价单发客户 A", 12, INK)
    g.t(X(250), y + 31, "口述 11:08 · 12/4 周五", 10, DIM)
    ev(g, X(470), y + 19, "11:08", approx=True)
    actions(g, X(540), y + 4)
    y += 39
    g.t(X(244), y + 12, "▸ 低置信候选 1（默认折叠）", 10, FAINT)
    g.t(X(600), y + 12, "仅当天 · 跨天账本 = L3", 9, FAINT, anchor="end")
    callout(g, X(236), y + 8, 5)

    # ---- 区域 7：转写头 + 场景简报 + 转写 ----
    R0 = 618
    g.t(X(R0 + 4), Y(372), "14:30 – 15:07 · 确认第二档报价单与下周三安装交付", 13, INK, 700)
    xx = X(R0 + 4)
    xx += pill(g, xx, Y(380), "通话", 10, INK, fill="#fff", stroke=INK) + 6
    g.t(xx, Y(392), "37 分 · 16 句 · 由「承诺·收到样板后确认颜色」定位", 10, DIM)
    g.rect(X(1110), Y(362), 56, 22, r=11, fill=ACCS, stroke=ACCS)
    g.t(X(1138), Y(377), "跟随", 10, ACC, anchor="middle")
    g.line(X(R0), Y(402), X(1166), Y(402))
    # 场景简报（≤ 35% 高）
    BY = 404
    g.rect(X(R0), Y(BY), 548, 120, r=6, fill="#fcfcfc", stroke=LINE)
    g.t(X(R0 + 10), Y(BY + 15), "▾ 场景简报", 11, INK, 700)
    g.t(X(R0 + 84), Y(BY + 15), "承诺 2 · 待办 1 · 决定 1 · 未决 1 · 要点 2", 10, DIM)
    g.t(X(1158), Y(BY + 15), "修正类型 · 重抽 · 🔒本地私密锁", 10, FAINT, anchor="end")
    xx = X(R0 + 10)
    g.t(xx, Y(BY + 35), "参与者", 10, FAINT)
    xx += 40
    xx += pill(g, xx, Y(BY + 24), "我", 10, INK, fill="#fff", stroke=LINE, h=16) + 4
    pill(g, xx, Y(BY + 24), "说话人 2  ✎ 认领", 10, DIM, fill="#fff", stroke=LINE, h=16, dash="3 2")
    rows = [("them", "发出修改版报价单到邮箱 · 今天 16:00", "14:46", False, False),
            ("me", "收到样板后确认颜色 · 收到后  ＋待办", "14:32", True, False),
            ("dec", "采用报价单第二档方案，安装暂排下周三下午", "14:32", False, False)]
    ry = Y(BY + 42)
    for kind, s, tm, sel, conf in rows:
        if sel:
            g.rect(X(R0 + 4), ry - 2, 540, 22, r=4, fill=ACCS, stroke=ACCS)
        xx = X(R0 + 10) + dirpill(g, X(R0 + 10), ry + 1, kind) + 6
        g.t(xx, ry + 13, s, 11, INK, 600 if sel else 400)
        ev(g, X(1040), ry + 1, tm, sel=sel)
        actions(g, X(1100), ry + 1)
        ry += 22
    # 滚动提示
    g.rect(X(R0 + 1), Y(BY + 106), 546, 13, fill="#f3f3f3", stroke="none")
    g.t(X(R0 + 10), Y(BY + 116), "↓ 内部滚动：未决 1（待确认）· 要点 2 ▸ · 低置信候选 0", 9, FAINT)
    callout(g, X(R0 - 2), Y(BY + 8), 6)

    # 转写
    TY = 530
    lines = [("14:31:40", "说话人 2", "运输那边我再确认一次，大概两百左右。", False),
             ("14:32:08", "我", "那就按第二档来，报价单麻烦周五前发我邮箱。", False),
             ("14:32:30", "我", "好，收到后我再确认一下颜色。", True),
             ("14:32:51", "说话人 2", "颜色样板也一起寄，周四能到。", False),
             ("14:33:10", "说话人 2", "交付时间我这边先按下周三下午排。", False),
             ("14:33:40", "我", "行，那安装那天我留人在。", False)]
    for i, (tm, sp, s, hl) in enumerate(lines):
        yy = Y(TY + i * 25)
        if hl:
            g.rect(X(R0), yy - 3, 548, 23, r=4, fill=ACCS, stroke=ACCS)
            g.rect(X(R0), yy, 3, 17, fill=ACC, stroke=ACC)
            pill(g, X(1112), yy + 1, "证据 · 承诺", 9, ACC, fill="#fff", stroke=ACC, h=15)
        g.t(X(R0 + 10), yy + 13, tm, 10, ACC if hl else FAINT)
        g.t(X(R0 + 70), yy + 13, sp, 10, DIM)
        g.t(X(R0 + 130), yy + 13, s, 12, INK)
    callout(g, X(R0 - 2), Y(TY + 58), 7)

    # ---- 区域 8 播放条 ----
    g.line(X(0), Y(684), X(1180), Y(684))
    g.circle(X(40), Y(712), 14, fill=ACC, stroke=ACC)
    g.t(X(40), Y(717), "❚❚", 10, "#fff", 700, "middle")
    g.t(X(66), Y(716), "‹5", 11, DIM)
    g.t(X(90), Y(716), "5›", 11, DIM)
    g.t(X(120), Y(716), "11/28 14:32:28 · 通话 · 混播 麦+系统", 11, DIM)
    g.rect(X(380), Y(709), 640, 5, r=2.5, fill=FILL2, stroke="none")
    g.rect(X(380), Y(709), 40, 5, r=2.5, fill=ACC, stroke="none")
    g.t(X(1040), Y(716), "1×", 11, DIM)
    g.t(X(1070), Y(716), "从证据前 2 秒起播", 10, FAINT)

    # ---- 右侧标注 ----
    AX = 1240
    notes = [
        (1, "筛选条新增「隐藏噪音与媒体」", "§5.2-1。vC 默认勾选：账本只收工作场景，媒体原声本就硬禁抽待办（§2.4）。"),
        (2, "场景顶边线 3px + 承诺刻痕 ◆", "§5.2-4。◆实心=已入账，◇琥珀=待确认；悬停提示换成「类型·L2 标题·待办数」。不遮挡块状态。"),
        (3, "区域 6 三段切换：承诺·待办 / 场景 / 原始片段", "§5.2-1 的「场景 / 原始片段」验收切换保留；vC 在其前加「承诺·待办」并设为当天有项时的默认。仍是区域 6 内部，不加第 9 区（§5.1-3）。"),
        (4, "待确认组置顶 = 确认流入口①", "display_tier=confirm（0.45–0.74）。琥珀虚线框 + 原因（说话人未识别 / ≈近似时间 / 场景待定）。不进 L3 账本（§3.4）。"),
        (5, "低置信候选默认折叠", "suppressed（<0.45）只在展开时出现；页脚声明账本仅当天，跨天「我答应过谁什么」是 L3（§4.4）。"),
        (6, "场景简报：承诺组置顶，≤35% 高", "§5.2-2。顺序 参与者→承诺/待办→决定→未决→要点（要点默认折叠，是 vC 的取舍）。超出内部滚动。修正类型/重抽/私密锁低存在感。"),
        (7, "证据胶囊跳播", "§3.3/§5.1-1：单击胶囊=转写滚动高亮原句；双击/⏎=从 max(scene.s, start−2s) 播。≈ 虚线胶囊=chunk_approx，与 TranscriptView 的 ax 一致。"),
    ]
    yy = 96
    for n, h, body in notes:
        callout(g, AX + 9, yy - 4, n)
        g.t(AX + 26, yy, h, 12, INK, 700)
        # 手动换行
        words, line_, ly = body, "", yy + 18
        maxw = 360
        for ch in words:
            if tw(line_ + ch, 11) > maxw:
                g.t(AX + 26, ly, line_, 11, DIM)
                ly += 16
                line_ = ""
            line_ += ch
        g.t(AX + 26, ly, line_, 11, DIM)
        yy = ly + 28

    # ---- 底部：三档 / 证据胶囊状态 / 确认流 ----
    BY0 = 850
    g.line(30, BY0 - 20, 1630, BY0 - 20, "#ddd")
    g.t(30, BY0, "A. 置信度三档（§3.4 display_tier）", 13, INK, 700)
    tiers = [("auto ≥ 0.75", "主视图直接显示", "solid"), ("confirm 0.45–0.74", "琥珀虚线 · 带原因 · 不进 L3", "conf"), ("suppressed < 0.45", "折叠在「低置信候选 N ▸」", "sup")]
    for i, (a, b, k) in enumerate(tiers):
        yy = BY0 + 18 + i * 52
        if k == "solid":
            g.rect(30, yy, 360, 40, r=6, fill=FILL, stroke=LINE)
        elif k == "conf":
            g.rect(30, yy, 360, 40, r=6, fill=AMBS, stroke=AMB, dash="4 3")
        else:
            g.rect(30, yy, 360, 40, r=6, fill="#fff", stroke="#e0e0e0", dash="1 3")
        xx = 38 + dirpill(g, 38, yy + 5, "me") + 6
        g.t(xx, yy + 17, a, 12, FAINT if k == "sup" else INK, 600)
        g.t(38, yy + 34, b, 10, FAINT if k == "sup" else DIM)
        if k == "conf":
            actions(g, 328, yy + 4, confirm=True)
        elif k == "solid":
            actions(g, 328, yy + 4)
    g.t(30, BY0 + 186, "i_owe / owner_is_self 行恒有 ✓确认·完成 / ✎改截止日 / ✕忽略（§3.4 确认点 1）。", 10, DIM)
    g.t(30, BY0 + 202, "决定只有 ✓（确认后才进 L3 决定史，确认点 2）。", 10, DIM)

    g.t(430, BY0, "B. 证据胶囊四态（§3.3）", 13, INK, 700)
    yy = BY0 + 22
    states = [("exact", "14:32", False, False, False, "精确句级，⏎ 从前 2 秒播"),
              ("approx", "11:08", True, False, False, "chunk_approx：≈ + 虚线描边"),
              ("selected", "14:32", False, True, False, "当前定位中的证据"),
              ("textonly", "09:14", False, False, True, "原声已清理：只滚动定位，不播放")]
    for i, (k, tm, ap, sel, gone, desc) in enumerate(states):
        ev(g, 430, yy + i * 30, tm, approx=ap, sel=sel, gone=gone)
        g.t(510, yy + i * 30 + 12, desc, 10, DIM)
    g.t(430, yy + 128, "失效 utterance_id：退回 start_ms±5s 内", 10, FAINT)
    g.t(430, yy + 143, "quote_exact 子串匹配高亮（§3.3-3）。", 10, FAINT)
    g.t(430, yy + 160, "quote_exact=null（转写已清理）：胶囊仍显时间，", 10, FAINT)
    g.t(430, yy + 175, "悬停只显「原句已按保留期清理」（§7.2）。", 10, FAINT)

    g.t(760, BY0, "C. 待确认档 → 确认流", 13, INK, 700)
    fx, fy = 760, BY0 + 20
    boxes = [("入口", ["① 区域 6 待确认组（置顶）", "② 紧凑面板「● 待确认 N →」", "   深链：打开完整窗 + 选中首条", "③ 简报内琥珀行 / 时间线 ◇"]),
             ("定位", ["选中 = 右侧切到所属场景", "转写滚到证据句并高亮", "（单击语义，不自动出声）"]),
             ("核对", ["⏎ / 双击胶囊：从前 2 秒听", "行下显示降档原因", "说话人未识别时可就地认领"]),
             ("裁决", ["Y ✓ 确认 → confirmed", "E ✎ 改 what / 截止日 → edited", "X ✕ 忽略 → dismissed（可撤销）"]),
             ("落盘", ["写 user_overrides（不被重算覆盖）", "离线：本地暂存「待同步」", "自动跳到下一条待确认"])]
    bw, gap = 162, 14
    for i, (h, ls) in enumerate(boxes):
        bx = fx + i * (bw + gap)
        g.rect(bx, fy, bw, 132, r=8, fill=AMBS if i in (0, 3) else "#fff", stroke=AMB if i in (0, 3) else "#999")
        g.t(bx + 10, fy + 20, f"{i + 1}. {h}", 12, INK, 700)
        for j, s in enumerate(ls):
            g.t(bx + 10, fy + 42 + j * 20, s, 10, DIM)
        if i < len(boxes) - 1:
            g.path(f"M{bx + bw + 2} {fy + 66} h{gap - 4}", stroke="#777", sw=1.5)
            g.path(f"M{bx + bw + gap - 6} {fy + 62} l4 4 l-4 4", stroke="#777", sw=1.5)
    g.t(fx, fy + 158, "快捷键只在区域 6/7 的焦点行生效；⏎ 保持「播放」语义不变（§5.1-1），Y/E/X 为 vC 新增建议键，与现有键位冲突需复核。", 10, FAINT)
    g.t(fx, fy + 174, "确认 ≠ 完成：确认只改 review_state；「完成」改 status=done，二者在 ✓ 按钮上用长按/二次点区分（vC 待评审）。", 10, FAINT)
    g.t(fx, fy + 190, "speaker unknown / interpolated 的归责项永远落在待确认（§2.6、§3.4），mixed_uncertain 场景的行动项同理（§2.4）。", 10, FAINT)

    g.t(30, 1090, "线稿 · 非视觉稿；颜色仅区分语义（蓝=选中，琥珀=待确认，红圈=标注）。实际取 Omarchy 主题 Theme.qml。", 10, FAINT)
    g.save("widescreen.svg")


# =====================================================================
# 紧凑面板：380×560，默认 / 搜索两态
# =====================================================================
def compact():
    g = S(1240, 830)
    g.t(30, 32, "版本 C「任务 / 承诺优先」· 紧凑面板（380×560）", 18, INK, 700)
    g.t(30, 54, "§5.2-3「极致克制，不塞待办管理器」：承诺只占 1 行可点摘要；不在面板内做确认操作，确认流一律深链到完整窗口。", 12, DIM)

    def panel(ox, oy, searching):
        X = lambda v: ox + v
        Y = lambda v: oy + v
        g.rect(X(0), Y(0), 380, 560, r=12, fill="#fff", stroke="#888", sw=1.5)
        P = 12
        # 头部
        g.rect(X(P), Y(12), 16, 16, r=4, stroke=INK)
        g.t(X(P + 24), Y(25), "回听", 15, INK, 700)
        g.t(X(330), Y(25), "⟳", 13, DIM, anchor="middle")
        g.t(X(356), Y(25), "⤢", 13, DIM, anchor="middle")
        g.circle(X(P + 4), Y(44), 3.5, fill=OK, stroke=OK)
        g.t(X(P + 12), Y(48), "WIN 在线", 10, DIM)
        # 今天两路
        g.rect(X(P), Y(60), 356, 76, r=8, fill=FILL, stroke=FILL)
        g.t(X(P + 12), Y(78), "今天 11月30日 周一", 11, INK, 600)
        g.t(X(P + 344), Y(78), "录了 1 小时 20 分", 10, DIM, anchor="end")
        def hx(h): return X(P + 12) + 332 * h / 24
        g.rect(X(P + 12), Y(92), 332, 8, r=2, fill="#e4e4e4", stroke="none")
        g.rect(X(P + 12), Y(103), 332, 8, r=2, fill="#e4e4e4", stroke="none")
        for a, b in [(9.0, 9.7), (10.5, 10.9), (11.1, 11.2)]:
            g.rect(hx(a), Y(92), hx(b) - hx(a), 8, r=2, fill="#9a9a9a", stroke="none")
        for a, b in [(9.0, 9.7)]:
            g.rect(hx(a), Y(103), hx(b) - hx(a), 8, r=2, fill="#cfcfcf", stroke="none")
        for h in [0, 6, 12, 18, 24]:
            g.t(hx(h), Y(126), f"{h:02d}", 9, FAINT, anchor="middle")
        # vC：承诺摘要条（唯一新增，1 行）
        if not searching:
            g.rect(X(P), Y(146), 356, 32, r=8, fill="#fff", stroke=INK)
            xx = X(P + 10)
            xx += pill(g, xx, Y(154), "我答应 2", 10, INK, fill="#fff", stroke=INK) + 6
            xx += pill(g, xx, Y(154), "对方答应 1", 10, INK, fill="#fff", stroke=DIM) + 6
            xx += pill(g, xx, Y(154), "● 待确认 2", 10, AMB, fill=AMBS, stroke=AMB, dash="3 2") + 6
            g.t(X(P + 300), Y(166), "今日到期 1", 9, DIM, anchor="end")
            g.t(X(P + 344), Y(167), "→", 13, INK, 700, "end")
            sy = 188
        else:
            sy = 146
        # 搜索
        g.rect(X(P), Y(sy), 356, 32, r=6, fill=FILL, stroke=LINE)
        if searching:
            g.t(X(P + 12), Y(sy + 21), "⌕  报价单", 12, INK)
            g.t(X(P + 344), Y(sy + 21), "6 条", 10, DIM, anchor="end")
        else:
            g.t(X(P + 12), Y(sy + 21), "⌕  搜近 7 天：原句 / 承诺 / 待办 / 决定", 11, FAINT)
        ty = sy + 50
        if not searching:
            g.t(X(P), Y(ty), "最近场景", 11, INK, 600)
            g.t(X(P + 356), Y(ty), "场景 ⇄ 原始片段", 10, FAINT, anchor="end")
            rows = [("口述", "今天 11:08", "周五前把报价单发客户 A", "1 待办", False, False),
                    ("通话", "今天 10:30 – 10:52", "和同事 B 对接口文档交付时间", "● 1 待确认", True, False),
                    ("会议", "今天 09:00 – 09:42", "晨会：本周发布与值班", "1 决定", False, False),
                    ("媒体", "昨天 21:10 – 22:05", "播客 · 仅标题", "", False, True),
                    ("通话", "11/28 14:30 – 15:07", "确认第二档报价单与下周三安装交付", "2 承诺", False, False)][:4]
            ry = ty + 10
            for i, (k, tm, title, tag, conf, grey) in enumerate(rows):
                yy = Y(ry + i * 50)
                if i == 0:
                    g.rect(X(P - 4), yy, 364, 46, r=8, fill=FILL2, stroke="none")
                c1 = FAINT if grey else INK
                xx = X(P + 4) + pill(g, X(P + 4), yy + 6, k, 10, FAINT if grey else INK, fill="#fff", stroke=LINE if grey else INK) + 6
                g.t(xx, yy + 18, tm, 11, c1, 600 if not grey else 400)
                g.t(X(P + 4), yy + 38, "“" + title + "”", 11, FAINT if grey else DIM)
                if tag:
                    if conf:
                        pill(g, X(P + 352) - tw(tag, 10) - 10, yy + 6, tag, 10, AMB, fill=AMBS, stroke=AMB, dash="3 2")
                    else:
                        badge(g, X(P + 352) - tw(tag, 10) - 10, yy + 6, tag)
                if i == 0:
                    g.circle(X(P + 338), yy + 33, 10, fill=ACC, stroke=ACC)
                    g.t(X(P + 339), yy + 37, "▶", 9, "#fff", 700, "middle")
            g.t(X(P), Y(ry + 4 * 50 + 10), "播放中显示 4 行（maxRows 随高度收缩）· 背景噪音 2 段已隐藏", 9, FAINT)
        else:
            g.t(X(P), Y(ty), "结果 6 · 近 7 天", 11, INK, 600)
            g.t(X(P + 356), Y(ty), "在完整窗口查看全部 →", 10, ACC, anchor="end")
            res = [("承诺", "11/28 14:46 · 说话人 2", "报价单修改版下午四点前发出。", False),
                   ("待办", "今天 11:08 · 口述", "周五前把报价单发客户 A", True),
                   ("标题", "11/28 14:30 · 通话", "确认第二档报价单与下周三安装交付", False),
                   ("决定", "11/28 14:32 · 我", "那就按第二档来，报价单麻烦周五前…", False),
                   ("原句", "11/27 16:20 · 说话人 3", "上一版报价单的运输费没写清楚。", False)]
            ry = ty + 10
            for i, (src, meta, body, ap) in enumerate(res):
                yy = Y(ry + i * 56)
                if i == 0:
                    g.rect(X(P - 4), yy, 364, 52, r=8, fill=FILL2, stroke="none")
                xx = X(P + 4) + pill(g, X(P + 4), yy + 6, src, 10, INK if src != "原句" else DIM, fill="#fff", stroke=INK if src != "原句" else LINE) + 6
                g.t(xx, yy + 18, ("≈" if ap else "") + meta, 10, DIM)
                body_h = body.replace("报价单", "【报价单】")
                g.t(X(P + 4), yy + 40, body_h, 12, INK)
        # 迷你播放条
        g.line(X(0), Y(500), X(380), Y(500), LINE)
        g.circle(X(P + 14), Y(528), 12, fill=ACC, stroke=ACC)
        g.t(X(P + 14), Y(532), "❚❚", 9, "#fff", 700, "middle")
        g.t(X(P + 36), Y(524), "今天 11:08:02 · 口述", 10, DIM)
        g.rect(X(P + 36), Y(533), 230, 4, r=2, fill=FILL2, stroke="none")
        g.rect(X(P + 36), Y(533), 60, 4, r=2, fill=ACC, stroke="none")
        g.t(X(P + 300), Y(532), "‹5  5›  1×", 10, DIM)
        return X, Y

    X, Y = panel(30, 80, False)
    callout(g, X(380) + 2, Y(162), 1)
    callout(g, X(380) + 2, Y(250), 2)
    callout(g, X(380) + 2, Y(328), 3)
    callout(g, X(380) + 2, Y(404), 4)
    g.t(30, 664, "默认态", 12, INK, 700)
    X2, Y2 = panel(450, 80, True)
    callout(g, X2(380) + 2, Y2(226), 5)
    g.t(450, 664, "搜索态（承诺条让位给结果，面板总高不变）", 12, INK, 700)

    AX = 880
    notes = [
        (1, "承诺摘要条（vC 唯一新增）", "§5.2-3 的「今日 N 条待办 / 1 条待确认 →」拆成 3 个可点段：我答应 / 对方答应 / ●待确认。每段深链到完整窗，区域 6 落在「承诺·待办」并预选该组首条。无项时整行不占高。"),
        (2, "最近片段 → 最近场景", "类型小标 + L2 短标题（未就绪回退首句）。点击仍是就地播放（不改肌肉记忆）。"),
        (3, "待确认只做标记，不做操作", "琥珀虚线角标提示，确认流在完整窗口完成（宽屏图 C 区）。紧凑面板 0 个确认按钮。"),
        (4, "媒体 / 噪音退居次要", "媒体灰淡、噪音默认折叠成 1 行计数；与筛选条「隐藏噪音与媒体」同一开关。"),
        (5, "搜索命中源标签", "§5.2-4：承诺 / 待办 / 决定 / 标题 / 原句。vC 排序把承诺、待办置前；≈ 前缀 = chunk_approx。选中仍直跳对应时刻。"),
        (0, "场景 ⇄ 原始片段", "右上小字切换，供验收核对（§5.2-1）；关掉语义或 WIN 离线时自动回到原始片段（§5.1-2）。"),
    ]
    yy = 110
    for n, h, body in notes:
        if n:
            callout(g, AX + 9, yy - 4, n)
        else:
            g.circle(AX + 9, yy - 4, 9, fill="#fff", stroke=NOTE)
        g.t(AX + 26, yy, h, 12, INK, 700)
        line_, ly = "", yy + 18
        for ch in body:
            if tw(line_ + ch, 11) > 320:
                g.t(AX + 26, ly, line_, 11, DIM)
                ly += 16
                line_ = ""
            line_ += ch
        g.t(AX + 26, ly, line_, 11, DIM)
        yy = ly + 26

    g.line(30, 690, 1210, 690, "#ddd")
    g.t(30, 716, "被否决的紧凑方案（记录取舍）", 12, INK, 700)
    g.t(30, 738, "✕ 面板内嵌 3 行承诺清单 + ✓/✕ 按钮：违反 §5.2-3「不塞待办管理器」，且 380 宽放不下证据胶囊 + 操作 + 原因三件套。", 11, DIM)
    g.t(30, 758, "✕ 承诺条放在今日两路条之上：会把「今天录了没有」这一状态判断挤到第二屏视线，回听仍以原声为本（§5 开头）。", 11, DIM)
    g.t(30, 778, "✓ 采用：1 行 3 段可点摘要，高度 32px；搜索时让位；无项时不占高。代价：有项时多占 42px，maxRows 可能少 1 行（实装时按 560 上限复核）。", 11, DIM)
    g.t(30, 812, "线稿 · 非视觉稿；颜色仅区分语义（蓝=选中/播放，琥珀=待确认，红圈=标注）。", 10, FAINT)
    g.save("compact.svg")


widescreen()
compact()
