"""people_sync.py — build a local people directory from DingTalk screen captures (no LLM).

DingTalk shows colleagues as 「花名（真名）」 and their profile card as
「真名(公司-…-部门 | 岗位)」. Both are already in `l0_screen_spans` OCR / UIA text. This module
extracts identities only — never message bodies — into two tables:

- `person_mentions`: one row per (span, kind, raw names); points back to the span by span_id.
- `person_directory`: one row per person, rebuilt from all mentions when something in them changed.
  It folds OCR variants (玉熙凤 → 王熙凤, 竹景 → 竹影) into the dominant spelling.

v1 only reads three formats: nickname pairs 「花名（真名）」, the reverse 「（花名）真名」, and
profile cards. The reverse form counts only when the real name is already known.

Sync is incremental on `l0_screen_spans.updated_at_ms` (setting `people_sync_watermark_ms`).
Re-processing a span replaces its mentions, so the overlap at the watermark is harmless.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import random
import re
import sqlite3
import time
from collections import Counter, defaultdict
from typing import Any

import reeng_fts as rfts

from . import schema as sem_schema

try:  # optional: pinyin is only a matching aid for the claim rules; the directory works without it
    from pypinyin import lazy_pinyin as _lazy_pinyin  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - depends on the environment
    _lazy_pinyin = None

WATERMARK_KEY = 'people_sync_watermark_ms'
CURSOR_KEY = 'people_sync_cursor'  # (updated_at_ms, span_id) to resume from while a backlog is not caught up
INPUTS_KEY = 'people_directory_inputs'  # what the stored directory was built from, see `_directory_inputs`
DIRECTORY_VERSION = 1  # raise it when the rules below change, so that the stored directory is rebuilt
DINGTALK_APPS = ('DingTalk.exe', 'DingTalkDoc.exe', 'DingTalk', '钉钉')
MAX_SPANS_PER_SYNC = 5000
OVERLAP_MS = 10 * 60 * 1000  # re-read the last minutes: a span stamped before the watermark may commit after it
FOLD_MAX_RATIO = 0.3  # an OCR variant is folded only when it is this rare next to the dominant spelling
FOLD_ALWAYS_RATIO = 0.05  # one character off and this rare: an OCR misread even without a shared nickname
MIN_PAIR_COUNT = 2  # a nickname-pair person without a profile card needs this many sightings
# One sighting = one name in one 10-minute window. Counting spans instead lets a single screen that was
# captured eight times in a row (and misread the same way each time) outvote two real sightings.
SIGHTING_WINDOW_MS = 10 * 60 * 1000
OVERRIDE_KINDS = ('spelling', 'nickname_owner', 'link', 'status')

_CJK = '\u4e00-\u9fff'
_OPEN, _CLOSE = '（(', '）)'
# 「花名（真名）」: the whole CJK run before the bracket is captured; its tail is the nickname
_PAIR_RE = re.compile(rf'([{_CJK}]{{1,12}})[{_OPEN}]\s*([{_CJK}]{{2,4}})\s*[{_CLOSE}]')
# 「（花名）真名」: the CJK run after the bracket starts with a real name that must already be known
_REVERSE_RE = re.compile(
    rf'(?:(?<![{_CJK}])|(?<=[与和及、]))[{_OPEN}]\s*([{_CJK}]{{2,3}})\s*[{_CLOSE}]([{_CJK}]{{2,12}})'
)
# 「真名(公司-部门-… | 岗位)」: an org path with at least one '-', then '|' and the job title
_CARD_RE = re.compile(
    rf'(?<![{_CJK}])([{_CJK}]{{2,4}})\s*[{_OPEN}]\s*([^()（）|｜\n]{{2,80}}?-[^()（）|｜\n]{{1,80}}?)\s*[|｜]\s*'
    rf'([^()（）|｜\n]{{1,24}}?)\s*([{_CLOSE}]|$)',
    re.M,
)

# Common single- and double-character surnames: a real name must start with one of them.
_SURNAMES_1 = set(
    '王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾肖田董袁潘于蒋蔡余杜叶程苏魏吕丁任沈'
    '姚卢姜崔钟谭陆汪范金石廖贾夏韦付傅方白邹孟熊秦邱江尹薛闫阎段雷侯龙史陶黎贺顾毛郝龚邵万钱严覃武戴莫孔'
    '向汤常温康施文牛樊葛邢安齐易乔伍庞颜倪庄聂章鲁岳翟殷詹申欧耿关兰焦俞左柳甘祝包宁尚符舒阮柯纪梅童凌'
    '毕单季裴霍涂成苗谷盛曲翁冉骆蓝路游辛靳管柴蒙鲍华喻祁蒲房滕屈饶解牟艾尤阳时穆农司卓古吉缪简车项连芦'
    '麦褚娄窦戚岑景党宫费卜冷晏席卫米柏宗瞿桂全佟应臧闵苟邬边卞姬师和仇栾隋商刁沙荣巫寇桑郎甄丛仲虞敖巩'
    '明佘池查麻苑迟邝官封谈匡鞠惠荆乐冀郁胥南班储原栗燕楚鄢劳谌奚皮粟冼蔺楼盘满闻位厉伊仝区郜海阚花权强'
    '帅屠豆朴盖练廉禹井祖漆巴丰支卿国狄平计索宣晋相初门云容敬来扈晁芮都普阙浦戈伏鹿薄邸雍辜羊乌母裘亓修'
    '邰赫杭况那宿鲜印逯隆茹诸战慕危玉银亢嵇公哈湛宾戎勾茅利於呼居揭干但尉冶斯元束檀衣信展阴昝智幸奉植衡'
    '富尧闭由岳'
)
_SURNAMES_2 = {
    '欧阳', '司马', '上官', '诸葛', '东方', '皇甫', '尉迟', '公孙', '慕容', '长孙', '宇文', '司徒', '夏侯', '令狐',
    '澹台', '端木',
}
_NOT_NAMES = {
    '小时', '分钟', '天数', '推荐', '必填', '选填', '可选', '已离职', '离职', '客户', '本人', '自己', '全部',
    '其他', '未读', '已读', '一期', '二期', '三期', '草稿', '审批', '待办', '外部', '管理员', '负责人', '主管',
    '经理', '总监', '同事', '部门', '公司', '群主', '项目', '文档', '会议', '日程', '通知', '附件', '图片', '文件',
    '视频', '语音', '链接', '天津', '北京', '上海', '深圳', '广州', '杭州', '集团', '有限', '周一', '周二', '周三',
    '周四', '周五', '周六', '周日', '今天', '昨天', '明天', '上午', '下午', '晚上',
}
# radicals OCR emits for half-read characters (赵氵青明): never part of a real name
_RADICALS = set('氵亻艹扌忄冫讠钅饣纟礻衤犭阝刂丬灬廴辶宀冖丶丨丿乛亠卩厶彳彡爫')
# a chat window title 「…（花名）真名的聊天记录」 ends the real name exactly
_TITLE_TAILS = ('的聊天记录', '分享的图片', '分享的文件', '的群聊')
# characters that cannot end a nickname: the bracket text then belongs to a sentence, not a name tag
_BAD_NICK_TAIL = set('的了是在和与及或给对把被向从到为')
# variant / traditional characters folded before comparing names (OCR and IME both produce them)
_VARIANTS = str.maketrans({
    '樑': '梁', '張': '张', '劉': '刘', '陳': '陈', '黃': '黄', '趙': '赵', '吳': '吴', '孫': '孙', '馬': '马',
    '楊': '杨', '鄭': '郑', '謝': '谢', '韓': '韩', '馮': '冯', '鄧': '邓', '許': '许', '蘇': '苏', '盧': '卢',
    '葉': '叶', '羅': '罗', '曉': '晓', '偉': '伟', '華': '华', '傑': '杰', '軍': '军', '濤': '涛', '紅': '红',
    '麗': '丽', '靜': '静', '銘': '铭', '峯': '峰', '喆': '哲', '徳': '德',
})


def _now_ms() -> int:
    return int(time.time() * 1000)


def name_key(name: str) -> str:
    """Variant-folded form used to compare names (樑/梁, traditional/simplified)."""
    return str(name or '').strip().translate(_VARIANTS)


def name_pinyin(name: str) -> str | None:
    """Toneless pinyin ('li si'), or None when pypinyin is not installed."""
    if _lazy_pinyin is None or not name:
        return None
    return ' '.join(_lazy_pinyin(name_key(name)))


def _looks_like_real_name(name: str) -> bool:
    n = name_key(name)
    if not 2 <= len(n) <= 4 or n in _NOT_NAMES or _RADICALS & set(n):
        return False
    if n[:2] in _SURNAMES_2:
        return len(n) >= 3
    return n[0] in _SURNAMES_1


def _looks_like_nickname(nick: str) -> bool:
    return 2 <= len(nick) <= 3 and nick not in _NOT_NAMES and nick[-1] not in _BAD_NICK_TAIL


def _clean_org(org: str) -> str:
    return re.sub(r'\s*-\s*', '-', re.sub(r'\s+', ' ', org)).strip(' -')


def extract_mentions(text: str, *, window_title: str = '') -> list[dict[str, Any]]:
    """Identity mentions in one span's text and title. Each dict carries kind, real_raw, nick_raw, org, title.

    `nick_raw` of a nickname pair keeps the whole CJK run before the bracket (up to 6 chars) and
    `anchored` says whether that run itself is the nickname. An unanchored run (OCR glued text in
    front, 「已河已交清风」) is resolved against the known nicknames when the directory is built.
    """
    out: list[dict[str, Any]] = []
    seen: set[tuple] = set()

    def add(m: dict[str, Any]) -> None:
        key = (m['kind'], m['real_raw'], m.get('nick_raw') or '', m.get('org') or '')
        if key not in seen:
            seen.add(key)
            out.append(m)

    for src, body in (('title', window_title or ''), ('text', text or '')):
        if not body:
            continue
        for m in _CARD_RE.finditer(body):
            real, org, title, close = m.group(1), _clean_org(m.group(2)), m.group(3).strip(), m.group(4)
            if not _looks_like_real_name(real) or ('公司' not in org and org.count('-') < 2):
                continue
            add({'kind': 'card', 'real_raw': real, 'nick_raw': '', 'org': org[:160],
                 'title': title[:40] if close else '', 'anchored': 1})
        for m in _PAIR_RE.finditer(body):
            run, real = m.group(1), m.group(2)
            if not _looks_like_real_name(real):
                continue
            anchored = 1 if _looks_like_nickname(run) else 0
            if not anchored and len(run) < 3:
                continue  # 「青（宝玉）」: one char left of the bracket is a cut-off, not a nickname
            add({'kind': 'chat_title' if src == 'title' else 'nickname', 'real_raw': real,
                 'nick_raw': run[-6:], 'org': '', 'title': '', 'anchored': anchored})
        for m in _REVERSE_RE.finditer(body):
            nick, run = m.group(1), m.group(2)
            if not _looks_like_nickname(nick):
                continue
            tail = next((t for t in _TITLE_TAILS if t in run), None) if src == 'title' else None
            if tail and _looks_like_real_name(run.split(tail)[0]):
                real = run.split(tail)[0]  # 「与（晨光）薛宝钗的聊天记录」: the title bounds the name
                add({'kind': 'reverse', 'real_raw': real, 'nick_raw': nick, 'org': '', 'title': '', 'anchored': 1})
                continue
            # otherwise the real name is a prefix of `run`; which prefix is decided against known names later
            add({'kind': 'reverse', 'real_raw': run[:4], 'nick_raw': nick, 'org': '', 'title': '', 'anchored': 0})
    return out


# ------------------------------------------------------------------------------------------- storage

def ensure_people_schema(con: sqlite3.Connection) -> None:
    sem_schema.ensure_semantic_schema(con)


def _spans_page(con: sqlite3.Connection, after: tuple[int, str], limit: int) -> list[sqlite3.Row]:
    """DingTalk spans strictly after the (updated_at_ms, span_id) cursor, oldest first."""
    ph = ','.join('?' * len(DINGTALK_APPS))
    ms, sid = after
    cur = con.cursor()
    cur.row_factory = sqlite3.Row  # local to this cursor: the caller's connection keeps its own row factory
    return cur.execute(
        'SELECT span_id, start_ms, window_title, text_clean, redacted, updated_at_ms FROM l0_screen_spans '
        f'WHERE app_name IN ({ph}) AND (updated_at_ms > ? OR (updated_at_ms = ? AND span_id > ?)) '
        'ORDER BY updated_at_ms, span_id LIMIT ?',
        (*DINGTALK_APPS, int(ms), int(ms), sid, int(limit)),
    ).fetchall()


def _spans_since(con: sqlite3.Connection, since_ms: int, max_spans: int) -> list[sqlite3.Row]:
    return _spans_after(con, (int(since_ms) - 1, ''), max_spans)


def _spans_after(con: sqlite3.Connection, cursor: tuple[int, str], max_spans: int) -> list[sqlite3.Row]:
    rows: list[sqlite3.Row] = []
    while len(rows) < max_spans:
        page = _spans_page(con, cursor, min(1000, max_spans - len(rows)))
        if not page:
            break
        rows.extend(page)
        cursor = (int(page[-1]['updated_at_ms']), str(page[-1]['span_id']))
    return rows


def _write_mentions(con: sqlite3.Connection, rows: list[sqlite3.Row], now_ms: int) -> int:
    """Store what these spans mention and return the rows written; a span that says the same as before is left alone."""
    n = 0
    for r in rows:
        found: dict[tuple, tuple] = {}
        if not r['redacted']:
            for m in extract_mentions(r['text_clean'] or '', window_title=r['window_title'] or ''):
                key = (m['kind'], m['real_raw'], m['nick_raw'] or '', m['org'] or '')
                found.setdefault(key, (m['title'] or '', int(m['anchored']), int(r['start_ms'])))
        stored = {
            tuple(x)[:4]: tuple(x)[4:]
            for x in con.execute(
                'SELECT kind, real_raw, nick_raw, org_raw, title_raw, anchored, start_ms FROM person_mentions '
                'WHERE span_id = ?', (r['span_id'],)
            )
        }
        if found == stored:
            continue
        con.execute('DELETE FROM person_mentions WHERE span_id = ?', (r['span_id'],))
        con.executemany(
            'INSERT INTO person_mentions (span_id, kind, real_raw, nick_raw, org_raw, title_raw, anchored, start_ms, '
            'updated_at_ms) VALUES (?,?,?,?,?,?,?,?,?)',
            [(r['span_id'], *key, *rest, now_ms) for key, rest in found.items()],
        )
        n += len(found)
    return n


# ------------------------------------------------------------------------------------- directory build

def _edit1(a: str, b: str) -> bool:
    """True when a and b differ by exactly one substitution, insertion or deletion."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b, strict=True)) == 1
    s, t = (a, b) if len(a) < len(b) else (b, a)
    return any(t[:i] + t[i + 1:] == s for i in range(len(t)))


def _org_dept(org: str) -> str:
    parts = [p for p in org.split('-') if p]
    return parts[-1] if parts else ''


def build_directory(
    mentions: list[dict[str, Any]], overrides: dict[str, dict[str, str]] | None = None
) -> dict[str, Any]:
    """Fold raw mentions into people. Pure function: returns {'people', 'resolve', 'rejected', 'folded', ...}.

    Counts are sightings (distinct 10-minute windows), not spans. `resolve` maps (kind, real_raw, nick_raw)
    to a person_id. `overrides` carries the user's decisions: {'spelling': {wrong: right},
    'nickname_owner': {nickname: real name}} (links and status are applied when storing).
    """
    ov = overrides or {}
    spelling = {name_key(k): name_key(v) for k, v in (ov.get('spelling') or {}).items()}

    # 1. real-name evidence in sightings: cards count most, anchored nickname pairs next
    card_win: dict[str, set[int]] = defaultdict(set)
    pair_win: dict[str, set[int]] = defaultdict(set)
    nick_win: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    orgs: dict[str, Counter[str]] = defaultdict(Counter)
    titles: dict[str, Counter[tuple[str, str]]] = defaultdict(Counter)
    forced: dict[str, set[str]] = defaultdict(set)  # right spelling -> wrong spellings the user named
    for m in mentions:
        real = name_key(m['real_raw'])
        if real in spelling:
            forced[spelling[real]].add(real)
            real = spelling[real]
        w = int(m.get('start_ms') or 0) // SIGHTING_WINDOW_MS
        if m['kind'] == 'card':
            card_win[real].add(w)
            orgs[real][m['org_raw']] += 1
            if m['title_raw']:
                titles[real][(m['org_raw'], m['title_raw'])] += 1
        elif m['kind'] in ('nickname', 'chat_title', 'reverse') and m['anchored']:
            pair_win[real].add(w)
            nick_win[real][m['nick_raw']].add(w)
    card_cnt: Counter[str] = Counter({r: len(ws) for r, ws in card_win.items()})
    real_cnt: Counter[str] = Counter({r: 3 * card_cnt[r] + len(pair_win[r]) for r in {*card_win, *pair_win}})
    nick_by_real: dict[str, Counter[str]] = defaultdict(Counter)
    for r, nicks in nick_win.items():
        nick_by_real[r] = Counter({nk: len(ws) for nk, ws in nicks.items()})

    # 2. fold OCR variants of real names into the dominant spelling. DingTalk nicknames are unique,
    #    so one shared nickname is enough; otherwise a shared department and a much rarer spelling.
    canon: dict[str, str] = {}
    canonicals: list[str] = []
    folded: list[tuple[str, str]] = []
    for real, _ in sorted(real_cnt.items(), key=lambda kv: (-kv[1], kv[0])):
        target = None
        for c in canonicals:
            if not _edit1(real, c):
                continue
            # 「批清风」 is 「清风」 with a glued character: a suffix match counts as a shared nickname
            shared_nick = any(a.endswith(b) or b.endswith(a) for a in nick_by_real[real] for b in nick_by_real[c])
            shared_dept = {_org_dept(o) for o in orgs[real]} & {_org_dept(o) for o in orgs[c]} - {''}
            ratio = real_cnt[real] / real_cnt[c]
            # nicknames are unique: two spellings whose nicknames share no character are two people
            nick_conflict = bool(nick_by_real[real] and nick_by_real[c]) and not any(
                set(a) & set(b) for a in nick_by_real[real] for b in nick_by_real[c]
            )
            card_conflict = bool(card_cnt[real] and card_cnt[c] and not shared_dept)
            if (shared_nick or ratio <= FOLD_ALWAYS_RATIO or (shared_dept and ratio <= FOLD_MAX_RATIO)) and not (
                nick_conflict or card_conflict
            ):
                target = c
                break
        canon[real] = target or real
        if target:
            folded.append((real, target))
        else:
            canonicals.append(real)

    # 3. gather per-canonical evidence
    people: dict[str, dict[str, Any]] = {}
    for real, c in canon.items():
        p = people.setdefault(c, {'real_name': c, 'variants': Counter(), 'nicks': Counter(), 'orgs': Counter(),
                                  'titles': Counter(), 'cards': 0, 'pairs': 0})
        if real != c:
            p['variants'][real] += real_cnt[real]
        for wrong in forced.get(real, ()):
            p['variants'][wrong] += 1
        p['nicks'].update(nick_by_real[real])
        p['orgs'].update(orgs[real])
        p['titles'].update(titles[real])
        p['cards'] += card_cnt[real]
        p['pairs'] += sum(nick_by_real[real].values())

    def strong(c: str) -> bool:
        return people[c]['cards'] > 0 or people[c]['pairs'] >= MIN_PAIR_COUNT

    # 4. 「（花名）真名」: the run after the bracket must start with a known, well-attested real name
    by_len = sorted((c for c in people if strong(c)), key=len, reverse=True)
    rev_pid: dict[tuple[str, str, str], str] = {}
    rev_win: dict[tuple[str, str], set[int]] = defaultdict(set)
    for m in mentions:
        if m['kind'] != 'reverse' or m['anchored'] or not _looks_like_nickname(m['nick_raw']):
            continue
        run = name_key(m['real_raw'])
        c = next((x for x in by_len if run.startswith(x) and x != m['nick_raw']), None)
        if c:
            rev_win[(c, m['nick_raw'])].add(int(m.get('start_ms') or 0) // SIGHTING_WINDOW_MS)
            rev_pid[(m['kind'], m['real_raw'], m['nick_raw'])] = c
    for (c, nick), ws in rev_win.items():
        people[c]['nicks'][nick] += len(ws)

    # 5. drop weak people and fold nickname OCR variants (竹景 → 竹影)
    rejected: Counter[str] = Counter()
    for c in list(people):
        p = people[c]
        if not strong(c):
            rejected[c] += p['pairs']
            del people[c]
            continue
        main: Counter[str] = Counter()
        for nick, n in sorted(p['nicks'].items(), key=lambda kv: (-kv[1], kv[0])):
            tgt = next((k for k in main if len(nick) == len(k) and _edit1(nick, k) and n <= FOLD_MAX_RATIO * main[k]),
                       None)
            main[tgt or nick] += n
        top = max(main.values()) if main else 0
        p['nick_counts'] = main
        ranked = [k for k, n in main.most_common() if n >= max(MIN_PAIR_COUNT, FOLD_MAX_RATIO * top)]
        # a secondary 3-char "nickname" shaped like a real name is OCR glue (「石破天，飞龙」 → 「石破龙」)
        p['nicknames'] = ranked[:1] + [k for k in ranked[1:] if not (len(k) == 3 and _looks_like_real_name(k))]

    # the user's word on who owns a nickname beats the counts (问渠 → 黄蓉)
    for nick, owner in (ov.get('nickname_owner') or {}).items():
        owner = name_key(owner)
        owner = spelling.get(owner, owner)
        for c, p in people.items():
            if c == owner:
                p['nicknames'] = [nick, *(k for k in p['nicknames'] if k != nick)]
            else:
                p['nicknames'] = [k for k in p['nicknames'] if k != nick]

    # 6. a "real name" that is someone else's nickname (「X（北斗）」 next to 「（北斗）乔峰」) is not a person
    alias_of: dict[str, str] = {}
    for c in list(people):
        if people[c]['cards']:
            continue
        owner = next((o for o in people if o != c and c in people[o]['nicknames']), None)
        if owner:
            alias_of[c] = owner
            rejected[c] += people[c]['pairs']
            del people[c]

    # 7. duplicates (one real name, card departments that disagree), main org path and job title
    for p in people.values():
        depts: Counter[str] = Counter()
        for org, n in p['orgs'].items():
            depts[_org_dept(org)] += n
        distinct: list[str] = []
        for d in sorted((d for d, n in depts.items() if d and n >= 2), key=lambda x: -depts[x]):
            if not any(_edit1(d, e) or d == e for e in distinct):
                distinct.append(d)
        p['ambiguous'] = len(distinct) > 1
        p['org_path'] = p['orgs'].most_common(1)[0][0] if p['orgs'] else ''
        on_path = Counter({t: n for (o, t), n in p['titles'].items() if o == p['org_path']})
        any_path = Counter({t: n for (_o, t), n in p['titles'].items()})
        p['job_title'] = (on_path or any_path).most_common(1)[0][0] if any_path else ''
        p['person_id'] = f"per:{p['real_name']}"

    # 8. resolution map for every raw mention
    real_to_pid: dict[str, str] = {}
    for real, c in canon.items():
        c = alias_of.get(c, c)
        if c in people:
            real_to_pid[real] = people[c]['person_id']
    for wrong, right in spelling.items():
        if right in real_to_pid:
            real_to_pid[wrong] = real_to_pid[right]
    nick_to_pid: dict[str, set[str]] = defaultdict(set)
    for p in people.values():
        for nk in p['nicknames']:
            nick_to_pid[nk].add(p['person_id'])
    resolve: dict[tuple[str, str, str], str] = {}
    for key, c in rev_pid.items():
        if c in people:
            resolve[key] = people[c]['person_id']
    for m in mentions:
        if m['kind'] == 'reverse' and not m['anchored']:
            continue
        nick = m['nick_raw']
        pid = real_to_pid.get(name_key(m['real_raw']))
        if pid is None:
            continue
        # glued run (「已河已交清风」): accept only when it ends with a known nickname of this same person
        glued = m['kind'] in ('nickname', 'chat_title') and not m['anchored']
        if glued and not any(nick.endswith(nk) and pid in pids for nk, pids in nick_to_pid.items()):
            continue
        resolve[(m['kind'], m['real_raw'], nick)] = pid
    shared = {nk: sorted(pids) for nk, pids in nick_to_pid.items() if len(pids) > 1}
    return {'people': people, 'resolve': resolve, 'rejected': rejected, 'folded': folded,
            'nickname_aliases': alias_of, 'shared_nicknames': shared}


def _link_speakers(con: sqlite3.Connection, people: dict[str, dict[str, Any]]) -> dict[str, str]:
    """person_id -> speaker_ref, only when the registry names exactly one live (unmerged) voice that way."""
    if not rfts.has_table(con, 'speaker_registry'):
        return {}
    merged = {
        str(r[0]) if str(r[0]).startswith('spk:') else f'spk:{r[0]}'
        for r in con.execute('SELECT raw_speaker_key FROM speaker_aliases')
    } if rfts.has_table(con, 'speaker_aliases') else set()
    by_name: dict[str, set[str]] = defaultdict(set)
    for ref, dn, is_self in con.execute('SELECT speaker_ref, display_name, is_self FROM speaker_registry'):
        if ref in merged:
            continue
        by_name[name_key(dn or '')].add('spk:self' if is_self else str(ref))
    out: dict[str, str] = {}
    for p in people.values():
        refs = set(by_name.get(p['real_name'], set()))
        for nk in p['nicknames']:
            refs |= by_name.get(name_key(nk), set())
        if len(refs) == 1:
            out[p['person_id']] = refs.pop()
    return out


def _directory_inputs(con: sqlite3.Connection, overrides: dict[str, dict[str, str]]) -> str:
    """Fingerprint of everything the directory is built from, except the mentions."""
    voices = [
        [list(r) for r in con.execute(f'SELECT {cols} FROM {table} ORDER BY 1')] if rfts.has_table(con, table) else None
        for table, cols in (('speaker_registry', 'speaker_ref, display_name, is_self'),
                            ('speaker_aliases', 'raw_speaker_key'))
    ]
    raw = json.dumps([DIRECTORY_VERSION, _lazy_pinyin is not None, overrides, voices], sort_keys=True)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _person_for_name(people: dict[str, dict[str, Any]], name: str) -> dict[str, Any] | None:
    key = name_key(name)
    for p in people.values():
        if key == p['real_name'] or key in p['variants'] or key in map(name_key, p['nicknames']):
            return p
    return None


_DIRECTORY_COLUMNS = (
    'person_id', 'real_name', 'name_key', 'pinyin', 'nicknames_json', 'variants_json', 'org_path', 'dept', 'job_title',
    'ambiguous', 'speaker_ref', 'link_source', 'status', 'departed_since_ms', 'mention_count', 'card_count',
    'first_seen_ms', 'last_seen_ms',
)


def _store_directory(con: sqlite3.Connection, built: dict[str, Any], mentions: list[dict[str, Any]], now_ms: int,
                     overrides: dict[str, dict[str, str]]) -> dict[str, int]:
    people = built['people']
    links = {pid: (ref, 'auto') for pid, ref in _link_speakers(con, people).items()}
    for name, ref in (overrides.get('link') or {}).items():
        p = _person_for_name(people, name)
        if p is not None:
            links[p['person_id']] = (ref, 'user')
    status: dict[str, tuple[str, int | None]] = {}
    for name, value in (overrides.get('status') or {}).items():
        p = _person_for_name(people, name)
        if p is not None:
            status[p['person_id']] = _parse_status(value)
    seen: dict[str, tuple[int, int, set[int]]] = {}
    moved: list[tuple[str | None, int]] = []
    for m in mentions:
        pid = built['resolve'].get((m['kind'], m['real_raw'], m['nick_raw']))
        if pid != m['person_id']:
            moved.append((pid, m['row_id']))
        if pid is None:
            continue
        at = m['start_ms']
        lo, hi, wins = seen.get(pid, (at, at, set()))
        wins.add(at // SIGHTING_WINDOW_MS)  # sightings, not rows: one screen captured 8 times counts once
        seen[pid] = (min(lo, at), max(hi, at), wins)
    con.executemany('UPDATE person_mentions SET person_id = ? WHERE rowid = ?', moved)

    # Most people are the same as last time: write only the rows that differ
    columns = ', '.join(_DIRECTORY_COLUMNS)
    stored = {r[0]: tuple(r) for r in con.execute(f'SELECT {columns} FROM person_directory')}
    rows: dict[str, tuple] = {}
    for p in people.values():
        pid = p['person_id']
        first_ms, last_ms, wins = seen.get(pid, (None, None, set()))
        rows[pid] = (
            pid, p['real_name'], name_key(p['real_name']), name_pinyin(p['real_name']),
            json.dumps(p['nicknames'], ensure_ascii=False), json.dumps(sorted(p['variants']), ensure_ascii=False),
            p['org_path'], _org_dept(p['org_path']), p['job_title'], 1 if p['ambiguous'] else 0,
            *links.get(pid, (None, 'none')), *status.get(pid, ('active', None)),
            len(wins), p['cards'], first_ms, last_ms,
        )
    gone = stored.keys() - rows.keys()
    con.executemany('DELETE FROM person_directory WHERE person_id = ?', [(pid,) for pid in gone])
    con.executemany(
        f'INSERT INTO person_directory ({columns}, updated_at_ms) '
        f"VALUES ({', '.join('?' * len(_DIRECTORY_COLUMNS))}, ?) "
        'ON CONFLICT(person_id) DO UPDATE SET updated_at_ms=excluded.updated_at_ms, '
        + ', '.join(f'{c}=excluded.{c}' for c in _DIRECTORY_COLUMNS[1:]),
        [(*row, now_ms) for pid, row in rows.items() if stored.get(pid) != row],
    )
    return {'people': len(people), 'linked': len(links), 'removed': len(gone)}


def _parse_status(value: str) -> tuple[str, int | None]:
    """'departed' or 'departed:YYYY-MM-DD' (local date, UTC+8) -> ('departed', ms or None); else active."""
    kind, _, day = str(value or '').partition(':')
    if kind != 'departed':
        return ('active', None)
    if not day:
        return ('departed', None)
    d = dt.datetime.strptime(day.strip(), '%Y-%m-%d').replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return ('departed', int(d.timestamp() * 1000))


def load_overrides(con: sqlite3.Connection) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {k: {} for k in OVERRIDE_KINDS}
    if rfts.has_table(con, 'person_overrides'):
        for kind, subject, value in con.execute('SELECT kind, subject, value FROM person_overrides'):
            out.setdefault(kind, {})[subject] = value
    return out


def set_override(con: sqlite3.Connection, kind: str, subject: str, value: str | None) -> dict[str, Any]:
    """Record (value) or drop (None) one user decision, then rebuild the directory with it.

    spelling WRONG RIGHT · nickname_owner NICKNAME REAL_NAME · link NAME spk:REF · status NAME departed[:YYYY-MM-DD]
    """
    if kind not in OVERRIDE_KINDS:
        raise ValueError(f'unknown override kind {kind!r}; one of {OVERRIDE_KINDS}')
    subject = str(subject or '').strip()
    if not subject:
        raise ValueError('subject is required')
    if value is not None:
        value = str(value).strip()
        if kind == 'link' and not value.startswith('spk:'):
            raise ValueError('link value must be a speaker_ref (spk:...)')
        if kind == 'status':
            _parse_status(value)  # raises on a bad date
            if not value.startswith(('departed', 'active')):
                raise ValueError("status value must be 'departed', 'departed:YYYY-MM-DD' or 'active'")
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        ensure_people_schema(con)
        if value is None:
            con.execute('DELETE FROM person_overrides WHERE kind = ? AND subject = ?', (kind, subject))
        else:
            con.execute(
                'INSERT INTO person_overrides (kind, subject, value, created_at_ms) VALUES (?,?,?,?) '
                'ON CONFLICT(kind, subject) DO UPDATE SET value=excluded.value, created_at_ms=excluded.created_at_ms',
                (kind, subject, value, _now_ms()),
            )
        res = sync_people(con)
        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise
    return {'ok': True, 'kind': kind, 'subject': subject, 'value': value, 'sync': res}


# ------------------------------------------------------------------------------------------- entry

def _report(built: dict[str, Any], *, sample: int, seed: int) -> dict[str, Any]:
    people = built['people']
    rows = sorted(people.values(), key=lambda p: -(p['cards'] * 3 + p['pairs']))
    rnd = random.Random(seed)
    picked = rnd.sample(rows, min(sample, len(rows))) if sample else []
    fmt = lambda p: {  # noqa: E731
        'real_name': p['real_name'], 'nicknames': p['nicknames'], 'dept': _org_dept(p['org_path']),
        'title': p['job_title'], 'cards': p['cards'], 'pairs': p['pairs'],
        'variants': sorted(p['variants']), 'ambiguous': p['ambiguous'],
    }
    return {
        'people': len(people),
        'with_card': sum(1 for p in people.values() if p['cards']),
        'with_nickname': sum(1 for p in people.values() if p['nicknames']),
        'nickname_only': sum(1 for p in people.values() if not p['cards']),
        'ambiguous_same_name': [p['real_name'] for p in rows if p['ambiguous']],
        'shared_nicknames': built['shared_nicknames'],
        'nickname_aliases': built['nickname_aliases'],
        'folded_variants': built['folded'][:60],
        'rejected_top': built['rejected'].most_common(30),
        'sample': [fmt(p) for p in picked],
    }


def sync_people(
    con: sqlite3.Connection,
    *,
    dry_run: bool = False,
    full: bool = False,
    max_spans: int = MAX_SPANS_PER_SYNC,
    sample: int = 0,
    seed: int = 7,
) -> dict[str, Any]:
    """Extract new DingTalk mentions since the watermark and rebuild the directory.

    dry_run reads every DingTalk span (ignores the watermark and max_spans), writes nothing and
    returns the report: people, cards, nickname-only, duplicates, folded OCR variants, a random sample.
    """
    t0 = time.monotonic()
    if not rfts.has_table(con, 'l0_screen_spans'):
        return {'ok': True, 'skipped': 'no_screen_spans'}
    if dry_run:
        rows = _spans_since(con, 0, 10**9)
        mentions = []
        for r in rows:
            for m in extract_mentions(r['text_clean'] or '', window_title=r['window_title'] or ''):
                mentions.append({'kind': m['kind'], 'real_raw': m['real_raw'], 'nick_raw': m['nick_raw'] or '',
                                 'org_raw': m['org'] or '', 'title_raw': m['title'] or '', 'anchored': m['anchored'],
                                 'start_ms': int(r['start_ms'])})
        built = build_directory(mentions, load_overrides(con))
        out = {'ok': True, 'dry_run': True, 'spans': len(rows), 'mentions': len(mentions),
               'resolved_mentions': sum(1 for m in mentions
                                        if (m['kind'], m['real_raw'], m['nick_raw']) in built['resolve'])}
        out.update(_report(built, sample=sample, seed=seed))
        out['took_ms'] = int((time.monotonic() - t0) * 1000)
        return out

    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    try:
        ensure_people_schema(con)
        row = con.execute('SELECT value FROM settings WHERE key = ?', (WATERMARK_KEY,)).fetchone()
        wm = 0 if full or row is None else int(row[0])
        crow = None if full else con.execute('SELECT value FROM settings WHERE key = ?', (CURSOR_KEY,)).fetchone()
        if full:
            con.execute('DELETE FROM person_mentions')
        if crow is not None:
            # the last run stopped at max_spans: resume exactly after it. Re-reading the overlap from the
            # watermark could return the same first max_spans rows forever when many spans share a timestamp.
            c_ms, c_sid = json.loads(crow[0])
            rows = _spans_after(con, (int(c_ms), str(c_sid)), max_spans)
        else:
            rows = _spans_since(con, max(0, wm - OVERLAP_MS) if wm else 0, max_spans)
        caught_up = len(rows) < max_spans
        if caught_up:
            con.execute('DELETE FROM settings WHERE key = ?', (CURSOR_KEY,))
        else:
            con.execute(
                'INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (CURSOR_KEY, json.dumps([int(rows[-1]['updated_at_ms']), str(rows[-1]['span_id'])])),
            )
        now = _now_ms()
        rows_changed = con.total_changes
        written = _write_mentions(con, rows, now)
        orphans = con.execute(
            'DELETE FROM person_mentions WHERE NOT EXISTS '
            '(SELECT 1 FROM l0_screen_spans s WHERE s.span_id = person_mentions.span_id)'
        ).rowcount
        rows_changed = con.total_changes - rows_changed
        new_wm = max([wm, *(int(r['updated_at_ms']) for r in rows)])
        con.execute(
            'INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (WATERMARK_KEY, str(new_wm)),
        )
        overrides = load_overrides(con)
        inputs = _directory_inputs(con, overrides)
        known = con.execute('SELECT value FROM settings WHERE key = ?', (INPUTS_KEY,)).fetchone()
        if full or rows_changed or known is None or known[0] != inputs:
            cur = con.cursor()
            cur.row_factory = sqlite3.Row
            mentions = [dict(r) for r in cur.execute(
                'SELECT rowid AS row_id, kind, real_raw, nick_raw, org_raw, title_raw, anchored, start_ms, person_id '
                'FROM person_mentions'
            )]
            stored = _store_directory(con, build_directory(mentions, overrides), mentions, now, overrides)
            con.execute(
                'INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (INPUTS_KEY, inputs),
            )
        else:
            people, linked = con.execute(
                "SELECT count(*), count(CASE WHEN link_source != 'none' THEN 1 END) FROM person_directory"
            ).fetchone()
            stored = {'people': people, 'linked': linked, 'removed': 0}
        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise
    return {
        'ok': True, 'spans': len(rows), 'mentions_written': written, 'orphans_removed': orphans,
        'watermark_ms': new_wm, 'caught_up': caught_up, **stored,
        'took_ms': int((time.monotonic() - t0) * 1000),
    }


def lookup_person(con: sqlite3.Connection, name: str) -> list[dict[str, Any]]:
    """Directory rows whose real name, nickname or folded variant equals `name` (variant-insensitive)."""
    if not rfts.has_table(con, 'person_directory'):
        return []
    key = name_key(name)
    out = []
    cur = con.execute('SELECT * FROM person_directory')
    cols = [c[0] for c in cur.description]
    for r in cur.fetchall():
        d = dict(zip(cols, r, strict=True))
        names = {d['name_key'], *map(name_key, json.loads(d['nicknames_json'] or '[]')),
                 *map(name_key, json.loads(d['variants_json'] or '[]'))}
        if key in names:
            out.append(d)
    return out
