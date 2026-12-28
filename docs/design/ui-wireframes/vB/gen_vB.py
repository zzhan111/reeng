# 版本 B「场景优先」线稿生成器：输出 widescreen.svg / compact.svg
import sys, os
from xml.sax.saxutils import escape

OUT = sys.argv[1]

FG = "#1d1d1f"; DIM = "#555a60"; FAINT = "#8a8f96"; LINE = "#d3d5d9"; FILL = "#f5f5f6"; FILL2 = "#ececef"
ACC = "#3b6fd8"; ACCS = "#e4ecfb"; HIT = "#e8a317"; WARN = "#d9901a"; OK = "#3f9f6c"; RED = "#d9381e"
FONT = "Noto Sans CJK SC, Noto Sans CJK, sans-serif"


class S:
    def __init__(s, w, h):
        s.w, s.h, s.o = w, h, []

    def add(s, x):
        s.o.append(x)

    def rect(s, x, y, w, h, r=0, fill="none", stroke=LINE, sw=1, dash=None, op=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        o = f' opacity="{op}"' if op else ""
        s.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{d}{o}/>')

    def line(s, x1, y1, x2, y2, c=LINE, sw=1, dash=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        s.add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{c}" stroke-width="{sw}"{d}/>')

    def t(s, x, y, txt, size=13, c=FG, w=400, anchor="start", italic=False):
        st = ' font-style="italic"' if italic else ""
        s.add(f'<text x="{x}" y="{y}" font-family="{FONT}" font-size="{size}" fill="{c}" font-weight="{w}" text-anchor="{anchor}"{st}>{escape(txt)}</text>')

    def tw(s, txt, size=13):
        # 粗估文字宽度：CJK 1em，其他 0.56em
        n = 0
        for ch in txt:
            n += size if ord(ch) > 0x2E80 else size * 0.56
        return n

    def circle(s, x, y, r, fill="none", stroke=LINE, sw=1):
        s.add(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"/>')

    def chip(s, x, y, txt, size=11, c=DIM, stroke=LINE, fill="#fff", h=18, dash=None, bold=400):
        w = s.tw(txt, size) + 12
        s.rect(x, y, w, h, r=h / 2 if h <= 18 else 6, fill=fill, stroke=stroke, dash=dash)
        s.t(x + 6, y + h / 2 + size * 0.36, txt, size, c, bold)
        return w

    def badge(s, x, y, txt, kind="work"):
        # 场景类型微徽章：工作类实心描边，媒体/噪音灰淡
        if kind == "work":
            return s.chip(x, y, txt, 11, FG, FG, "#fff", 17)
        if kind == "open":
            return s.chip(x, y, txt, 11, ACC, ACC, "#fff", 17, dash="3 2")
        return s.chip(x, y, txt, 11, FAINT, LINE, FILL, 17)

    def cap(s, x, y, tm, approx=False, sel=False):
        # 证据胶囊：▸ 时间；≈ 表示 chunk_approx，用虚线框
        txt = ("≈" if approx else "") + tm
        w = s.tw(txt, 11) + 22
        if sel:
            s.rect(x, y, w, 18, 9, ACC, ACC)
            s.add(f'<path d="M{x+7},{y+5} L{x+12},{y+9} L{x+7},{y+13} Z" fill="#fff"/>')
            s.t(x + 15, y + 13, txt, 11, "#fff", 600)
        else:
            s.rect(x, y, w, 18, 9, "#fff", ACC, 1, "3 2" if approx else None)
            s.add(f'<path d="M{x+7},{y+5} L{x+12},{y+9} L{x+7},{y+13} Z" fill="{ACC}"/>')
            s.t(x + 15, y + 13, txt, 11, ACC, 500)
        return w

    def mic(s, x, y, c=DIM):
        s.rect(x + 3, y, 5, 8, 2.5, c, c)
        s.add(f'<path d="M{x+1},{y+5} Q{x+5.5},{y+12} {x+10},{y+5}" fill="none" stroke="{c}" stroke-width="1.2"/>')
        s.line(x + 5.5, y + 10, x + 5.5, y + 12, c, 1.2)

    def sysi(s, x, y, c=DIM):
        s.rect(x, y + 1, 11, 7, 1, "none", c, 1.2)
        s.line(x + 3, y + 11, x + 8, y + 11, c, 1.2)

    def acts(s, x, y, done=False):
        # 行内轻操作 ✓ 确认/完成 · ✕ 忽略
        s.t(x, y, "✓ 完成" if done else "✓ 确认", 11, OK, 500)
        s.t(x + (46 if done else 46), y, "✕", 11, FAINT, 500)

    def callout(s, x, y, n):
        s.circle(x, y, 10, RED, RED)
        s.t(x, y + 4.5, str(n), 12, "#fff", 700, "middle")

    def save(s, path):
        body = "\n".join(s.o)
        with open(path, "w") as f:
            f.write(f'<svg xmlns="http://www.w3.org/2000/svg" width="{s.w}" height="{s.h}" viewBox="0 0 {s.w} {s.h}">\n'
                    f'<rect width="100%" height="100%" fill="#fbfbfc"/>\n{body}\n</svg>\n')


def notes(s, x, y, w, items, title="标注说明"):
    s.t(x, y, title, 15, FG, 700)
    y += 14
    for n, head, lines in items:
        y += 22
        s.callout(x + 10, y - 4, n)
        s.t(x + 28, y, head, 13, FG, 700)
        for ln in lines:
            y += 18
            s.t(x + 28, y, ln, 12, DIM)
    return y


def tiers_legend(s, x, y):
    s.t(x, y, "置信度三档（§3.4）", 13, FG, 700)
    y += 14
    s.rect(x, y, 380, 26, 4, "#fff", LINE)
    s.rect(x, y + 4, 3, 18, 1, FG, FG)
    s.t(x + 12, y + 17, "auto ≥0.75  正常字重直出，可 ✓ / ✕", 12, FG)
    y += 32
    s.rect(x, y, 380, 26, 4, "#fff", WARN, 1, "4 3")
    s.circle(x + 12, y + 13, 3.5, WARN, WARN)
    s.t(x + 22, y + 17, "confirm 0.45–0.74  虚线框 + 「待确认」，不进 L3 账本", 12, FG)
    y += 32
    s.t(x + 4, y + 14, "低置信候选 2 ▸", 12, FAINT)
    s.t(x + 110, y + 14, "suppressed <0.45  默认折叠，点开才显示", 12, DIM)
    y += 46
    s.t(x, y, "证据胶囊（§3.3 / §5.1）", 13, FG, 700)
    y += 10
    w = s.cap(x, y, "14:32")
    s.t(x + w + 8, y + 13, "exact：单击定位原句 · 双击/↵ 从前 2 s 播", 12, DIM)
    y += 26
    w = s.cap(x, y, "14:10", approx=True)
    s.t(x + w + 8, y + 13, "chunk_approx：≈ + 虚线，跳到 30 s 块近似处", 12, DIM)
    y += 26
    w = s.cap(x, y, "14:32", sel=True)
    s.t(x + w + 8, y + 13, "当前选中：转写区对应句同步蓝框高亮", 12, DIM)
    return y + 30


# =====================================================================
# 宽屏（≥1100，三区）
# =====================================================================
def widescreen():
    W, H = 2190, 1210
    s = S(W, H)
    s.t(40, 40, "版本 B「场景优先」· 宽屏（≥1100 三区）· 1600×1040", 20, FG, 700)
    s.t(40, 62, "场景卡为一级对象；原始片段折叠在场景卡内或经「场景 / 原始片段」切换查看。线稿只表达信息架构，不代表最终配色。", 13, DIM)
    ox, oy = 40, 90
    FW, FH = 1600, 1040

    def R(x, y, w, h, **k): s.rect(ox + x, oy + y, w, h, **k)
    def L(x1, y1, x2, y2, **k): s.line(ox + x1, oy + y1, ox + x2, oy + y2, **k)
    def T(x, y, txt, *a, **k): s.t(ox + x, oy + y, txt, *a, **k)
    def C(x, y, n): s.callout(ox + x, oy + y, n)

    R(0, 0, FW, FH, r=10, fill="#fff", stroke="#b9bcc2", sw=1.5)
    # ---- 顶栏 44
    s.rect(ox + 14, oy + 14, 16, 16, 4, FG, FG)
    T(38, 28, "回听", 15, FG, 700); T(76, 28, "Recall · 回到某一刻", 12, DIM)
    s.circle(ox + 230, oy + 23, 4, OK, OK); T(240, 27, "WIN 在线 · 语义缓存 11-28 16:40", 12, DIM)
    T(FW - 14, 27, "?  ⟳  ✕", 13, DIM, anchor="end")
    L(0, 44, FW, 44)
    # ---- 筛选条 46
    R(12, 52, 300, 30, r=6, fill=FILL)
    T(24, 72, "⌕ 搜索原句 / 场景标题 / 待办 / 决定", 12, FAINT)
    R(324, 52, 30, 30, r=6, fill="#fff"); T(339, 72, "‹", 13, DIM, anchor="middle")
    R(356, 52, 150, 30, r=6, fill="#fff"); T(431, 72, "11 月 28 日 周六", 12, FG, anchor="middle")
    R(508, 52, 30, 30, r=6, fill="#fff"); T(523, 72, "›", 13, DIM, anchor="middle")
    x = 552
    for i, lab in enumerate(["全部", "麦克风", "系统声"]):
        w = 70
        R(x, 52, w, 30, r=0 if 0 < i < 2 else 6, fill=ACCS if i == 0 else "#fff", stroke=ACC if i == 0 else LINE)
        T(x + w / 2, 72, lab, 12, ACC if i == 0 else DIM, anchor="middle")
        x += w
    R(x + 16, 59, 16, 16, r=3, fill="#fff", stroke=FAINT); T(x + 38, 72, "仅看有字", 12, DIM)
    x2 = x + 120
    R(x2, 59, 16, 16, r=3, fill=ACC, stroke=ACC); T(x2 + 3, 72, "✓", 11, "#fff", 700)
    T(x2 + 22, 72, "隐藏噪音与媒体", 12, FG, 600)
    C(x2 + 130, 66, 9)
    L(0, 90, FW, 90)
    # ---- 日历栏 228（区域 4）
    L(228, 90, 228, 976)
    T(16, 118, "2026 年 11 月", 13, FG, 700)
    for j, d in enumerate("一二三四五六日"):
        T(24 + j * 29, 144, d, 11, FAINT, anchor="middle")
    day = 1
    for row in range(5):
        for col in range(7):
            if row == 0 and col < 6:
                continue
            if day > 30:
                break
            cx, cy = 24 + col * 29, 168 + row * 28
            if day == 28:
                s.circle(ox + cx, oy + cy - 4, 12, ACC, ACC)
                T(cx, cy, "28", 11, "#fff", 700, anchor="middle")
            else:
                T(cx, cy, str(day), 11, FG if day < 30 else FAINT, anchor="middle")
                if day in (24, 25, 26, 27, 29):
                    s.circle(ox + cx, oy + cy + 6, 1.6, DIM, DIM)
            day += 1
    T(16, 330, "日历区域不变（区域 4）", 11, FAINT)
    T(16, 348, "不新增侧栏，语义内容只进区域 6 / 7", 11, FAINT)

    # ---- 总览 76
    X0 = 242; XW = 1344
    T(X0, 112, "今天 · 7 个场景（2 个低价值已隐藏）· 有声 6 时 12 分", 12, DIM)
    tx0 = X0 + 20; tw = XW - 20
    def hx(hh): return tx0 + tw * hh / 24
    s.mic(ox + X0, oy + 124); s.sysi(ox + X0, oy + 142)
    R(tx0, 124, tw, 12, r=2, fill=FILL, stroke="none"); R(tx0, 142, tw, 12, r=2, fill=FILL, stroke="none")
    for a, b, lane in [(9.03, 9.08, 0), (9.5, 10.7, 0), (9.5, 10.7, 1), (11.25, 11.97, 1), (12.33, 13.08, 0),
                       (14.17, 14.78, 0), (14.17, 14.78, 1), (15.33, 15.52, 0), (16.08, 16.67, 0), (16.08, 16.67, 1)]:
        R(hx(a), 124 + lane * 18, max(2, hx(b) - hx(a)), 12, r=1, fill=DIM if lane == 0 else "#a9adb3", stroke="none")
    R(hx(13), 120, hx(17) - hx(13), 38, r=3, fill="none", stroke=ACC, sw=1.5)
    for hh in range(0, 25, 3):
        T(hx(hh), 172, f"{hh:02d}", 10, FAINT, anchor="middle")

    # ---- 细看 168：13:00–17:00
    T(X0, 200, "细看 13:00 – 17:00", 13, FG, 700)
    T(X0 + 130, 200, "顶边细线 = 场景范围，刻痕 = 场景分隔；悬停提示改为「类型 · 标题 · 待办数」", 11, FAINT)
    for i, lab in enumerate(["1 小时", "4 小时", "全天"]):
        R(FW - 14 - (3 - i) * 62, 186, 60, 24, r=5, fill=ACCS if i == 1 else "#fff", stroke=ACC if i == 1 else LINE)
        T(FW - 14 - (3 - i) * 62 + 30, 202, lab, 11, ACC if i == 1 else DIM, anchor="middle")
    dx0 = X0 + 24; dxw = XW - 24
    def mx(h, m): return dx0 + dxw * ((h - 13) * 60 + m) / 240
    for hh in range(13, 18):
        T(mx(hh, 0), 228, f"{hh}:00", 10, FAINT, anchor="middle")
        L(mx(hh, 0), 232, mx(hh, 0), 330, c="#eceef1")
    # 场景顶边线（3px 极淡）+ 刻痕
    scenes_tl = [((13, 0), (13, 5), FAINT, "噪音"), ((14, 10), (14, 47), ACC, "通话"), ((15, 20), (15, 31), DIM, "交谈"), ((16, 5), (16, 40), ACC, "进行中")]
    for (a, b, c, lab) in scenes_tl:
        R(mx(*a), 240, mx(*b) - mx(*a), 3, r=1, fill=c, stroke="none", op=0.55)
        L(mx(*a), 236, mx(*a), 250, c=c, sw=1.5)
        L(mx(*b), 236, mx(*b), 250, c=c, sw=1.5)
    s.mic(ox + X0 + 2, oy + 258); s.sysi(ox + X0 + 2, oy + 296)
    R(dx0, 254, dxw, 28, r=3, fill=FILL, stroke="none"); R(dx0, 292, dxw, 28, r=3, fill=FILL, stroke="none")
    blocks = [((13, 0), (13, 5), 0, "hatch"), ((14, 10), (14, 29), 0, "s"), ((14, 30), (14, 47), 0, "s"),
              ((14, 10), (14, 29), 1, "s"), ((14, 30), (14, 47), 1, "s"),
              ((15, 20), (15, 31), 0, "s"), ((16, 5), (16, 38), 0, "s"), ((16, 5), (16, 38), 1, "s"), ((16, 38), (16, 40), 0, "pend")]
    for (a, b, lane, k) in blocks:
        yy = 254 + lane * 38
        if k == "s":
            R(mx(*a), yy + 3, mx(*b) - mx(*a) - 2, 22, r=3, fill="#c4c8ce" if lane else "#7c8189", stroke="none")
        elif k == "hatch":
            R(mx(*a), yy + 3, mx(*b) - mx(*a), 22, r=3, fill="#fff", stroke=FAINT, dash="2 2")
        else:
            R(mx(*a), yy + 3, mx(*b) - mx(*a), 22, r=3, fill="#fff", stroke=ACC, dash="3 2")
    # 播放头
    L(mx(14, 32), 236, mx(14, 32), 326, c=ACC, sw=2)
    # 悬停提示
    tx, ty = mx(14, 47) + 12, 256
    R(tx, ty, 300, 46, r=6, fill=FG, stroke=FG)
    T(tx + 10, ty + 18, "通话 · 确认第二档报价单与下周三安装交付", 12, "#fff", 600)
    T(tx + 10, ty + 36, "14:10–14:47 · 2 待办 · 1 决定 · 1 待确认", 11, "#d9dbe0")
    C(mx(14, 10) - 2, 236, 8)
    L(0, 352, FW, 352, c="#eceef1")

    # ---- 列表（区域 6）360 宽
    LX, LW = 242, 360
    # 视图切换
    R(LX, 362, 210, 28, r=6, fill="#fff")
    R(LX, 362, 105, 28, r=6, fill=ACCS, stroke=ACC)
    T(LX + 52, 381, "场景 · 7", 12, ACC, 700, anchor="middle")
    T(LX + 157, 381, "原始片段 · 14", 12, DIM, anchor="middle")
    T(LX + LW, 381, "早→晚 ⇅", 11, DIM, anchor="end")
    C(LX + 222, 376, 1)

    def card(y, s_, e_, badge_txt, kind, title, dur, micro=None, conf_dot=False, segs=None, lanes=("mic", "sys"), sel=False, open_=False, sub=None):
        h = 76 + (len(segs) * 22 + 30 if segs else 0)
        if sel:
            R(LX, y, LW, h, r=8, fill=ACCS, stroke=ACCS)
            R(LX, y + 8, 3, h - 16, r=1.5, fill=ACC, stroke="none")
        else:
            R(LX, y, LW, h, r=8, fill="#fff" if not open_ else "#fff", stroke=ACC if open_ else LINE, dash="4 3" if open_ else None)
        xx = LX + 12
        for ln in lanes:
            (s.mic if ln == "mic" else s.sysi)(ox + xx, oy + y + 10, ACC if sel else DIM)
            xx += 16
        T(xx + 2, y + 21, f"{s_} – {e_}", 13, FG, 700)
        bx = xx + 2 + s.tw(f"{s_} – {e_}", 13) + 8
        s.badge(ox + bx, oy + y + 8, badge_txt, kind)
        T(LX + LW - 12, y + 21, dur, 12, DIM, anchor="end")
        T(LX + 12, y + 44, title, 14, FG if kind != "open" else DIM, 700 if kind != "open" else 400)
        if sub:
            T(LX + 12, y + 44, "", 12)
        if micro:
            T(LX + 12, y + 66, micro, 12, DIM)
            if conf_dot:
                mxw = s.tw(micro, 12)
                s.circle(ox + LX + 12 + mxw + 10, oy + y + 62, 3.5, WARN, WARN)
                T(LX + 12 + mxw + 18, y + 66, "1 待确认", 12, WARN, 600)
        if segs:
            L(LX + 12, y + 78, LX + LW - 12, y + 78, c="#c9d6f3")
            T(LX + 12, y + 96, f"原始片段 · {len(segs)}（次级，点开即按物理片段播放）", 11, FAINT)
            for i, (a, b, d, q) in enumerate(segs):
                yy = y + 104 + i * 22
                T(LX + 16, yy + 13, "▸", 10, FAINT)
                s.mic(ox + LX + 28, oy + yy + 3, FAINT); s.sysi(ox + LX + 42, oy + yy + 3, FAINT)
                T(LX + 60, yy + 14, f"{a}–{b} · {d}", 11, DIM)
                T(LX + 178, yy + 14, q, 11, FAINT)
        return y + h + 6

    y = 398
    y = card(y, "09:02", "09:05", "口述", "work", "提醒：周五前把报价单发客户 A", "3 分", "1 待办", lanes=("mic",))
    y = card(y, "09:30", "10:42", "会议", "work", "产品评审：二期排期与灰度方案", "1 时 12 分", "3 待办 · 2 决定", conf_dot=True)
    # 被隐藏的低价值场景：折成一行
    R(LX, y, LW, 30, r=8, fill=FILL, stroke="none")
    T(LX + 12, y + 20, "已隐藏 2 个低价值场景：网课 43 分 · 背景噪音 45 分  ▸ 显示", 11, FAINT)
    C(LX + LW - 14, y + 15, 10)
    y += 36
    y_sel = y
    y = card(y, "14:10", "14:47", "通话", "work", "确认第二档报价单与下周三安装交付", "37 分", "2 待办 · 1 决定 · 2 承诺", conf_dot=True,
             segs=[("14:10", "14:29", "19 分", "第二档的话安装费…"), ("14:30", "14:47", "17 分", "运输那边我再确认…")], sel=True)
    C(LX - 14, y_sel + 40, 2)
    C(LX - 14, y_sel + 120, 3)
    y = card(y, "15:20", "15:31", "交谈", "work", "工位碰头：样板颜色先定浅灰", "11 分", "1 待办", lanes=("mic",))
    y_open = y
    y = card(y, "16:05", "  …  ", "会议 · 进行中", "open", "那我们先过一下第三季度的投放数据…", "35 分+", "简报待场景封口后生成（静默 ≥5 分）", open_=True)
    C(LX - 14, y_open + 40, 11)

    # ---- 详情（区域 7）
    DX, DW = 614, 972
    R(DX - 6, 356, 1, 612, fill=LINE, stroke="none")
    # 头部 44
    T(DX + 6, 382, "14:10 – 14:47 · 37 分", 13, DIM, 600)
    bw = s.badge(ox + DX + 150, oy + 368, "通话", "work")
    T(DX + 150 + bw + 8, 383, "确认第二档报价单与下周三安装交付", 15, FG, 700)
    T(DX + DW - 90, 382, "16 句 · 2 人", 12, DIM, anchor="end")
    R(DX + DW - 78, 370, 14, 14, r=3, fill=ACC, stroke=ACC); T(DX + DW - 75, 382, "✓", 10, "#fff", 700)
    T(DX + DW - 58, 382, "跟随", 12, DIM)
    L(DX, 404, DX + DW, 404)
    # 场景简报（≤35% 高度）
    BY, BH = 410, 212
    R(DX, BY, DW, BH, r=8, fill=FILL, stroke=LINE)
    T(DX + 12, BY + 22, "▾ 场景简报", 13, FG, 700)
    C(DX + 108, BY + 18, 4)
    T(DX + 132, BY + 22, "参与者", 11, FAINT)
    cx_ = DX + 176
    cx_ += s.chip(ox + cx_, oy + BY + 9, "我", 11, FG, FG, "#fff", 18) + 6
    cx_ += s.chip(ox + cx_, oy + BY + 9, "说话人 2 · 报价对接人  ✎ 认领", 11, DIM, LINE, "#fff", 18, dash="3 2") + 6
    T(DX + DW - 12, BY + 22, "修正类型    重抽    🔒 本地私密锁", 11, FAINT, anchor="end")
    C(DX + DW - 180, BY + 18, 7)
    L(DX + 12, BY + 32, DX + DW - 12, BY + 32, c=LINE)
    # 左栏：要点 + 未决
    lx = DX + 14
    T(lx, BY + 52, "要点", 11, FAINT, 700)
    T(lx, BY + 72, "• 确认第二档方案安装费含税、运输费另算（约 200 元）。", 13, FG)
    w = s.cap(ox + lx + 12, oy + BY + 80, "14:10", approx=True)
    s.cap(ox + lx + 12 + w + 6, oy + BY + 80, "14:31")
    C(lx + 12 + w + 70, BY + 89, 5)
    T(lx, BY + 122, "• 双方敲定按第二档执行，下周三下午排期安装，并同步寄送颜色样板。", 13, FG)
    s.cap(ox + lx + 12, oy + BY + 130, "14:31")
    T(lx, BY + 170, "未决问题", 11, FAINT, 700)
    R(lx, BY + 178, 444, 26, r=5, fill="#fff", stroke=WARN, dash="4 3")
    s.circle(ox + lx + 11, oy + BY + 191, 3.5, WARN, WARN)
    T(lx + 20, BY + 195, "运输费精确金额待对方再确认", 12, FG)
    T(lx + 196, BY + 195, "待确认", 11, WARN, 600)
    s.cap(ox + lx + 244, oy + BY + 182, "14:31")
    s.acts(ox + lx + 330, oy + BY + 195)
    C(lx + 452, BY + 191, 6)
    # 右栏：决定 / 承诺 / 待办
    L(DX + 476, BY + 42, DX + 476, BY + BH - 10, c=LINE)
    rx = DX + 490
    T(rx, BY + 52, "决定", 11, FAINT, 700)
    R(rx, BY + 60, 3, 16, r=1, fill=FG, stroke="none")
    T(rx + 10, BY + 73, "采用第二档方案，安装暂排下周三下午", 13, FG)
    s.cap(ox + rx + 322, oy + BY + 60, "14:32", sel=True)
    s.acts(ox + rx + 396, oy + BY + 73)
    T(rx, BY + 98, "承诺", 11, FAINT, 700)
    R(rx, BY + 106, 3, 16, r=1, fill=FG, stroke="none")
    w = s.chip(ox + rx + 10, oy + BY + 105, "对方答应", 10, DIM, LINE, FILL2, 17)
    T(rx + 16 + w, BY + 119, "发修改版报价单到邮箱 · 今天 16:00", 13, FG)
    s.cap(ox + rx + 322, oy + BY + 106, "14:46")
    s.acts(ox + rx + 396, oy + BY + 119)
    R(rx, BY + 130, 3, 16, r=1, fill=FG, stroke="none")
    w = s.chip(ox + rx + 10, oy + BY + 129, "我答应", 10, ACC, ACC, "#fff", 17)
    T(rx + 16 + w, BY + 143, "收到样板后确认颜色 · 收到后", 13, FG)
    s.cap(ox + rx + 322, oy + BY + 130, "14:32")
    s.acts(ox + rx + 396, oy + BY + 143)
    T(rx, BY + 168, "待办", 11, FAINT, 700)
    R(rx, BY + 175, 13, 13, r=3, fill="#fff", stroke=DIM)
    T(rx + 20, BY + 187, "查收报价单并确认颜色 · 12/04 周五", 13, FG)
    T(rx + 236, BY + 187, "↔承诺", 10, FAINT)
    s.cap(ox + rx + 322, oy + BY + 175, "14:32")
    s.acts(ox + rx + 396, oy + BY + 187, done=True)
    T(rx, BY + 206, "低置信候选 2 ▸", 11, FAINT)
    T(DX + DW - 14, BY + 206, "↕ 简报内滚动 · 收起 ▴", 10, FAINT, anchor="end")
    # 转写
    TY = BY + BH + 8
    lines = [("14:30:52", "sys", "说话人 2", "第二档的话，安装费是含在里面的。", None),
             ("14:31:02", "sys", "说话人 2", "运输那边我再确认一次，大概两百左右。", "要点1 · 未决"),
             ("14:31:20", "mic", "我", "嗯，那颜色呢，有样板吗？", None),
             ("14:31:40", "sys", "说话人 2", "交付时间我这边先按下周三下午排。", "要点2"),
             ("14:32:08", "mic", "我", "那就按第二档来，报价单麻烦周五前发我邮箱。", "决定"),
             ("14:32:30", "mic", "我", "好，收到后我再确认一下颜色。", "承诺 · 待办"),
             ("14:32:51", "sys", "说话人 2", "颜色样板也一起寄，周四能到。", None),
             ("14:33:15", "sys", "说话人 2", "那合同版本我也一起更新掉。", None),
             ("14:33:40", "mic", "我", "行，你先发我看看。", None),
             ("14:34:02", "sys", "说话人 2", "好的，没别的我就先挂了。", None),
             ("14:34:10", "mic", "我", "嗯，好。", None)]
    for i, (tm, ln, sp, txt, tag) in enumerate(lines):
        yy = TY + i * 30
        hl = tm == "14:32:08"
        if hl:
            R(DX, yy, DW, 28, r=5, fill=ACCS, stroke=ACC, sw=1.5)
        (s.mic if ln == "mic" else s.sysi)(ox + DX + 10, oy + yy + 9, ACC if hl else FAINT)
        T(DX + 30, yy + 19, tm, 12, ACC if hl else FAINT)
        T(DX + 96, yy + 19, sp, 12, DIM)
        T(DX + 160, yy + 19, txt, 13, FG)
        if tag:
            s.chip(ox + DX + DW - 12 - s.tw("↖ " + tag, 10) - 12, oy + yy + 6, "↖ " + tag, 10, ACC if hl else FAINT, "#c9d6f3" if not hl else ACC, "#fff", 16)
    C(DX + DW + 0, TY + 4 * 30 + 14, 5)

    # ---- 播放条 64
    L(0, 976, FW, 976)
    s.circle(ox + 40, oy + 1008, 16, ACC, ACC)
    s.add(f'<rect x="{ox+34}" y="{oy+1000}" width="4" height="16" fill="#fff"/><rect x="{ox+42}" y="{oy+1000}" width="4" height="16" fill="#fff"/>')
    T(70, 1002, "通话 · 确认第二档报价单与下周三安装交付", 12, FG, 600)
    T(70, 1022, "14:32:06 / 14:47:00 · 两路混播", 11, DIM)
    R(380, 1005, 1000, 6, r=3, fill=LINE, stroke="none")
    R(380, 1005, 590, 6, r=3, fill=ACC, stroke="none")
    for m in (0.06, 0.58, 0.6, 0.97):
        L(380 + 1000 * m, 999, 380 + 1000 * m, 1017, c=WARN, sw=1.5)
    T(1400, 1012, "◆ 证据点", 11, WARN)
    T(FW - 20, 1012, "1.0×   −10s  +10s", 12, DIM, anchor="end")

    # ---- 右侧说明栏
    NX = ox + FW + 40
    yy = notes(s, NX, 110, 470, [
        (1, "场景 / 原始片段 切换（§5.2-1）", ["列表顶部分段开关，默认「场景」；「原始片段」即现有", "58px 物理卡（下方插图），供验收核对。切换不改选中时刻。"]),
        (2, "场景卡 = 一级对象（§5.2-1）", ["顶行：来源图标 + 起止 + 类型微徽章 + 时长；", "主行：L2 语义短标题（未就绪回退首句）；", "底行：「2 待办 · 1 决定」，含 confirm 项加橙点。"]),
        (3, "原始片段退居次级", ["仅在选中场景卡内展开 run/item 子行；点子行按", "物理片段播放（plan_mix 不变，§0 原则 1）。"]),
        (4, "可折叠场景简报（§5.2-2）", ["宽屏默认展开，高度 ≤ 详情区 35%，超出内部滚动；", "宽屏拆左右两栏（要点·未决 | 决定·承诺·待办）。", "参与者胶囊，未命名可就地「认领」。"]),
        (5, "证据胶囊跳播（§3.3 / §5.1）", ["单击：转写区滚到原句并蓝框高亮；双击/↵：从", "max(scene.s, start−2s) 播放；原句右侧反向标注", "它支撑的条目（↖ 决定）。"]),
        (6, "置信度三档（§3.4）", ["auto 直出；confirm 虚线框 + 待确认（橙）；", "suppressed 折进「低置信候选 N ▸」。"]),
        (7, "低存在感操作条（§5.2-2 / §3.4-4）", ["修正类型 / 重抽 / 本地私密锁；无弹窗。"]),
        (8, "时间线场景顶边（§5.2-4）", ["3px 极淡顶边 + 分隔刻痕，不遮挡块状态；", "悬停提示换成「类型 · L2 标题 · 待办数」。"]),
        (9, "隐藏噪音与媒体（§5.2-1）", ["筛选条一键开关；B 中默认开启（场景优先取舍）。"]),
        (10, "被隐藏场景折成 1 行", ["保留可发现性，点「显示」临时展开为灰淡细卡。"]),
        (11, "open 场景无缝降级（§2.5-4 / §5.1-2）", ["虚线蓝框 + 首句标题，不出空白；封口后才出简报。"]),
    ])
    yy = tiers_legend(s, NX, yy + 30)
    # 插图：切到「原始片段」时
    yy += 16
    s.t(NX, yy, "插图：切到「原始片段」= 现状物理卡（58px）", 13, FG, 700)
    yy += 10
    for i, (a, b, d, q) in enumerate([("14:10", "14:29", "19 分", "第二档的话，安装费是含在里面的…"), ("14:30", "14:47", "17 分", "运输那边我再确认一次，大概两百…")]):
        y0 = yy + i * 64
        s.rect(NX, y0, 360, 58, 8, ACCS if i == 0 else "#fff", ACCS if i == 0 else LINE)
        s.mic(NX + 12, y0 + 10); s.sysi(NX + 28, y0 + 10)
        s.t(NX + 46, y0 + 21, f"{a} – {b}", 13, FG, 700)
        s.t(NX + 348, y0 + 21, d, 12, DIM, anchor="end")
        s.t(NX + 12, y0 + 46, q, 12, DIM)
    yy += 132
    s.t(NX, yy, "无场景徽章 / 无语义标题；选中态在两视图间按时刻互相映射。", 11, FAINT)
    s.save(os.path.join(OUT, "widescreen.svg"))


# =====================================================================
# 紧凑：紧凑面板 380×560 + 窄屏（<600）列表页 / 详情-简报页
# =====================================================================
def compact():
    W, H = 1920, 1060
    s = S(W, H)
    s.t(40, 40, "版本 B「场景优先」· 紧凑面板 380×560 与窄屏（<600）", 20, FG, 700)
    s.t(40, 62, "紧凑面板极致克制：只把「最近片段」升为「最近场景」+ 1 行待办提示；窄屏沿用单页切换，详情内「简报 / 转写」两标签。", 13, DIM)

    # ---------- 紧凑面板
    ox, oy = 40, 100
    s.t(ox, oy - 12, "A · 紧凑面板（CompactPanel）", 13, DIM, 700)
    s.rect(ox, oy, 380, 560, 12, "#fff", "#b9bcc2", 1.5)
    px = ox + 14; pw = 352
    s.rect(px, oy + 14, 16, 16, 4, FG, FG)
    s.t(px + 24, oy + 28, "回听", 14, FG, 700)
    s.circle(px + 72, oy + 23, 3.5, RED, RED); s.t(px + 80, oy + 27, "录制中", 11, DIM)
    s.t(px + pw, oy + 27, "完整窗口 ↗", 11, ACC, anchor="end")
    y = oy + 42
    s.rect(px, y, pw, 76, 8, FILL, "none")
    s.t(px + 12, y + 20, "今天 · 有声 6 时 12 分", 11, DIM)
    s.mic(px + 12, y + 30); s.sysi(px + 12, y + 50)
    s.rect(px + 30, y + 32, pw - 42, 8, 2, "#fff", "none"); s.rect(px + 30, y + 52, pw - 42, 8, 2, "#fff", "none")
    for a, b, l in [(0.37, 0.45, 0), (0.39, 0.45, 1), (0.59, 0.62, 0), (0.59, 0.62, 1), (0.64, 0.66, 0), (0.67, 0.7, 0), (0.67, 0.7, 1)]:
        s.rect(px + 30 + (pw - 42) * a, y + 32 + l * 20, (pw - 42) * (b - a), 8, 1, DIM if l == 0 else "#a9adb3", "none")
    y += 86
    s.rect(px, y, pw, 30, 6, FILL, "none"); s.t(px + 10, y + 20, "⌕ 搜索近 7 天（原句 / 场景标题 / 待办）", 12, FAINT)
    y += 40
    # 待办提示：仅今天有待办/待确认时出现
    s.rect(px, y, pw, 28, 6, "#fff", ACC)
    s.t(px + 10, y + 19, "今日 3 条待办 · ", 12, FG, 600)
    s.circle(px + 118, y + 15, 3.5, WARN, WARN)
    s.t(px + 126, y + 19, "1 条待确认", 12, WARN, 600)
    s.t(px + pw - 10, y + 19, "打开并定位 →", 11, ACC, anchor="end")
    s.callout(ox + 380 + 16, y + 14, 12)
    y += 38
    s.t(px, y + 12, "最近场景", 11, FAINT, 700)
    s.t(px + pw, y + 12, "噪音与媒体已隐藏", 10, FAINT, anchor="end")
    y += 20
    rows = [("16:05", "会议 · 进行中", "open", "那我们先过一下第三季度的投放数据…", True),
            ("15:20", "交谈", "work", "工位碰头：样板颜色先定浅灰", False),
            ("14:10", "通话", "work", "确认第二档报价单与下周三安装交付", False),
            ("09:30", "会议", "work", "产品评审：二期排期与灰度方案", False),
            ("09:02", "口述", "work", "提醒：周五前把报价单发客户 A", False)]
    for i, (tm, bd, k, ttl, rec) in enumerate(rows):
        yy = y + i * 46
        if i == 2:
            s.rect(px - 4, yy, pw + 8, 42, 6, ACCS, "none")
        s.t(px + 4, yy + 18, tm, 12, DIM, 600)
        s.badge(px + 46, yy + 5, bd, k)
        s.t(px + 4, yy + 36, ttl, 12, FG if k != "open" else DIM, 500 if k != "open" else 400)
        s.t(px + pw - 4, yy + 18, "▶", 11, ACC if i == 2 else FAINT, anchor="end")
    s.callout(ox + 380 + 16, y + 22, 13)
    y += 5 * 46 + 4
    s.rect(px, oy + 560 - 14 - 84, pw, 84, 10, ACCS, ACC)
    s.t(px + 12, oy + 560 - 14 - 84 + 22, "今天 14:32 · 通话 · 确认第二档报价单…", 12, FG, 600)
    s.rect(px + 12, oy + 560 - 14 - 84 + 34, pw - 24, 4, 2, LINE, "none")
    s.rect(px + 12, oy + 560 - 14 - 84 + 34, (pw - 24) * 0.59, 4, 2, ACC, "none")
    s.t(px + 12, oy + 560 - 14 - 84 + 62, "⏸   14:32:06 / 14:47:00", 12, DIM)
    s.t(px + pw - 12, oy + 560 - 14 - 84 + 62, "1.0×", 12, DIM, anchor="end")

    # ---------- 窄屏 · 列表页
    def narrow_frame(ox, oy, title):
        s.t(ox, oy - 12, title, 13, DIM, 700)
        s.rect(ox, oy, 440, 880, 10, "#fff", "#b9bcc2", 1.5)
        s.rect(ox + 14, oy + 14, 16, 16, 4, FG, FG)
        s.t(ox + 38, oy + 28, "回听", 15, FG, 700)
        s.t(ox + 426, oy + 27, "?  ✕", 13, DIM, anchor="end")
        s.line(ox, oy + 44, ox + 440, oy + 44)

    ox, oy = 470, 100
    narrow_frame(ox, oy, "B · 窄屏 · 列表页")
    s.rect(ox + 12, oy + 52, 330, 30, 6, FILL, "none"); s.t(ox + 22, oy + 72, "⌕ 搜索", 12, FAINT)
    s.rect(ox + 350, oy + 52, 78, 30, 6, "#fff"); s.t(ox + 389, oy + 72, "筛选 · 1", 12, DIM, anchor="middle")
    s.rect(ox + 12, oy + 92, 30, 30, 6, "#fff"); s.t(ox + 27, oy + 112, "‹", 13, DIM, anchor="middle")
    s.rect(ox + 46, oy + 92, 316, 30, 6, "#fff"); s.t(ox + 204, oy + 112, "11 月 28 日 周六", 12, FG, anchor="middle")
    s.rect(ox + 366, oy + 92, 30, 30, 6, "#fff"); s.t(ox + 381, oy + 112, "›", 13, DIM, anchor="middle")
    s.line(ox, oy + 130, ox + 440, oy + 130)
    # 总览
    s.t(ox + 12, oy + 150, "今天 · 7 场景 · 有声 6 时 12 分", 11, DIM)
    s.rect(ox + 12, oy + 158, 416, 10, 2, FILL, "none"); s.rect(ox + 12, oy + 172, 416, 10, 2, FILL, "none")
    for a, b, l in [(0.37, 0.45, 0), (0.39, 0.45, 1), (0.59, 0.62, 0), (0.59, 0.62, 1), (0.64, 0.66, 0), (0.67, 0.7, 0), (0.67, 0.7, 1)]:
        s.rect(ox + 12 + 416 * a, oy + 158 + l * 14, 416 * (b - a), 10, 1, DIM if l == 0 else "#a9adb3", "none")
    # 切换
    y = oy + 196
    s.rect(ox + 12, y, 220, 28, 6, "#fff"); s.rect(ox + 12, y, 110, 28, 6, ACCS, ACC)
    s.t(ox + 67, y + 19, "场景 · 7", 12, ACC, 700, "middle"); s.t(ox + 177, y + 19, "原始片段 · 14", 12, DIM, anchor="middle")
    s.callout(ox + 246, y + 14, 1)
    y += 38

    def ncard(y, tm, bd, k, ttl, dur, micro, dot=False, lanes=("mic", "sys"), sel=False):
        h = 70
        if sel:
            s.rect(ox + 12, y, 416, h, 8, ACCS, ACCS)
            s.rect(ox + 12, y + 8, 3, h - 16, 1.5, ACC, "none")
        else:
            s.rect(ox + 12, y, 416, h, 8, "#fff", ACC if k == "open" else LINE, 1, "4 3" if k == "open" else None)
        xx = ox + 24
        for ln in lanes:
            (s.mic if ln == "mic" else s.sysi)(xx, y + 10, ACC if sel else DIM); xx += 16
        s.t(xx + 2, y + 21, tm, 13, FG, 700)
        s.badge(xx + 2 + s.tw(tm, 13) + 8, y + 8, bd, k)
        s.t(ox + 416, y + 21, dur, 12, DIM, anchor="end")
        s.t(ox + 24, y + 42, ttl, 13, FG if k != "open" else DIM, 700 if k != "open" else 400)
        s.t(ox + 24, y + 61, micro, 11, DIM)
        if dot:
            w = s.tw(micro, 11)
            s.circle(ox + 24 + w + 9, y + 57, 3.5, WARN, WARN)
        return y + h + 6

    y = ncard(y, "09:02–09:05", "口述", "work", "提醒：周五前把报价单发客户 A", "3 分", "1 待办", lanes=("mic",))
    y = ncard(y, "09:30–10:42", "会议", "work", "产品评审：二期排期与灰度方案", "1 时 12 分", "3 待办 · 2 决定", True)
    s.rect(ox + 12, y, 416, 28, 8, FILL, "none")
    s.t(ox + 24, y + 19, "已隐藏 2 个低价值场景（网课 · 噪音）▸", 11, FAINT)
    y += 34
    y = ncard(y, "14:10–14:47", "通话", "work", "确认第二档报价单与下周三安装交付", "37 分", "2 待办 · 1 决定 · 2 承诺", True, sel=True)
    y = ncard(y, "15:20–15:31", "交谈", "work", "工位碰头：样板颜色先定浅灰", "11 分", "1 待办", lanes=("mic",))
    y = ncard(y, "16:05– …", "会议 · 进行中", "open", "那我们先过一下第三季度的投放数据…", "35 分+", "简报待封口后生成")
    s.t(ox + 220, y + 20, "窄屏下卡内不展开原始片段子行，", 11, FAINT, anchor="middle")
    s.t(ox + 220, y + 38, "需核对时用顶部「原始片段」切换。", 11, FAINT, anchor="middle")
    s.line(ox, oy + 816, ox + 440, oy + 816)
    s.circle(ox + 36, oy + 848, 15, ACC, ACC)
    s.t(ox + 60, oy + 844, "14:32:06 · 通话 · 确认第二档…", 12, FG, 600)
    s.rect(ox + 60, oy + 856, 360, 4, 2, LINE, "none"); s.rect(ox + 60, oy + 856, 212, 4, 2, ACC, "none")

    # ---------- 窄屏 · 详情页（简报标签）
    ox, oy = 950, 100
    narrow_frame(ox, oy, "C · 窄屏 · 详情页（简报 / 转写 两标签）")
    s.t(ox + 14, oy + 68, "‹ 场景", 12, ACC)
    s.t(ox + 14, oy + 92, "14:10 – 14:47 · 37 分", 12, DIM, 600)
    s.badge(ox + 160, oy + 79, "通话", "work")
    s.t(ox + 14, oy + 116, "确认第二档报价单与下周三安装交付", 15, FG, 700)
    y = oy + 130
    s.rect(ox + 14, y, 200, 30, 6, "#fff"); s.rect(ox + 14, y, 100, 30, 6, ACCS, ACC)
    s.t(ox + 64, y + 20, "简报", 12, ACC, 700, "middle"); s.t(ox + 164, y + 20, "转写 · 16", 12, DIM, anchor="middle")
    s.callout(ox + 228, y + 15, 4)
    y += 46
    s.t(ox + 14, y, "参与者", 11, FAINT)
    cx_ = ox + 60
    cx_ += s.chip(cx_, y - 13, "我", 11, FG, FG, "#fff", 18) + 6
    s.chip(cx_, y - 13, "说话人 2  ✎ 认领", 11, DIM, LINE, "#fff", 18, dash="3 2")
    y += 26
    s.t(ox + 14, y, "要点", 11, FAINT, 700)
    y += 20
    s.t(ox + 14, y, "• 确认第二档安装费含税、运输费另算（约 200 元）。", 13, FG)
    w = s.cap(ox + 26, y + 8, "14:10", approx=True); s.cap(ox + 26 + w + 6, y + 8, "14:31")
    s.callout(ox + 26 + w + 74, y + 17, 5)
    y += 46
    s.t(ox + 14, y, "• 敲定按第二档执行，下周三下午安装，同寄颜色样板。", 13, FG)
    s.cap(ox + 26, y + 8, "14:31")
    y += 48
    s.t(ox + 14, y, "决定", 11, FAINT, 700)
    y += 8
    s.rect(ox + 14, y, 3, 16, 1, FG, "none")
    s.t(ox + 24, y + 13, "采用第二档方案，安装暂排下周三下午", 13, FG)
    y += 22
    s.cap(ox + 24, y, "14:32", sel=True); s.acts(ox + 330, y + 13)
    y += 36
    s.t(ox + 14, y, "承诺", 11, FAINT, 700)
    y += 8
    s.rect(ox + 14, y, 3, 16, 1, FG, "none")
    w = s.chip(ox + 24, y - 1, "对方答应", 10, DIM, LINE, FILL2, 17)
    s.t(ox + 30 + w, y + 13, "发修改版报价单 · 今天 16:00", 13, FG)
    y += 22
    s.cap(ox + 24, y, "14:46"); s.acts(ox + 330, y + 13)
    y += 30
    s.rect(ox + 14, y, 3, 16, 1, FG, "none")
    w = s.chip(ox + 24, y - 1, "我答应", 10, ACC, ACC, "#fff", 17)
    s.t(ox + 30 + w, y + 13, "收到样板后确认颜色 · 收到后", 13, FG)
    y += 22
    s.cap(ox + 24, y, "14:32"); s.acts(ox + 330, y + 13)
    y += 36
    s.t(ox + 14, y, "待办", 11, FAINT, 700)
    y += 8
    s.rect(ox + 14, y + 1, 13, 13, 3, "#fff", DIM)
    s.t(ox + 34, y + 13, "查收报价单并确认颜色 · 12/04 周五", 13, FG)
    s.t(ox + 290, y + 13, "↔承诺", 10, FAINT)
    y += 22
    s.cap(ox + 34, y, "14:32"); s.acts(ox + 330, y + 13, done=True)
    y += 36
    s.t(ox + 14, y, "未决问题", 11, FAINT, 700)
    y += 8
    s.rect(ox + 14, y, 412, 50, 5, "#fff", WARN, 1, "4 3")
    s.circle(ox + 25, y + 15, 3.5, WARN, WARN)
    s.t(ox + 34, y + 19, "运输费精确金额待对方再确认", 13, FG)
    s.t(ox + 230, y + 19, "待确认", 11, WARN, 600)
    s.cap(ox + 34, y + 27, "14:31"); s.acts(ox + 330, y + 40)
    s.callout(ox + 436, y + 25, 6)
    y += 64
    # 展开后的低置信候选
    s.t(ox + 14, y, "低置信候选 2 ▾（已展开）", 11, FAINT, 600)
    y += 8
    for txt, tm in [("可能：合同版本需同步更新", "14:33"), ("可能：周四样板到货后再约安装", "≈14:20")]:
        s.t(ox + 24, y + 14, "· " + txt, 12, FAINT)
        s.t(ox + 300, y + 14, tm, 11, FAINT)
        s.t(ox + 350, y + 14, "↑ 提升  ✕", 11, FAINT)
        y += 22
    y += 12
    s.line(ox + 14, y, ox + 426, y)
    s.t(ox + 14, y + 22, "修正类型   重抽   🔒 本地私密锁", 11, FAINT)
    s.callout(ox + 250, y + 18, 7)
    s.line(ox, oy + 816, ox + 440, oy + 816)
    s.circle(ox + 36, oy + 848, 15, ACC, ACC)
    s.t(ox + 60, oy + 844, "14:32:06 · 通话 · 确认第二档…", 12, FG, 600)
    s.rect(ox + 60, oy + 856, 360, 4, 2, LINE, "none"); s.rect(ox + 60, oy + 856, 212, 4, 2, ACC, "none")

    # ---------- 说明
    NX = 1430
    yy = notes(s, NX, 110, 460, [
        (12, "1 行待办提示（§5.2-3）", ["仅当今天有待办/待确认才出现；点击深链", "打开完整窗口并定位到该场景简报。"]),
        (13, "最近场景（§5.2-3）", ["「最近片段」升为「最近场景」：类型小标 +", "L2 短标题；点行仍就地播放。不放待办管理器。"]),
        (1, "场景 / 原始片段 切换", ["窄屏也保留同一分段开关；卡内不展开子行。"]),
        (4, "简报 / 转写 两标签（§5.2-2）", ["中屏、窄屏复用现有标签思路；默认「简报」，", "无语义缓存时自动只剩「转写」。"]),
        (5, "证据胶囊 ≈", ["点胶囊 → 切到「转写」并高亮原句；", "双击/↵ 从前 2 s 播放。≈ = chunk_approx。"]),
        (6, "confirm 档", ["虚线橙框 + 待确认；✓ 确认后转为 auto 样式。"]),
        (7, "操作条", ["置于简报底部，低存在感文字按钮。"]),
    ])
    tiers_legend(s, NX, yy + 30)
    s.save(os.path.join(OUT, "compact.svg"))


widescreen()
compact()
