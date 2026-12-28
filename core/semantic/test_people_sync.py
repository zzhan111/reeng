"""test_people_sync.py — DingTalk identity extraction, OCR-variant folding, incremental sync."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

_CORE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
_INGEST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'ingest'))
for _p in (_CORE_DIR, _INGEST_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_ingest as ri

from semantic import people_sync as ps

T0 = 1797500000000
ORG = '某某科技集团有限公司-综合管理中心-人力行政中心-行政部'


def _m(kind: str, real: str, nick: str = '', *, org: str = '', anchored: int = 1, n: int = 1,
       window: int = 0) -> list[dict]:
    """n mentions in n separate sightings (10-minute windows), starting at `window`."""
    row = {'kind': kind, 'real_raw': real, 'nick_raw': nick, 'org_raw': org, 'title_raw': '', 'anchored': anchored}
    return [{**row, 'start_ms': (window + i) * ps.SIGHTING_WINDOW_MS} for i in range(n)]


class ExtractTests(unittest.TestCase):
    def kinds(self, text: str, title: str = '') -> set[tuple]:
        return {(m['kind'], m['real_raw'], m['nick_raw'], m['anchored'])
                for m in ps.extract_mentions(text, window_title=title)}

    def test_nickname_pairs_cards_and_noise(self) -> None:
        got = self.kinds('竹影（贾宝玉）说 星河(李四） 已河已交清风（鲁智深） 青（宝玉） '
                         '时长（小时） 做法(推荐) 晚晴（赵氵青明）')
        self.assertEqual(got, {
            ('nickname', '贾宝玉', '竹影', 1),
            ('nickname', '李四', '星河', 1),
            ('nickname', '鲁智深', '已河已交清风', 0),  # glued run, resolved later against known nicknames
        })
        cards = ps.extract_mentions(f'贾宝玉({ORG} | 行政主管) 李四（某某科技集团有限公司-总经办|总经理）')
        self.assertEqual([(c['real_raw'], c['org'].split('-')[-1], c['title']) for c in cards],
                         [('贾宝玉', '行政部', '行政主管'), ('李四', '总经办', '总经理')])

    def test_reverse_form_bounded_by_chat_title(self) -> None:
        got = self.kinds('', '乐乐（孙悟空）与（晨光）薛宝钗的聊天记录')
        self.assertEqual(got, {('chat_title', '孙悟空', '乐乐', 1), ('reverse', '薛宝钗', '晨光', 1)})
        # in body text the run is unbounded: kept as a prefix candidate only
        self.assertEqual(self.kinds('（北斗）乔峰 ok'), {('reverse', '乔峰ok'[:2], '北斗', 0)})


class BuildTests(unittest.TestCase):
    def test_folding_aliases_and_rejections(self) -> None:
        ms = (
            _m('card', '王熙凤', org=ORG, n=5) + _m('nickname', '王熙凤', '山岚', n=40)
            + _m('nickname', '玉熙凤', '山岚', n=8)  # OCR misread, shared nickname -> folded
            + _m('nickname', '韦小宝', '追风', n=13) + _m('nickname', '韦小圭', '追风', n=8)  # unique nickname wins
            + _m('nickname', '林平', '悠然', n=300) + _m('nickname', '林平之', '懒猫', n=3)  # other nickname: 2 people
            + _m('card', '乔峰', org=ORG.replace('行政部', 'AI智效部'), n=4)
            + _m('reverse', '乔峰ok', '北斗', anchored=0, n=6)
            + _m('nickname', '北斗', '已意', n=3)  # 北斗 is 乔峰's nickname, not a person
            + _m('nickname', '周八', '玩具', n=1)  # one sighting, no card
            + _m('nickname', '鲁智深', '清风', n=30) + _m('nickname', '鲁智深', '已河已交清风', anchored=0, n=2)
            + _m('nickname', '洪七公', '飞龙', n=40) + _m('nickname', '洪七公', '石破龙', n=16)
        )
        b = ps.build_directory(ms)
        people = b['people']
        self.assertEqual(set(people), {'王熙凤', '韦小宝', '林平', '林平之', '乔峰', '鲁智深', '洪七公'})
        self.assertEqual(sorted(people['王熙凤']['variants']), ['玉熙凤'])
        self.assertEqual(sorted(people['韦小宝']['variants']), ['韦小圭'])
        self.assertEqual(people['林平之']['nicknames'], ['懒猫'])
        self.assertEqual(people['乔峰']['nicknames'], ['北斗'])
        self.assertEqual(b['nickname_aliases'], {'北斗': '乔峰'})
        self.assertEqual(people['洪七公']['nicknames'], ['飞龙'])
        self.assertIn('周八', b['rejected'])
        r = b['resolve']
        self.assertEqual(r[('nickname', '玉熙凤', '山岚')], 'per:王熙凤')
        self.assertEqual(r[('nickname', '鲁智深', '已河已交清风')], 'per:鲁智深')
        self.assertEqual(r[('reverse', '乔峰ok', '北斗')], 'per:乔峰')
        self.assertEqual(r[('nickname', '北斗', '已意')], 'per:乔峰')
        self.assertNotIn(('nickname', '周八', '玩具'), r)

    def test_sightings_not_spans_and_user_overrides(self) -> None:
        # one screen captured 8 times in the same minutes vs two real sightings on other days
        repeat = [{**m, 'start_ms': 0} for m in _m('nickname', '王伍', '松涛', n=8)]
        ms = repeat + _m('nickname', '王五', '松涛', n=2, window=500)
        self.assertEqual(sorted(ps.build_directory(ms)['people']['王五']['variants']), ['王伍'])
        # the user's spelling wins even when the misread is the more frequent one
        ms = _m('nickname', '王伍', '松涛', n=10) + _m('nickname', '王五', '松涛', n=2, window=500)
        b = ps.build_directory(ms, {'spelling': {'王伍': '王五'}})
        self.assertEqual((set(b['people']), sorted(b['people']['王五']['variants'])), ({'王五'}, ['王伍']))
        self.assertEqual(b['resolve'][('nickname', '王伍', '松涛')], 'per:王五')
        # a shared nickname goes to the owner the user named
        ms = _m('nickname', '郭靖', '问渠', n=6) + _m('nickname', '黄蓉', '问渠', n=19, window=100)
        self.assertEqual(ps.build_directory(ms)['shared_nicknames'], {'问渠': ['per:郭靖', 'per:黄蓉']})
        b = ps.build_directory(ms, {'nickname_owner': {'问渠': '黄蓉'}})
        self.assertEqual((b['people']['黄蓉']['nicknames'], b['people']['郭靖']['nicknames']), (['问渠'], []))
        self.assertEqual(b['shared_nicknames'], {})

    def test_glued_run_without_known_nickname_is_not_resolved(self) -> None:
        b = ps.build_directory(_m('nickname', '杨过', '梳理项目', anchored=0, n=10) + _m('card', '杨过', org=ORG))
        self.assertEqual(b['people']['杨过']['nicknames'], [])
        self.assertNotIn(('nickname', '杨过', '梳理项目'), b['resolve'])

    def test_name_key_folds_variant_characters(self) -> None:
        self.assertEqual(ps.name_key('樑山伯'), '梁山伯')

    @unittest.skipIf(ps._lazy_pinyin is None, 'pypinyin not installed')
    def test_pinyin(self) -> None:
        self.assertEqual((ps.name_pinyin('李四'), ps.name_pinyin('樑山伯')), ('li si', 'liang shan bo'))


class SyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_people_')
        self.con = sqlite3.connect(os.path.join(self.tmpdir, 'reeng.db'))
        self.con.row_factory = sqlite3.Row
        ri.ensure_schema(self.con)
        reg = [('spk:person:lisi', '李四', 0), ('spk:self', '我', 1), ('spk:win:889', '薛宝钗', 0),
               ('spk:mobile:iphone:2', '薛宝钗', 0)]
        for ref, name, is_self in reg:
            self.con.execute("INSERT INTO speaker_registry VALUES (?, ?, 'claimed', ?, 'confirmed', ?)",
                             (ref, name, is_self, T0))
        self.con.execute("INSERT INTO speaker_aliases VALUES ('mobile:iphone:2', 'spk:win:889', ?, 'user')", (T0,))
        self.con.commit()
        self.n = 0

    def tearDown(self) -> None:
        self.con.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def span(self, text: str, *, title: str = '钉钉', upd: int = T0, app: str = 'DingTalk.exe') -> str:
        self.n += 1
        sid = f'scr:{self.n}'
        self.con.execute(
            'INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, capture_kind, start_ms, end_ms, '
            'app_name, window_title, category, text_raw, text_clean, updated_at_ms) '
            "VALUES (?, 'desktop_win', 'win', 'frame', ?, ?, ?, ?, 'work', ?, ?, ?)",
            (sid, T0 + self.n * 15 * 60_000, T0 + self.n * 15 * 60_000 + 500, app, title, text, text, upd),
        )
        self.con.commit()
        return sid

    def directory(self) -> dict[str, dict]:
        return {r['real_name']: dict(r) for r in self.con.execute('SELECT * FROM person_directory')}

    def test_incremental_sync_links_and_cleans_up(self) -> None:
        # one mention per span and kind: repeating a name inside a span counts once
        s1 = self.span('星河(李四） 星河（李四） 李四（某某科技集团有限公司-总经办|总经理） 竹影（贾宝玉）')
        self.span('竹影（贾宝玉） 星河（李四）', upd=T0 + 1)
        self.span('', title='乐乐（孙悟空）与（晨光）薛宝钗的聊天记录', upd=T0 + 2)
        self.span('', title='乐乐（孙悟空）与（晨光）薛宝钗的聊天记录', upd=T0 + 3)
        self.span('竹影（贾宝玉） 星河（李四）', app='chrome.exe', upd=T0 + 4)  # not DingTalk: ignored

        dry = ps.sync_people(self.con, dry_run=True, sample=5)
        self.assertEqual((dry['people'], dry['spans']), (4, 4), dry)
        self.assertIsNone(self.con.execute(
            "SELECT 1 FROM sqlite_master WHERE name='person_mentions' AND "
            "(SELECT count(*) FROM person_mentions) > 0").fetchone())

        res = ps.sync_people(self.con)
        self.assertEqual((res['spans'], res['people'], res['caught_up']), (4, 4, True))
        self.assertIs(self.con.row_factory, sqlite3.Row)
        d = self.directory()
        self.assertEqual(set(d), {'李四', '贾宝玉', '孙悟空', '薛宝钗'})
        self.assertEqual((d['李四']['dept'], d['李四']['job_title'], d['李四']['card_count']), ('总经办', '总经理', 1))
        self.assertEqual(json.loads(d['李四']['nicknames_json']), ['星河'])
        self.assertEqual((d['李四']['speaker_ref'], d['李四']['link_source']), ('spk:person:lisi', 'auto'))
        # the merged phone voice is hidden, so 薛宝钗 links to the one live ref
        self.assertEqual(d['薛宝钗']['speaker_ref'], 'spk:win:889')
        self.assertEqual(json.loads(d['薛宝钗']['nicknames_json']), ['晨光'])
        self.assertIsNone(d['贾宝玉']['speaker_ref'])
        n_luo = self.con.execute(
            "SELECT count(*) FROM person_mentions WHERE span_id = ? AND person_id = 'per:李四'", (s1,)).fetchone()[0]
        self.assertEqual(n_luo, 2)

        # the user's decisions are stored apart from the rebuilt rows and re-applied on every rebuild
        with self.assertRaises(ValueError):
            ps.set_override(self.con, 'link', '贾宝玉', 'iphone:29')
        ps.set_override(self.con, 'link', '竹影', 'spk:mobile:iphone:29')  # nickname works as the subject
        ps.set_override(self.con, 'status', '孙悟空', 'departed:2026-12-18')
        d = self.directory()
        self.assertEqual((d['贾宝玉']['speaker_ref'], d['贾宝玉']['link_source']), ('spk:mobile:iphone:29', 'user'))
        self.assertEqual((d['孙悟空']['status'], d['孙悟空']['departed_since_ms']), ('departed', 1797523200000))
        self.assertEqual(d['李四']['status'], 'active')
        self.span('露露（穆念慈）', upd=T0 + 3600_000)
        self.span('露露（穆念慈）', upd=T0 + 3600_001)
        res = ps.sync_people(self.con)
        self.assertEqual(res['spans'], 6)  # the new spans plus the 10-minute overlap before the old watermark
        self.assertEqual(ps.sync_people(self.con)['spans'], 2)  # now only the overlap at the new watermark
        d = self.directory()
        self.assertIn('穆念慈', d)
        self.assertEqual((d['贾宝玉']['speaker_ref'], d['贾宝玉']['link_source']), ('spk:mobile:iphone:29', 'user'))

        # redaction and deletion take the mentions away; the person goes once nothing attests them
        self.con.execute('UPDATE l0_screen_spans SET redacted=1, updated_at_ms=? WHERE span_id=?',
                         (T0 + 2 * 3600_000, s1))
        self.con.execute("DELETE FROM l0_screen_spans WHERE span_id='scr:2'")
        self.con.commit()
        res = ps.sync_people(self.con)
        self.assertEqual(res['orphans_removed'], 2)  # scr:2 held two mentions
        d = self.directory()
        self.assertNotIn('李四', d)  # nothing attests her any more
        self.assertNotIn('贾宝玉', d)  # gone with its evidence; the stored link returns with the next sighting
        self.assertEqual(ps.load_overrides(self.con)['link'], {'竹影': 'spk:mobile:iphone:29'})
        ps.set_override(self.con, 'status', '孙悟空', None)
        self.assertEqual(ps.load_overrides(self.con)['status'], {})
        self.assertEqual([p['person_id'] for p in ps.lookup_person(self.con, '晨光')], ['per:薛宝钗'])

    def test_full_resync_rebuilds_from_scratch(self) -> None:
        for text in ('山岚（王熙凤）', '山岚（王熙凤）', '山岚（王熙凤） 山岚（玉熙凤）'):
            self.span(text)
        ps.sync_people(self.con)
        res = ps.sync_people(self.con, full=True)
        self.assertEqual((res['spans'], res['people']), (3, 1))
        self.assertEqual([p['real_name'] for p in ps.lookup_person(self.con, '玉熙凤')], ['王熙凤'])

    def test_backlog_with_one_timestamp_resumes_after_the_cursor(self) -> None:
        # a re-OCR stamps many spans with the same updated_at_ms: each run must move on, not re-read the first page
        pairs = ('山岚（王熙凤）', '竹影（贾宝玉）', '星河（李四）', '松涛（王五）',
                 '问渠（黄蓉）', '夜莺（张无忌）', '乐乐（孙悟空）')
        for text in pairs:
            self.span(text, upd=T0)
        seen = []
        for _ in range(6):
            res = ps.sync_people(self.con, max_spans=3)
            seen.append((res['spans'], res['caught_up']))
        self.assertEqual(seen[:3], [(3, False), (3, False), (1, True)])
        self.assertEqual(self.con.execute('SELECT count(DISTINCT span_id) FROM person_mentions').fetchone()[0], 7)
        # once caught up, the next run re-reads the overlap from the watermark, paging through it the same way
        self.assertEqual(seen[3:], [(3, False), (3, False), (1, True)])
        self.assertIsNone(self.con.execute("SELECT 1 FROM settings WHERE key = 'people_sync_cursor'").fetchone())

    def test_a_sync_without_news_writes_nothing_and_a_rename_still_relinks(self) -> None:
        for text in ('山岚（王熙凤）', '山岚（王熙凤）', '竹影（贾宝玉）', '竹影（贾宝玉）'):
            self.span(text)
        first = ps.sync_people(self.con)
        self.assertEqual((first['people'], first['linked'], first['mentions_written']), (2, 0, 4))

        def rows() -> list[list[tuple]]:
            return [[tuple(r) for r in self.con.execute(f'SELECT rowid, * FROM {t} ORDER BY 1')]
                    for t in ('person_mentions', 'person_directory')]

        before = rows()
        again = ps.sync_people(self.con)  # reads the same four spans again
        self.assertEqual((again['spans'], again['people'], again['linked'], again['mentions_written']), (4, 2, 0, 0))
        self.assertEqual(rows(), before)

        # nothing new on screen, but a voice got a name: its person is linked, the other row stays as it was
        self.con.execute("UPDATE speaker_registry SET display_name = '贾宝玉' WHERE speaker_ref = 'spk:win:889'")
        self.con.commit()
        self.assertEqual(ps.sync_people(self.con)['linked'], 1)
        self.assertEqual(self.directory()['贾宝玉']['speaker_ref'], 'spk:win:889')
        mentions, people = rows()
        self.assertEqual(mentions, before[0])
        self.assertEqual([p for p in people if '王熙凤' in p], [p for p in before[1] if '王熙凤' in p])

    def test_mention_count_counts_sightings(self) -> None:
        for _ in range(3):
            self.span('山岚（王熙凤）')
        # three more captures of one screen inside the same 10 minutes: one more sighting, not three
        for k in range(3):
            self.n += 1
            at = T0 + 100 * 15 * 60_000 + k * 1000
            self.con.execute(
                'INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, capture_kind, start_ms, end_ms, '
                'app_name, window_title, category, text_raw, text_clean, updated_at_ms) '
                "VALUES (?, 'desktop_win', 'win', 'frame', ?, ?, 'DingTalk.exe', '钉钉', 'work', ?, ?, ?)",
                (f'scr:{self.n}', at, at + 500, '山岚（王熙凤）', '山岚（王熙凤）', T0),
            )
        self.con.commit()
        ps.sync_people(self.con)
        self.assertEqual(self.directory()['王熙凤']['mention_count'], 4)


if __name__ == '__main__':
    unittest.main()
