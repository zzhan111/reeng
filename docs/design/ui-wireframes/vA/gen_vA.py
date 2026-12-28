#!/usr/bin/env python3
"""版本 A「克制嵌入」线稿生成器：输出 widescreen.svg / compact.svg。"""
import html, sys, os

OUT = sys.argv[1]

PAPER = "#fbfbf8"
INK = "#2b2b2b"
MID = "#7a7a7a"
FAINT = "#b9b9b9"
FILL = "#efefec"
FILL2 = "#e4e4e0"
ACC = "#14917c"      # 现有主题强调色（青绿）
ACC_SOFT = "#dff1ec"
AMB = "#b7791f"      # 待确认弱标
RED = "#d1453b"      # 标注
FONT = "Noto Sans CJK SC, Noto Sans CJK TC, sans-serif"
MONO = "DejaVu Sans Mono, Noto Sans CJK SC, monospace"


def tw(s, size):
    w = 0
    for ch in s:
        w += 1.0 if ord(ch) > 0x2E80 else 0.6
    return w * size


class Svg:
    def __init__(self, w, h):
        self.w, self.h, self.p = w, h, []

    def add(self, s):
        self.p.append(s)

    def rect(self, x, y, w, h, fill="none", stroke=INK, sw=1, rx=0, dash=None, op=1):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{d} opacity="{op}"/>')

    def line(self, x1, y1, x2, y2, stroke=INK, sw=1, dash=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{stroke}" stroke-width="{sw}"{d}/>')

    def text(self, x, y, s, size=13, fill=INK, w="normal", anchor="start", mono=False, italic=False):
        f = MONO if mono else FONT
        st = ' font-style="italic"' if italic else ""
        self.add(f'<text x="{x}" y="{y}" font-family="{f}" font-size="{size}" fill="{fill}" font-weight="{w}" text-anchor="{anchor}"{st}>{html.escape(s)}</text>')

    def circle(self, cx, cy, r, fill="none", stroke=INK, sw=1):
        self.add(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>')

    def path(self, d, stroke=INK, sw=1, fill="none", dash=None):
        dd = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<path d="{d}" stroke="{stroke}" stroke-width="{sw}" fill="{fill}"{dd}/>')

    def mark(self, n, x, y):
        self.circle(x, y, 10, fill=RED, stroke=RED)
        self.text(x, y + 4.5, str(n), 12, "#fff", "bold", "middle")

    def hatch(self, x, y, w, h, gap=7, col=FAINT):
        self.add(f'<clipPath id="c{len(self.p)}"><rect x="{x}" y="{y}" width="{w}" height="{h}"/></clipPath>')
        cid = f"c{len(self.p)-1}"
        lines = []
        i = -h
        while i < w:
            lines.append(f'<line x1="{x+i}" y1="{y+h}" x2="{x+i+h}" y2="{y}" stroke="{col}" stroke-width="0.8"/>')
            i += gap
        self.add(f'<g clip-path="url(#{cid})">' + "".join(lines) + "</g>")

    def save(self, path):
        with open(path, "w") as f:
            f.write(f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" height="{self.h}" viewBox="0 0 {self.w} {self.h}">\n')
            f.write(f'<rect width="{self.w}" height="{self.h}" fill="{PAPER}"/>\n')
            f.write("\n".join(self.p))
            f.write("\n</svg>\n")


# ---------- 通用小部件 ----------
TYPE_STYLE = {
    "会议": (ACC, ACC_SOFT), "通话": (ACC, ACC_SOFT), "交谈": (ACC, ACC_SOFT), "口述": (ACC, ACC_SOFT),
    "媒体": (MID, FILL), "噪音": (FAINT, FILL), "待定": (AMB, "#fbf1de"), "进行中": (AMB, "#fbf1de"),
}


def badge(s: Svg, x, y, label, size=11):
    col, bg = TYPE_STYLE.get(label, (MID, FILL))
    w = tw(label, size) + 10
    s.rect(x, y, w, size + 6, fill=bg, stroke=col, sw=0.8, rx=3)
    s.text(x + 5, y + size + 1.5, label, size, col, "bold")
    return w


def cap(s: Svg, x, y, t, approx=False, size=11, hot=False):
    """证据胶囊：精确=实线；chunk_approx=虚线+≈。返回宽度。"""
    label = ("≈" + t) if approx else t
    w = tw(label, size) + 14
    s.rect(x, y, w, size + 7, fill=ACC_SOFT if hot else "#fff", stroke=ACC if not approx else MID, sw=1,
           rx=(size + 7) / 2, dash="3,2" if approx else None)
    s.text(x + 7, y + size + 2, "▸" if False else label, size, ACC if not approx else MID, "bold" if hot else "normal", mono=True)
    return w


def confirm_tag(s: Svg, x, y, size=10):
    w = tw("待确认", size) + 14
    s.circle(x + 5, y + size / 2 + 3, 2.5, fill=AMB, stroke=AMB)
    s.text(x + 10, y + size + 2, "待确认", size, AMB)
    return w


def row_actions(s: Svg, xr, y, size=11):
    # 行内轻量操作：✓ 确认 / ✕ 忽略
    s.text(xr, y, "✓ 确认   ✕ 忽略", size, MID, anchor="end")


# =====================================================================
#                              宽屏主界面
# =====================================================================
def widescreen():
    W, H = 2100, 1420
    s = Svg(W, H)
    s.text(40, 42, "版本 A · 克制嵌入 —— 完整时间线主界面（宽屏 ≥1100，线稿 1400×1000 逻辑像素）", 24, INK, "bold")
    s.text(40, 66, "原则：三栏骨架 / 8 个 Tab 焦点区域 / 现有尺寸全部不动；L1 场景与 L2 简报只“嵌进”区域 6（左列表）与区域 7（右详情）。红色编号 = 标注，见底部说明。", 14, MID)

    ox, oy, AW, AH = 40, 90, 1400, 1000
    s.rect(ox, oy, AW, AH, fill="#fff", stroke=INK, sw=1.5, rx=8)

    # ---- 顶栏 44 ----
    s.text(ox + 16, oy + 28, "◉ 回听", 15, INK, "bold")
    s.text(ox + 78, oy + 28, "Screenpipe 录音回溯", 12, MID)
    s.rect(ox + 220, oy + 12, 170, 22, fill=FILL, stroke=FAINT, rx=11)
    s.text(ox + 232, oy + 28, "● WIN 在线 · 同步于 03:36", 11, MID)
    s.rect(ox + 400, oy + 12, 150, 22, fill="#fff", stroke=FAINT, rx=11)
    s.text(ox + 410, oy + 28, "语义 L1/L2 · 已就绪", 11, ACC)
    s.mark(1, ox + 562, oy + 23)
    s.text(ox + AW - 20, oy + 28, "?   ⟳   ✕", 14, MID, anchor="end")
    s.line(ox, oy + 44, ox + AW, oy + 44, FAINT)

    # ---- 筛选条 46 ----
    fy = oy + 44
    s.rect(ox + 12, fy + 8, 300, 30, stroke=FAINT, rx=4)
    s.text(ox + 24, fy + 28, "⌕ 搜索转写、标题、待办、决定、实体", 12, FAINT)
    s.rect(ox + 324, fy + 8, 30, 30, stroke=FAINT, rx=4); s.text(ox + 339, fy + 28, "‹", 14, MID, anchor="middle")
    s.rect(ox + 358, fy + 8, 150, 30, stroke=FAINT, rx=4); s.text(ox + 433, fy + 28, "11月28日 周五", 12, INK, anchor="middle")
    s.rect(ox + 512, fy + 8, 30, 30, stroke=FAINT, rx=4); s.text(ox + 527, fy + 28, "›", 14, MID, anchor="middle")
    x = ox + 556
    for lab, on in (("全部", True), ("麦克风", False), ("系统声", False)):
        w = tw(lab, 12) + 24
        s.rect(x, fy + 8, w, 30, fill=ACC_SOFT if on else "#fff", stroke=FAINT)
        s.text(x + w / 2, fy + 28, lab, 12, ACC if on else INK, anchor="middle")
        x += w
    s.rect(x + 14, fy + 15, 14, 14, stroke=FAINT, rx=2); s.text(x + 34, fy + 28, "只看有转写", 12, INK)
    x2 = x + 130
    s.rect(x2, fy + 15, 14, 14, fill=ACC, stroke=ACC, rx=2); s.text(x2 + 3, fy + 27, "✓", 11, "#fff", "bold")
    s.text(x2 + 20, fy + 28, "隐藏噪音与媒体", 12, INK, "bold")
    s.mark(2, x2 + 128, fy + 23)
    s.line(ox, fy + 46, ox + AW, fy + 46, FAINT)

    # ---- 左侧日历栏 228 ----
    ly = fy + 46
    s.line(ox + 228, ly, ox + 228, oy + AH - 64, FAINT)
    s.text(ox + 14, ly + 26, "2026 年 11 月", 13, INK, "bold"); s.text(ox + 214, ly + 26, "‹  ›", 12, MID, anchor="end")
    days = "一二三四五六日"
    for i, d in enumerate(days):
        s.text(ox + 24 + i * 30, ly + 50, d, 11, MID, anchor="middle")
    n = 27
    for r in range(5):
        for c in range(7):
            v = (n + r * 7 + c - 1) % 30 + 1 if r == 0 and c < 5 else None
            day = r * 7 + c - 4
            if day < 1 or day > 30:
                continue
            col = INK if day <= 28 else FAINT
            if day == 28:
                s.circle(ox + 24 + c * 30, ly + 70 + r * 26 - 4, 11, fill=ACC_SOFT, stroke=ACC)
            s.text(ox + 24 + c * 30, ly + 70 + r * 26, str(day), 11, col, anchor="middle")
    yy = ly + 214
    s.line(ox + 12, yy, ox + 216, yy, FAINT)
    for i, (d, sub) in enumerate((("今天 · 11月28日 周五", "录了 6 小时 12 分"), ("昨天 · 11月27日 周四", "录了 59 分"),
                                   ("11月26日 周三", "录了 6 小时 45 分"), ("11月25日 周二", "录了 2 小时 6 分"))):
        y0 = yy + 10 + i * 48
        if i == 0:
            s.rect(ox + 10, y0 - 4, 208, 44, fill=ACC_SOFT, stroke="none", rx=4)
        s.text(ox + 18, y0 + 14, d, 12, INK, "bold" if i == 0 else "normal")
        s.text(ox + 18, y0 + 32, sub, 11, MID)
        s.rect(ox + 150, y0 + 26, 56, 4, fill=FILL2, stroke="none", rx=2)
        s.rect(ox + 150, y0 + 26, [44, 10, 50, 16][i], 4, fill=ACC if i == 0 else MID, stroke="none", rx=2)
    s.text(ox + 18, yy + 222, "（日历栏完全沿用现状）", 11, FAINT)

    # ---- 主区 ----
    mx = ox + 228 + 14
    mw = AW - 228 - 28
    # 总览条 76
    ty = ly + 8
    s.text(mx, ty + 14, "11月28日 周五 · 录了 6 小时 12 分 · 9 个场景（另 3 段噪音已隐藏）· 11 段原始片段", 12, MID)
    s.mark(3, mx + 590, ty + 9)
    lane_x = mx + 22
    lane_w = mw - 22

    def xo(h):
        return lane_x + lane_w * h / 24.0

    for k, yl in enumerate((ty + 28, ty + 42)):
        s.text(mx, yl + 9, "🎙" if k == 0 else "🔊", 9, MID)
        s.hatch(lane_x, yl, lane_w, 9, 5)
        s.rect(lane_x, yl, lane_w, 9, stroke=FAINT, sw=0.6)
    for a, b, l in ((9.9, 11.4, 0), (12.5, 12.6, 0), (13.05, 13.7, 1), (14.15, 14.8, 0), (14.15, 14.8, 1), (15.0, 15.9, 0), (16.1, 16.4, 1)):
        yl = ty + 28 + 14 * l
        s.rect(xo(a), yl, max(4, xo(b) - xo(a)), 9, fill=FILL2, stroke=MID, sw=0.6, rx=2)
    # 场景顶边线（总览：细刻痕）
    for a, b, col in ((9.9, 11.4, ACC), (12.5, 12.6, ACC), (13.05, 13.7, FAINT), (14.15, 14.8, ACC), (15.0, 15.9, AMB)):
        s.line(xo(a), ty + 24, xo(b), ty + 24, col, 2)
    s.rect(xo(12.2), ty + 22, xo(16.3) - xo(12.2), 34, stroke=ACC, sw=1.5, rx=3)
    for h in range(0, 25, 3):
        s.text(xo(h), ty + 68, f"{h:02d}", 10, FAINT, anchor="middle")

    # 细节轨 168
    dy = ty + 84
    s.text(mx, dy + 16, "12:20 – 16:20", 13, INK, "bold")
    s.text(mx + 110, dy + 16, "拖空白处平移 · Ctrl+滚轮缩放 · 双击从那里播", 11, MID)
    for i, lab in enumerate(("1 时", "4 时", "全天")):
        s.rect(mx + mw - 210 + i * 46, dy + 2, 46, 22, fill=ACC_SOFT if i == 1 else "#fff", stroke=FAINT)
        s.text(mx + mw - 187 + i * 46, dy + 17, lab, 11, ACC if i == 1 else INK, anchor="middle")
    s.rect(mx + mw - 64, dy + 2, 64, 22, stroke=FAINT); s.text(mx + mw - 32, dy + 17, "压缩长空档", 10, INK, anchor="middle")
    t0, t1 = 12 + 20 / 60, 16 + 20 / 60

    def xd(h):
        return lane_x + lane_w * (h - t0) / (t1 - t0)

    for hh in (12.5, 13, 13.5, 14, 14.5, 15, 15.5, 16):
        s.text(xd(hh), dy + 42, f"{int(hh):02d}:{'30' if hh % 1 else '00'}", 10, FAINT, anchor="middle")
        s.line(xd(hh), dy + 48, xd(hh), dy + 160, "#ececec")
    l1y, l2y, lh = dy + 62, dy + 112, 44
    for yl, g in ((l1y, "🎙"), (l2y, "🔊")):
        s.text(mx, yl + 27, g, 10, MID)
        s.hatch(lane_x, yl, lane_w, lh, 9)
        s.rect(lane_x, yl, lane_w, lh, stroke=FAINT, sw=0.6)
    # 物理块（现状不变）
    blocks = [((12.5, 12.6), l1y, "", ""), ((13.05, 13.7), l2y, "13:05 · 36 分", "网课 · 深色主题设计讲解"),
              ((14.17, 14.78), l1y, "14:10 · 37 分", "确认第二档报价单…"), ((14.17, 14.78), l2y, "14:10 · 37 分", "确认第二档报价单…"),
              ((15.0, 15.87), l1y, "15:00 · 52 分", "记得戴好头盔，注…")]
    for (a, b), yl, t1s, t2s in blocks:
        sel = a == 14.17
        s.rect(xd(a), yl + 2, xd(b) - xd(a), lh - 4, fill=ACC_SOFT if sel else FILL, stroke=ACC if sel else MID, sw=1.3 if sel else 0.8, rx=3)
        if t1s:
            s.text(xd(a) + 6, yl + 18, t1s, 11, INK, "bold")
            s.text(xd(a) + 6, yl + 34, t2s, 10, MID)
    # 场景顶边线 3px + 分隔刻痕
    for (a, b), col in (((12.5, 12.6), ACC), ((13.05, 13.7), FAINT), ((14.17, 14.78), ACC), ((15.0, 15.87), AMB)):
        s.rect(xd(a), l1y - 8, xd(b) - xd(a), 3, fill=col, stroke="none", op=0.55)
        s.line(xd(a), l1y - 11, xd(a), l1y - 2, col, 1.2)
        s.line(xd(b), l1y - 11, xd(b), l1y - 2, col, 1.2)
    s.mark(4, xd(13.05) - 14, l1y - 8)
    # 悬停 tooltip
    tx_, ty_ = xd(14.55), dy + 26
    s.rect(tx_, ty_ - 2, 300, 26, fill="#fff", stroke=INK, sw=0.8, rx=4)
    s.text(tx_ + 8, ty_ + 15, "通话 · 确认第二档报价单与下周三安装交付 · 1 待办", 11, INK)
    s.path(f"M {tx_+20} {ty_+24} l 6 8 l 6 -8", stroke=INK, sw=0.8, fill="#fff")
    # 播放头
    s.line(xd(14.33), dy + 50, xd(14.33), dy + 160, ACC, 1.5)
    s.circle(xd(14.33), dy + 50, 4, fill=ACC, stroke=ACC)

    # ---- 下半：列表 + 详情 ----
    by = dy + 176
    s.line(ox + 228, by - 4, ox + AW, by - 4, FAINT)
    bottom = oy + AH - 64
    LX, LW = mx, 360
    RX = LX + LW + 14
    RW = ox + AW - 14 - RX

    # 列表头：场景 / 原始片段 切换
    s.text(LX, by + 20, "场景 · 9", 13, INK, "bold")
    sx = LX + 80
    for i, lab in enumerate(("场景", "原始片段")):
        w = tw(lab, 11) + 18
        s.rect(sx, by + 6, w, 22, fill=ACC_SOFT if i == 0 else "#fff", stroke=ACC if i == 0 else FAINT, rx=0)
        s.text(sx + w / 2, by + 21, lab, 11, ACC if i == 0 else MID, anchor="middle")
        sx += w
    s.mark(5, sx + 14, by + 17)
    s.text(LX + LW, by + 20, "早的在上", 11, MID, anchor="end")

    cy = by + 36

    def card(y, t, dur, lanes, typ, title, micro=None, dot=False, sel=False, dim=False, h=None, sub=None):
        hh = h or (74 if micro else 58)
        s.rect(LX, y, LW, hh, fill=ACC_SOFT if sel else "#fff", stroke=ACC if sel else FAINT, sw=1.2 if sel else 0.8, rx=5,
               op=0.55 if dim else 1)
        if sel:
            s.rect(LX, y + 8, 3, hh - 16, fill=ACC, stroke="none")
        c1 = INK if not dim else FAINT
        s.text(LX + 12, y + 20, lanes, 11, MID if not dim else FAINT)
        s.text(LX + 12 + tw(lanes, 11) + 6, y + 20, t, 12, c1, "bold", mono=True)
        bw = badge(s, LX + LW - 12 - tw(typ, 10) - 10 - tw(dur, 11) - 8, y + 7, typ, 10)
        s.text(LX + LW - 12, y + 20, dur, 11, MID if not dim else FAINT, anchor="end")
        s.text(LX + 12, y + 42, title, 12, INK if not dim else FAINT, "bold" if not dim else "normal")
        if sub:
            s.text(LX + 12 + tw(title, 12) + 8, y + 42, sub, 10, FAINT, italic=True)
        if micro:
            s.text(LX + 12, y + 63, micro, 11, MID)
            if dot:
                s.circle(LX + 12 + tw(micro, 11) + 8, y + 59, 3, fill=AMB, stroke=AMB)
                s.text(LX + 12 + tw(micro, 11) + 15, y + 63, "含待确认", 10, AMB)
        return hh

    cy += card(cy, "10:00 – 11:24", "1 小时 24 分", "🎙🔊", "会议", "测试环境下周一上线准备评审", "2 待办 · 1 决定", dot=True) + 6
    cy += card(cy, "12:30 – 12:30", "8 秒", "🎙", "口述", "周五前把报价单发给客户 A", "1 待办") + 6
    cy += card(cy, "13:05 – 13:41", "36 分", "🔊", "媒体", "网课 · 深色主题设计讲解", None, dim=True, sub="仅标题") + 6
    y_sel = cy
    cy += card(cy, "14:10 – 14:47", "37 分", "🎙🔊", "通话", "确认第二档报价单与下周三安装交付", "1 待办 · 1 决定 · 2 承诺", dot=True, sel=True) + 6
    y_open = cy
    cy += card(cy, "15:00 – 现在", "52 分", "🎙", "进行中", "记得戴好头盔，注意安全。", None, sub="首句回退 · 未封口") + 6
    # 噪音折叠
    s.rect(LX, cy, LW, 26, fill="none", stroke=FAINT, dash="3,3", rx=5)
    s.text(LX + 12, cy + 17, "▸ 背景噪音 3 段 · 已按筛选隐藏（共 14 分）", 11, FAINT)
    s.mark(6, LX + LW - 6, y_sel + 4)
    s.mark(7, LX + LW - 6, y_open + 4)
    s.mark(8, LX - 6, cy + 13)

    # ---- 右侧详情 ----
    s.line(RX - 7, by, RX - 7, bottom, FAINT)
    s.text(RX, by + 20, "14:10 – 14:47 · 确认第二档报价单与下周三安装交付", 14, INK, "bold")
    badge(s, RX + tw("14:10 – 14:47 · 确认第二档报价单与下周三安装交付", 14) + 10, by + 6, "通话", 10)
    s.text(RX, by + 38, "麦克风 + 系统声 · 37 分 · 250 句 · 首句：喂，您好，我想确认一下上周发来的报价单。", 11, MID)
    s.rect(RX + RW - 90, by + 8, 30, 16, fill=ACC, stroke=ACC, rx=8); s.circle(RX + RW - 68, by + 16, 6, fill="#fff", stroke="#fff")
    s.text(RX + RW, by + 21, "跟随播放", 11, MID, anchor="end")
    s.mark(9, RX + RW - 8, by + 40)

    # 场景简报（≤35% 面板高度，内部滚动）
    panel_h = bottom - by
    bh = int(panel_h * 0.35)
    b0 = by + 48
    s.rect(RX, b0, RW, bh, fill="#fcfcfa", stroke=INK, sw=1, rx=5)
    s.text(RX + 12, b0 + 20, "▾ 场景简报", 13, INK, "bold")
    s.text(RX + 96, b0 + 20, "要点 2 · 决定 1 · 承诺 2 · 待办 1 · 未决 1", 11, MID)
    s.text(RX + RW - 12, b0 + 20, "修正类型 · 重抽 · 🔒 本地私密锁    收起 ▴", 11, MID, anchor="end")
    s.mark(10, RX - 10, b0 + 14)
    s.line(RX + 8, b0 + 28, RX + RW - 8, b0 + 28, "#ececec")
    # 参与者
    yy = b0 + 48
    s.text(RX + 12, yy, "参与者", 11, MID)
    px = RX + 64
    for lab, claimed in (("我 · 采购确认方", True), ("说话人 2 · 报价/交付对接人  ✎ 认领", False)):
        w = tw(lab, 11) + 16
        s.rect(px, yy - 13, w, 19, fill=FILL if claimed else "#fff", stroke=MID, rx=9.5, dash=None if claimed else "3,2")
        s.text(px + 8, yy + 1, lab, 11, INK)
        px += w + 8
    # 要点
    yy += 26
    s.text(RX + 12, yy, "要点", 11, MID)
    s.text(RX + 64, yy, "· 确认第二档方案安装费含税、运输费另算（约 200 元）。", 12, INK)
    cx = RX + 64 + tw("· 确认第二档方案安装费含税、运输费另算（约 200 元）。", 12) + 8
    cx += cap(s, cx, yy - 12, "14:10:39") + 4
    cap(s, cx, yy - 12, "14:31:02")
    yy += 22
    s.text(RX + 64, yy, "· 敲定按第二档执行，下周三下午排期安装，并同步寄送颜色样板。", 12, INK)
    cap(s, RX + 64 + tw("· 敲定按第二档执行，下周三下午排期安装，并同步寄送颜色样板。", 12) + 8, yy - 12, "14:31:40", hot=True)
    s.mark(11, RX + 64 + tw("· 敲定按第二档执行，下周三下午排期安装，并同步寄送颜色样板。", 12) + 90, yy - 4)
    yy += 26
    s.text(RX + 12, yy, "决定", 11, MID)
    st = "采用报价单第二档方案，交付安装暂排下周三下午"
    s.text(RX + 64, yy, "◆ " + st, 12, INK)
    cap(s, RX + 64 + tw("◆ " + st, 12) + 8, yy - 12, "14:32:08")
    row_actions(s, RX + RW - 22, yy)
    yy += 26
    s.text(RX + 12, yy, "承诺", 11, MID)
    s.text(RX + 64, yy, "对方答应 → 我：发出修改版报价单到邮箱 · 截止 今天 16:00", 12, INK)
    cap(s, RX + 64 + tw("对方答应 → 我：发出修改版报价单到邮箱 · 截止 今天 16:00", 12) + 8, yy - 12, "14:46:50")
    # 被内部滚动截断的部分
    s.rect(RX + RW - 9, b0 + 32, 4, bh - 40, fill=FILL, stroke="none", rx=2)
    s.rect(RX + RW - 9, b0 + 32, 4, (bh - 40) * 0.55, fill=MID, stroke="none", rx=2)
    s.add(f'<defs><linearGradient id="fade" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fcfcfa" stop-opacity="0"/><stop offset="1" stop-color="#fcfcfa" stop-opacity="1"/></linearGradient></defs>')
    s.rect(RX + 1, b0 + bh - 26, RW - 12, 25, fill="url(#fade)", stroke="none")
    s.text(RX + RW / 2, b0 + bh - 6, "⋯ 内部滚动：我答应 1 · 待办 1 · 未决 1 · 低置信候选 1（全貌见右侧放大图）", 10, MID, anchor="middle")
    s.mark(12, RX + RW + 2, b0 + bh - 10)

    # 逐句转写
    t0y = b0 + bh + 10
    s.line(RX, t0y - 4, RX + RW, t0y - 4, FAINT)
    lines_ = [("14:31:02", "🔊 说话人 2", "运输那边我再确认一次，大概两百左右。", False),
              ("14:31:40", "🔊 说话人 2", "交付时间我这边先按下周三下午排。", True),
              ("14:32:08", "🎙 我", "那就按第二档来，报价单麻烦周五前发我邮箱。", False),
              ("14:32:30", "🎙 我", "好，收到后我再确认一下颜色。", False),
              ("14:32:51", "🔊 说话人 2", "颜色样板也一起寄，周四能到。", False),
              ("≈14:33:00", "🎙 我", "（兼容期：块级近似时间仍沿用 ≈ 前缀）", False)]
    ly2 = t0y + 4
    for tstamp, sp, txt, cur in lines_:
        if ly2 + 42 > bottom:
            break
        if cur:
            s.rect(RX, ly2, RW, 42, fill=ACC_SOFT, stroke="none", rx=3)
            s.rect(RX, ly2 + 4, 3, 34, fill=ACC, stroke="none")
        s.text(RX + 12, ly2 + 16, tstamp, 11, ACC if cur else FAINT, mono=True)
        s.text(RX + 92, ly2 + 16, sp, 11, MID)
        s.text(RX + 12, ly2 + 34, txt, 12, INK, "bold" if cur else "normal")
        ly2 += 44
    s.mark(13, RX + RW - 10, t0y + 4 + 44 + 20)
    s.text(RX + RW - 26, t0y + 4 + 44 + 24, "← 单击胶囊：滚动并高亮此句", 10, RED, anchor="end")

    # ---- 底部播放条 64 ----
    py = oy + AH - 64
    s.line(ox, py, ox + AW, py, FAINT)
    s.text(ox + 16, py + 26, "14:31 · 确认第二档报价单与下周三安装交付", 12, INK, "bold")
    s.text(ox + 16, py + 46, "通话 · 麦克风 + 系统声 · 混播", 11, MID)
    s.circle(ox + 420, py + 32, 16, fill=ACC, stroke=ACC); s.text(ox + 420, py + 37, "❚❚", 11, "#fff", anchor="middle")
    s.text(ox + 380, py + 37, "⟲5", 11, MID, anchor="middle"); s.text(ox + 460, py + 37, "5⟳", 11, MID, anchor="middle")
    s.text(ox + 500, py + 37, "14:31:38", 11, INK, mono=True)
    s.rect(ox + 570, py + 30, 640, 4, fill=FILL2, stroke="none", rx=2)
    s.rect(ox + 570, py + 30, 360, 4, fill=ACC, stroke="none", rx=2)
    s.text(ox + 1220, py + 37, "14:47:00", 11, FAINT, mono=True)
    s.text(ox + AW - 16, py + 37, "1×   🔊  连续", 11, MID, anchor="end")
    s.text(ox + 700, py + 56, "（双击 / 回车证据胶囊 → 从证据句前 2 秒开播：Recall.play(date, max(scene.s, ref.start_ms−2000))）", 10, RED, anchor="middle")
    s.mark(14, ox + 270, py + 22)

    # =================== 右侧放大与插图 ===================
    ax = ox + AW + 40
    aw = W - ax - 30
    s.text(ax, oy + 6, "放大 ① 场景简报「展开全貌」（内部滚动后可见）", 15, INK, "bold")
    z0 = oy + 18
    zh = 400
    s.rect(ax, z0, aw, zh, fill="#fcfcfa", stroke=INK, rx=5)
    y = z0 + 24
    s.text(ax + 12, y, "▾ 场景简报 · 通话", 13, INK, "bold"); s.text(ax + aw - 12, y, "收起 ▴", 11, MID, anchor="end")

    def sect(title, yv):
        s.text(ax + 12, yv, title, 11, MID, "bold")
        s.line(ax + 12 + tw(title, 11) + 6, yv - 4, ax + aw - 12, yv - 4, "#eeeeee")

    y += 26; sect("决定", y)
    y += 22; s.text(ax + 16, y, "◆ 采用第二档方案，安装暂排下周三下午", 12, INK)
    cap(s, ax + aw - 150, y - 12, "14:32:08"); s.text(ax + aw - 12, y, "✓ ✕", 11, MID, anchor="end")
    y += 26; sect("承诺（按方向）", y)
    y += 22; s.text(ax + 16, y, "对方答应", 11, ACC, "bold"); s.text(ax + 76, y, "发出修改版报价单到邮箱", 12, INK)
    y += 18; s.text(ax + 76, y, "截止 今天 16:00 · datetime", 10, MID); cap(s, ax + aw - 150, y - 31, "14:46:50")
    y += 24; s.text(ax + 16, y, "我答应", 11, ACC, "bold"); s.text(ax + 76, y, "收到修改版报价单与样板后确认颜色", 12, INK)
    y += 18; s.text(ax + 76, y, "截止「收到后」· 模糊（fuzzy）", 10, MID); cap(s, ax + aw - 150, y - 31, "14:32:30")
    s.text(ax + aw - 12, y, "✓ 完成 · 📅 改截止日 · ✕", 10, MID, anchor="end")
    y += 26; sect("待办", y)
    y += 22; s.text(ax + 16, y, "☐ 查收修改版报价单并在收到样板后确认颜色", 12, INK)
    y += 18; s.text(ax + 34, y, "我 · 截止 12/04 周五 · ↳ 关联「我答应」不重复计数", 10, MID); cap(s, ax + aw - 150, y - 31, "14:32:30")
    y += 26; sect("未决问题", y)
    y += 22
    s.rect(ax + 10, y - 16, aw - 20, 42, fill="#fffaf0", stroke=AMB, dash="4,3", rx=4)
    confirm_tag(s, ax + 16, y - 12)
    s.text(ax + 70, y, "运输费精确金额待对方再次确认（约 200 元）", 12, "#555")
    y += 18; cap(s, ax + 70, y - 12, "14:31:00", approx=True); s.text(ax + 160, y, "块级近似 → 时间前加 ≈、虚线胶囊", 10, MID)
    s.text(ax + aw - 16, y - 18, "✓ 确认 ✕ 忽略", 10, AMB, anchor="end")
    y += 28
    s.rect(ax + 10, y - 14, aw - 20, 22, fill="none", stroke=FAINT, dash="2,3", rx=4)
    s.text(ax + 18, y + 1, "▸ 低置信候选 1（suppressed，默认折叠，点开才显示）", 11, FAINT)
    y += 30
    s.text(ax + 12, y, "修正类型 · 重抽 · 🔒 本地私密锁", 11, MID)
    s.text(ax + aw - 12, y, "L2 · ok · inkling-2-mini", 10, FAINT, anchor="end")

    # 图例
    g0 = z0 + zh + 40
    s.text(ax, g0, "图例 ② 证据胶囊与置信度三档", 15, INK, "bold")
    s.rect(ax, g0 + 12, aw, 196, fill="#fff", stroke=FAINT, rx=5)
    y = g0 + 40
    w = cap(s, ax + 14, y - 13, "14:32:08"); s.text(ax + 24 + w, y, "精确（ts_precision = exact）：实线胶囊", 11, INK)
    y += 26
    w = cap(s, ax + 14, y - 13, "14:31:00", approx=True); s.text(ax + 24 + w, y, "近似（chunk_approx）：≈ 前缀 + 虚线，同现有 ax", 11, INK)
    y += 26
    w = cap(s, ax + 14, y - 13, "14:31:40", hot=True); s.text(ax + 24 + w, y, "当前选中：单击＝定位高亮；双击/↵＝前 2 秒开播", 11, INK)
    y += 30
    s.line(ax + 14, y - 10, ax + aw - 14, y - 10, "#eeeeee")
    s.text(ax + 14, y + 4, "auto（≥0.75）", 11, INK, "bold"); s.text(ax + 120, y + 4, "正常字重直接展示，无标记", 11, MID)
    y += 24
    confirm_tag(s, ax + 14, y - 10); s.text(ax + 70, y + 4, "confirm（0.45–0.74）", 11, AMB, "bold"); s.text(ax + 210, y + 4, "琥珀淡标+虚框，不进 L3 账本", 11, MID)
    y += 24
    s.text(ax + 14, y + 4, "▸ suppressed（<0.45）", 11, FAINT, "bold"); s.text(ax + 170, y + 4, "折叠在「低置信候选」里", 11, MID)

    # 插图：原始片段态 + 降级
    i0 = g0 + 240
    s.text(ax, i0, "插图 ③ 切到「原始片段」/ 无语义缓存时的回退", 15, INK, "bold")
    s.rect(ax, i0 + 12, aw, 150, fill="#fff", stroke=FAINT, rx=5)
    sx = ax + 14
    for i, lab in enumerate(("场景", "原始片段")):
        ww = tw(lab, 11) + 18
        s.rect(sx, i0 + 24, ww, 22, fill=ACC_SOFT if i == 1 else "#fff", stroke=ACC if i == 1 else FAINT)
        s.text(sx + ww / 2, i0 + 39, lab, 11, ACC if i == 1 else MID, anchor="middle")
        sx += ww
    s.text(sx + 10, i0 + 39, "← 验收核对用；与现状 ItemList 完全一致", 11, MID)
    for k, (t, ti) in enumerate((("🎙🔊 14:10 – 14:47", "喂，您好，我想确认一下上周发来的报价单。"), ("🎙 15:00 – 15:52", "记得戴好头盔，注意安全。"))):
        yy = i0 + 56 + k * 46
        s.rect(ax + 14, yy, aw - 28, 40, fill="#fff", stroke=FAINT, rx=4)
        s.text(ax + 24, yy + 16, t, 11, INK, "bold"); s.text(ax + 24, yy + 33, ti, 11, MID)
    s.text(ax + 14, i0 + 156, "WIN 离线 / open / pending / 模型停用 → 自动落到这一态，不空白不阻塞播放", 10, RED)

    # 插图：中屏/窄屏
    m0 = i0 + 190
    s.text(ax, m0, "插图 ④ 中屏 600–1099 / 窄屏 <600：简报 与 转写 分页", 15, INK, "bold")
    s.rect(ax, m0 + 12, aw, 88, fill="#fff", stroke=FAINT, rx=5)
    sx = ax + 14
    for i, lab in enumerate(("列表", "简报", "转写")):
        ww = 56
        s.rect(sx, m0 + 24, ww, 24, fill=ACC_SOFT if i == 1 else "#fff", stroke=ACC if i == 1 else FAINT)
        s.text(sx + ww / 2, m0 + 40, lab, 11, ACC if i == 1 else MID, anchor="middle")
        sx += ww
    s.text(sx + 10, m0 + 40, "复用现有 list/tx 标签，仅插入「简报」一页", 11, MID)
    s.text(ax + 14, m0 + 72, "仍在区域 7 内部；Tab 骨架不增第 9 区域。点胶囊自动切到「转写」并高亮。", 11, INK)

    # ===== 底部标注说明 =====
    n0 = oy + AH + 40
    s.text(40, n0, "标注说明", 16, INK, "bold")
    notes = [
        "① 顶栏状态胶囊加一段「语义 L1/L2 · 已就绪 / 处理中 / 离线用缓存」，只读提示，不新增入口。",
        "② 筛选条新增唯一开关「隐藏噪音与媒体」（5.2-1），其余筛选原样保留。",
        "③ 统计行从「N 段」改为「N 个场景（另 M 段噪音已隐藏）· K 段原始片段」，场景与物理片段两个数并存。",
        "④ 细节轨：lane 上沿 3px 极淡场景顶边线 + 两端分隔刻痕；不遮挡块状态/双路混播；悬停把首句预览换成「类型 · L2 标题 · 待办数」（5.2-4）。",
        "⑤ 列表头「场景 / 原始片段」分段切换（轻量，验收核对用），落在区域 6 内部，方向键可切。",
        "⑥ 场景卡：顶行 来源图标+时间+类型微徽章+时长；主行 L2 短标题；底行微标「1 待办 · 1 决定 · 2 承诺」有才显示（无则卡片保持 58px）；琥珀点=含待确认。",
        "⑦ open（进行中）场景：徽章「进行中」，标题回退首句，不跑 L2（≥15 分钟且被打开时可出 provisional 草稿）。",
        "⑧ 媒体降灰（只留标题 minimal_media），背景噪音整体折叠成一行虚线条；开关关闭时噪音条展开为灰卡。",
        "⑨ 详情头部 44px 不变：标题换成 L2 标题 + 类型徽章，原首句降到副行，跟随开关原位。",
        "⑩ 可折叠「场景简报」插在头部与逐句转写之间：宽屏默认展开，高度 ≤ 面板 35%，超出内部滚动；▴ 一键收起后只剩 24px 标题行。",
        "⑪ 每条要点/决定/承诺/待办/未决末尾带证据胶囊（1–3 个）；选中胶囊变实底。",
        "⑫ 承诺按方向分「对方答应 / 我答应」；待办关联承诺时标 ↳ 不重复计数；confirm 档琥珀虚框；suppressed 折叠。",
        "⑬ 单击胶囊 → 下方转写滚动并高亮原句（不打断当前播放）。",
        "⑭ 双击 / 回车胶囊 → 从该句前 2 秒开播，复用现有播放条与 2 秒预卷。",
    ]
    colw = (W - 80) / 2
    for i, t in enumerate(notes):
        cx_ = 40 + (i // 7) * colw
        cy_ = n0 + 30 + (i % 7) * 24
        s.text(cx_, cy_, t, 12, INK)
    s.text(40, n0 + 30 + 7 * 24 + 14, "所有新出现的 L2 文本（标题/要点/决定/承诺/待办/未决/参与者名/证据原句/会议标题）在 RECALL_REDACT=1 下与 t/title/sp 一样被脱敏（5.1-4）。示例数据取自 l1-l2-design.md 3.2.3 虚构报价单通话。", 12, MID)
    return s


# =====================================================================
#                              紧凑面板
# =====================================================================
def compact():
    W, H = 1240, 860
    s = Svg(W, H)
    s.text(40, 42, "版本 A · 克制嵌入 —— 紧凑面板（左键，380×560，下图按 1.3× 放大绘制）", 22, INK, "bold")
    s.text(40, 66, "原则：极致克制，不塞待办管理器；「最近片段」→「最近场景」，只多 1 行可选的今日待办提示。", 14, MID)
    S = 1.3
    ox, oy = 40, 96
    s.add(f'<g transform="translate({ox},{oy}) scale({S})">')
    P = Svg(0, 0)  # 收集到 s 里
    P.p = s.p
    P.rect(0, 0, 380, 560, fill="#fff", stroke=INK, sw=1.2, rx=8)
    P.text(14, 26, "◉ 回听", 14, INK, "bold")
    P.rect(190, 12, 116, 20, fill="#fbf1de", stroke=AMB, sw=0.6, rx=10); P.text(198, 26, "演示数据 · normal", 10, AMB)
    P.text(366, 27, "⟳  ↗", 12, MID, anchor="end")
    P.text(14, 46, "● WIN 在线 · 刚刚同步 · 语义已就绪", 10, MID)
    # 今日条
    P.rect(12, 58, 356, 78, fill="#f7f7f4", stroke=FAINT, rx=6)
    P.text(24, 78, "今天 11月28日 周五", 11, INK, "bold"); P.text(356, 78, "录了 6 小时 12 分", 10, MID, anchor="end")
    for k, yl in enumerate((96, 108)):
        P.hatch(24, yl, 332, 7, 4)
        P.rect(24, yl, 332, 7, stroke=FAINT, sw=0.5)

    def cx(h):
        return 24 + 332 * h / 24

    for a, b, l in ((9.9, 11.4, 0), (12.5, 12.6, 0), (13.05, 13.7, 1), (14.15, 14.8, 0), (14.15, 14.8, 1), (15.0, 15.9, 0)):
        P.rect(cx(a), 96 + 12 * l, max(2, cx(b) - cx(a)), 7, fill=FILL2, stroke=MID, sw=0.5)
    for a, b, col in ((9.9, 11.4, ACC), (12.5, 12.6, ACC), (13.05, 13.7, FAINT), (14.15, 14.8, ACC), (15.0, 15.9, AMB)):
        P.line(cx(a), 92, cx(b), 92, col, 2)
    for h in (0, 6, 12, 18, 24):
        P.text(cx(h), 128, f"{h:02d}", 9, FAINT, anchor="middle")
    # 今日待办提示（有才显示）
    P.rect(12, 144, 356, 26, fill=ACC_SOFT, stroke=ACC, sw=0.8, rx=5)
    P.text(22, 161, "☐ 今日 3 条待办", 11, ACC, "bold")
    P.text(120, 161, "/", 11, MID)
    P.circle(134, 157, 2.5, fill=AMB, stroke=AMB)
    P.text(140, 161, "1 条待确认", 11, AMB, "bold")
    P.text(358, 161, "完整回溯 →", 10, ACC, anchor="end")
    # 搜索
    P.rect(12, 178, 356, 30, stroke=FAINT, rx=5); P.text(24, 197, "⌕ 搜索近 7 天", 11, FAINT); P.text(356, 197, "/", 10, FAINT, anchor="end")
    # 最近场景
    P.text(14, 228, "最近场景", 11, INK, "bold"); P.text(366, 228, "已隐藏噪音", 9, FAINT, anchor="end")
    rows = [("今天 14:10", "通话", "确认第二档报价单与下周三安装交付", "37 分", True, False),
            ("今天 13:05", "媒体", "网课 · 深色主题设计讲解", "36 分", False, True),
            ("今天 12:30", "口述", "周五前把报价单发给客户 A", "8 秒", False, False),
            ("今天 10:00", "会议", "测试环境下周一上线准备评审", "1 时 24", False, False)]
    y = 238
    for t, typ, title, d, sel, dim in rows:
        if sel:
            P.rect(12, y, 356, 44, fill=ACC_SOFT, stroke=ACC, sw=0.8, rx=5)
        P.text(22, y + 17, t, 10, MID if not dim else FAINT, mono=True)
        badge(P, 22 + tw(t, 10) + 8, y + 5, typ, 9)
        P.text(358, y + 17, d, 10, MID if not dim else FAINT, anchor="end")
        P.text(22, y + 35, title, 11, INK if not dim else FAINT, "bold" if not dim else "normal")
        y += 48
    # 迷你播放条
    P.rect(12, 436, 356, 78, fill=ACC_SOFT, stroke=ACC, sw=0.6, rx=6)
    P.text(22, 455, "🎙 今天 14:10 · 确认第二档报价单与下周三安…", 11, INK, "bold")
    P.rect(22, 464, 336, 4, fill=FILL2, stroke="none", rx=2); P.rect(22, 464, 150, 4, fill=ACC, stroke="none", rx=2)
    P.text(22, 482, "14:31:38", 10, MID, mono=True); P.text(358, 482, "14:47:00", 10, FAINT, anchor="end", mono=True)
    P.text(22, 504, "⟲5   ❚❚   5⟳   1×", 11, MID); P.text(358, 504, "完整回溯 ↗", 10, ACC, anchor="end")
    P.line(12, 522, 368, 522, FAINT)
    P.text(14, 545, "↑↓ 选择 · ↵ 播放 · O 完整回溯", 10, FAINT)
    P.rect(284, 530, 84, 22, stroke=FAINT, rx=4); P.text(326, 545, "完整回溯 ↗", 10, INK, anchor="middle")
    s.add("</g>")

    def M(n, x, y):
        s.mark(n, ox + x * S, oy + y * S)

    M(1, 380, 46); M(2, 380, 92); M(3, 380, 157); M(4, 380, 228); M(5, 0, 262); M(6, 0, 310); M(7, 380, 470)

    ax = ox + 380 * S + 50
    s.text(ax, oy + 6, "标注", 16, INK, "bold")
    notes = [
        ("①", "状态行末尾追加「语义已就绪 / 处理中 / 离线用缓存」，纯文字，不加按钮。"),
        ("②", "今日两路条上沿加 2px 场景刻痕（青=工作类，灰=媒体，琥珀=进行中），\n与完整窗口细节轨的场景顶边线同一语言。"),
        ("③", "仅当今天存在待办/待确认项时出现这 1 行（5.2-3）。\n点击 → 深链打开完整窗口、选中最近含待办的场景、\n自动展开场景简报并定位到该条。无待办时整行不占高。"),
        ("④", "「最近片段」改名「最近场景」；默认跟随完整窗口的\n「隐藏噪音与媒体」状态，右侧小字提示。"),
        ("⑤", "每行：时间 + 类型小标 + 时长 / L2 短标题（替代首句引号）。\n一眼区分通话与播客。点击行为不变：就地播放。"),
        ("⑥", "媒体行降灰、不显示待办数；L2 未就绪/离线时\n退回现状「“首句”」文字，不留空。"),
        ("⑦", "迷你播放条只把标题换成 L2 标题，其余控件原样。"),
    ]
    y = oy + 36
    for n, t in notes:
        s.text(ax, y, n, 14, RED, "bold")
        for k, ln in enumerate(t.split("\n")):
            s.text(ax + 26, y + k * 20, ln, 13, INK)
        y += 20 * (t.count("\n") + 1) + 16
    y += 6
    s.text(ax, y, "刻意不放进紧凑面板的东西（相对 B/C 的克制点）", 14, INK, "bold")
    for k, ln in enumerate(["× 不显示要点 / 决定 / 承诺正文，不做勾选完成", "× 不显示证据胶囊、不显示置信度三档（全在完整窗口）",
                            "× 不新增场景/原始片段切换（面板只认场景，回退时自动用片段）", "× 搜索结果行沿用现状；命中源标签只在完整窗口出现"]):
        s.text(ax, y + 26 + k * 22, ln, 13, MID)
    s.text(40, H - 20, "尺寸与入口对齐 qml/CompactPanel.qml（380 宽、今日条、搜索近 7 天、迷你播放条、底部快捷键行）；语义部分只占新增 1 行（26px），其余行高不变。", 12, MID)
    return s


if __name__ == "__main__":
    widescreen().save(os.path.join(OUT, "widescreen.svg"))
    compact().save(os.path.join(OUT, "compact.svg"))
    print("ok")
