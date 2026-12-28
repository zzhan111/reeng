"""Unit tests for Phase 0 modules: reeng_fts, reeng_screen, and unified Chinese search."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import reeng_fts as rfts
import reeng_ingest as ri
import reeng_query as rq
import reeng_screen as rss


class Phase0Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_p0_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.cfg_path = os.path.join(self.tmpdir, 'config.json')
        with open(self.cfg_path, 'w', encoding='utf-8') as f:
            json.dump({'reference_clock': 'utc', 'display_utc_offset_min': 480, 'display_tz_label': '北京时间'}, f)
        self._patches = [
            mock.patch.object(ri, 'ROOT', self.tmpdir),
            mock.patch.object(ri, 'DB_PATH', self.db_path),
            mock.patch.object(ri, 'CONFIG_PATH', self.cfg_path),
            mock.patch.object(ri, 'MEDIA_DIR', os.path.join(self.tmpdir, 'media')),
            mock.patch.object(ri, 'INBOX_DIR', os.path.join(self.tmpdir, 'inbox')),
            mock.patch.object(ri, 'LOG_PATH', os.path.join(self.tmpdir, 'logs', 'ingest.log')),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_normalize_cjk_text(self) -> None:
        self.assertEqual(rfts.normalize_cjk_text('调 研 中'), '调研中')
        self.assertEqual(rfts.normalize_cjk_text('报 价 单 ， 请 确 认 。'), '报价单，请确认。')
        self.assertEqual(rfts.normalize_cjk_text('“ 海 鸥 ” — 相 机'), '“海鸥”—相机')
        self.assertEqual(
            rfts.normalize_cjk_text('Chrome 130 update\n海 鸥 相 机 test 123'), 'Chrome 130 update\n海鸥相机 test 123'
        )

    def test_tokenize_and_query_builder(self) -> None:
        toks = rfts.tokenize_for_fts('今天下午发送报价单 Chrome 130 ｗｉｆｉ')
        self.assertIn('报价', toks)
        self.assertIn('价单', toks)
        self.assertIn('chrome', toks)
        self.assertIn('130', toks)
        self.assertIn('wifi', toks)

        expr2, terms2 = rfts.build_fts_query('调研')
        self.assertEqual(expr2, '"调研"')
        self.assertEqual(terms2, ['调研'])

        expr3, terms3 = rfts.build_fts_query('报价单发了吗？')
        self.assertEqual(expr3, '"报价 价单 单发 发了 了吗"')
        self.assertEqual(terms3, ['报价单发了吗'])

        expr_mix, terms_mix = rfts.build_fts_query('Chrome 报价单')
        self.assertEqual(expr_mix, '"chrome"* "报价 价单"')
        self.assertEqual(terms_mix, ['chrome', '报价单'])

        expr_fw, _ = rfts.build_fts_query('ｗｉｆｉ密码')
        self.assertEqual(expr_fw, '"wifi"* "密码"')

        expr_1c, terms_1c = rfts.build_fts_query('钱')
        self.assertIsNone(expr_1c)
        self.assertEqual(terms_1c, ['钱'])

        expr_special, _ = rfts.build_fts_query('C++ / a-b AND OR')
        self.assertEqual(expr_special, '"c"* "a"* "b"* "and"* "or"*')

        self.assertTrue(rfts.query_has_unindexed_chars('한글 测试'))
        self.assertTrue(rfts.query_has_unindexed_chars('×'))
        self.assertTrue(rfts.query_has_unindexed_chars('_'))
        self.assertFalse(rfts.query_has_unindexed_chars('Chrome 报价单 / C++'))
        self.assertIsNone(rfts.build_fts_query('_')[0])

    def test_redact_host_and_secret_scrubbing(self) -> None:
        r_auth = rss.redact_and_classify('1Password.exe', '1Password Vault', None, 'secret token 123')
        self.assertEqual(r_auth['redacted'], 1)
        self.assertEqual(r_auth['window_title'], '[redacted_auth]')
        self.assertEqual(r_auth['text_clean'], '')

        r_ff = rss.redact_and_classify(
            'firefox.exe', 'Research — Mozilla Firefox Private Browsing', 'https://example.com', 'hidden'
        )
        self.assertEqual(r_ff['redacted'], 1)
        self.assertEqual(r_ff['window_title'], '[private_browsing]')

        r_pw_mgr = rss.redact_and_classify(
            'chrome.exe', 'Google Password Manager - Google Chrome', 'chrome://password-manager', 'mypass'
        )
        self.assertEqual(r_pw_mgr['redacted'], 1)
        self.assertEqual(r_pw_mgr['window_title'], '[redacted_auth]')

        r_lp = rss.redact_and_classify('LastPass.exe', 'Vault', None, 'abc')
        self.assertEqual(r_lp['redacted'], 1)

        r_cred = rss.redact_and_classify('CredentialUIBroker.exe', 'Windows Security', None, 'pin')
        self.assertEqual(r_cred['redacted'], 1)

        r_edge_wallet = rss.redact_and_classify('msedge.exe', 'Settings', 'edge://wallet', 'card 4242')
        self.assertEqual(r_edge_wallet['redacted'], 1)

        # False positive counterexamples: "Catalog Inventory" ("log in") & "Bookkeeper Notes" ("keeper")
        r_cat = rss.redact_and_classify(
            'chrome.exe', 'Catalog Inventory - Google Chrome', 'https://erp.example.com/items', '库存列表'
        )
        self.assertEqual(r_cat['redacted'], 0)
        self.assertEqual(r_cat['domain'], 'erp.example.com')

        r_bk = rss.redact_and_classify('obsidian.exe', 'Bookkeeper Notes', None, '记账笔记')
        self.assertEqual(r_bk['redacted'], 0)

        r_espn = rss.redact_and_classify('chrome.exe', 'Keeper Standings - ESPN', 'https://espn.com', 'soccer stats')
        self.assertEqual(r_espn['redacted'], 0)

        # Host extraction edge cases (incl. IDN, underscores, bare filename rejection)
        self.assertIsNone(rss._extract_host('how to pay'))
        self.assertIsNone(rss._extract_host('file.txt'))
        self.assertIsNone(rss._extract_host('data:text/html,hi'))
        self.assertIsNone(rss._extract_host('javascript:void(0)'))
        self.assertIsNone(rss._extract_host('moz-extension://uuid/popup.html'))
        self.assertEqual(rss._extract_host('https://user:pass@docs.example.com:8443/x?k=1'), 'docs.example.com')
        self.assertEqual(rss._extract_host('https://my_svc.internal.example.com/api'), 'my_svc.internal.example.com')
        self.assertEqual(rss._extract_host('https://例子.中国/path'), '例子.中国')
        self.assertEqual(rss._extract_host('http://[::1]:8080/ui'), '::1')

        # Secret scrubbing inside allowed terminal/editor spans
        r_term = rss.redact_and_classify(
            'WindowsTerminal.exe',
            'PowerShell',
            None,
            'OPENAI=sk-proj-abcdefghijklmnop123456 GH=ghp_abcdefghijklmnopqrstuv1234 '
            'AWS=AKIAIOSFODNN7EXAMPLE password=MySecretPass99 密码：AbcSecret88 '
            'DB_PASSWORD=EnvDbPass77 OPENAI_API_KEY=EnvOaiKey99 PGPASSWORD=PgEnvPass88 '
            'DB=postgresql://admin:p@ssw0rdTail@db.internal:5432/app '
            'CLI=mysql -pSqlSecret99 -u root REDIS=redis-cli -a RedisPass88 psql -p 5432 '
            'Authorization: Basic dXNlcjpwYXNzMTIz '
            '-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAtest\n-----END RSA PRIVATE KEY-----\n'
            'JWT=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3In0.signaturepart123',
        )
        self.assertEqual(r_term['redacted'], 0)
        for leaked in (
            'sk-proj-', 'ghp_abcd', 'AKIAIOSFODNN7EXAMPLE', 'MySecretPass99',
            'AbcSecret88', 'EnvDbPass77', 'EnvOaiKey99', 'PgEnvPass88',
            'ssw0rdTail', 'SqlSecret99', 'RedisPass88', 'dXNlcjpwYXNzMTIz',
            'MIIEpAIBAAKCAQEAtest', 'eyJhbGciOiJIUzI1NiJ9',
        ):
            self.assertNotIn(leaked, r_term['text_raw'])
            self.assertNotIn(leaked, r_term['text_clean'])
        self.assertIn('psql -p 5432', r_term['text_clean'])
        self.assertIn('[secret]', r_term['text_clean'])
        self.assertIn('[secret_private_key]', r_term['text_clean'])

        r_inc = rss.redact_and_classify(
            'chrome.exe', '新标签页 - InPrivate', 'https://example.com/a?k=1', 'private body'
        )
        self.assertEqual(r_inc['redacted'], 1)
        self.assertEqual(r_inc['window_title'], '[private_browsing]')
        self.assertIsNone(r_inc['domain'])

        r_bank = rss.redact_and_classify(
            'chrome.exe', '招商银行个人网银', 'https://pbsz.ebank.cmbchina.com/login', 'balance 100'
        )
        self.assertEqual(r_bank['redacted'], 1)
        self.assertEqual(r_bank['window_title'], '[redacted_sensitive]')

        r_mtg = rss.redact_and_classify('DingTalk.exe', '钉钉视频会议 - Q4复盘', None, '大 家 好')
        self.assertEqual(r_mtg['redacted'], 0)
        self.assertEqual(r_mtg['category'], 'meeting_active')
        self.assertEqual(r_mtg['text_clean'], '大家好')

    def test_screen_index_of_version_3_is_replaced_by_one_without_a_token_copy(self) -> None:
        def found(con: sqlite3.Connection, query: str) -> list[str]:
            return [h['span_id'] for h in rq.query_search(con, query, scope='screen')['items']]

        old_sqlite = tuple(s.replace(rfts._SCREEN_FTS_CONTENT, '') for s in rfts._SCHEMA_STATEMENTS)
        for name, statements in (('new', rfts._SCHEMA_STATEMENTS), ('before 3.43', old_sqlite)):
            with self.subTest(sqlite=name), mock.patch.object(rfts, '_SCHEMA_STATEMENTS', statements):
                path = os.path.join(self.tmpdir, f'v3_{len(name)}.db')
                con = sqlite3.connect(path)
                con.executescript(ri.SCHEMA)
                rfts.ensure_fts_schema(con)
                con.executescript("""
                    DROP TABLE l0_screen_fts;
                    CREATE VIRTUAL TABLE l0_screen_fts USING fts5(
                      span_id UNINDEXED, app_name UNINDEXED, tokens, tokenize='unicode61');
                    INSERT INTO l0_screen_spans VALUES ('sp_frame:7', 'desktop_frames', 'win', NULL, 'frame', 60, 61,
                      'chrome.exe', '报价单', NULL, 'browser', 'ocr', '相机报价单', '相机报价单', 0, '{}', 60);
                    INSERT INTO l0_screen_fts (rowid, span_id, app_name, tokens)
                      VALUES (last_insert_rowid(), 'sp_frame:7', 'chrome.exe', '相机 机报 报价 价单');
                    UPDATE settings SET value = '3' WHERE key = 'fts_schema_version';
                """)
                con.close()

                with mock.patch.object(ri, 'DB_PATH', path), contextlib.closing(ri.db()) as con:
                    self.assertEqual(found(con, '报价单'), ['sp_frame:7'])
                    stored = rfts.has_table(con, 'l0_screen_fts_content')
                    self.assertEqual(stored, statements is old_sqlite or not rfts._SCREEN_FTS_CONTENT)

                    con.execute("UPDATE l0_screen_spans SET text_clean = '发货清单', window_title = ''")
                    rfts.upsert_screen_fts(con, 'sp_frame:7', 'chrome.exe', '', None, '发货清单')
                    self.assertEqual((found(con, '报价单'), found(con, '发货清单')), ([], ['sp_frame:7']))
                    rfts.delete_screen_fts(con, 'sp_frame:7')
                    self.assertEqual(con.execute('SELECT COUNT(*) FROM l0_screen_fts').fetchone()[0], 0)

                    # What version 3 does when it is put back
                    con.execute(
                        'INSERT INTO l0_screen_fts (rowid, span_id, app_name, tokens) '
                        "SELECT rowid, span_id, app_name, '发货 货清 清单' FROM l0_screen_spans"
                    )
                    self.assertEqual(found(con, '发货清单'), ['sp_frame:7'])
                    con.execute('DELETE FROM l0_screen_fts')
                    self.assertEqual(con.execute('SELECT COUNT(*) FROM l0_screen_fts').fetchone()[0], 0)
                    con.commit()

if __name__ == '__main__':
    unittest.main()
