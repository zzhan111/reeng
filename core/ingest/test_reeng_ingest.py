"""Unit tests for reeng_ingest.py and reeng_query.py."""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import reeng_ingest as ri
import reeng_query as rq
import screen_source as ssrc


def _make_m4a(ffmpeg_bin: str, wav_path: str, out_path: str, creation_time: str) -> None:
    r = subprocess.run(
        [
            ffmpeg_bin,
            '-v',
            'error',
            '-y',
            '-i',
            wav_path,
            '-c:a',
            'aac',
            '-b:a',
            '64k',
            '-metadata',
            f'creation_time={creation_time}',
            out_path,
        ],
        capture_output=True,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode('utf-8', 'replace'))


class ReEngIngestAndQueryTests(unittest.TestCase):
    def setUp(self) -> None:
        prev = ssrc.use(ssrc.ScreenSource(
            utterance_adapter='desktop_win', utterance_id_prefix='sp:', mic_overlap_source='desktop_win:mic',
        ))
        self.addCleanup(ssrc.use, prev)
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_test_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.cfg_path = os.path.join(self.tmpdir, 'config.json')
        self.media_dir = os.path.join(self.tmpdir, 'media')
        self.inbox_dir = os.path.join(self.tmpdir, 'inbox')
        self.log_path = os.path.join(self.tmpdir, 'logs', 'ingest.log')
        with open(self.cfg_path, 'w', encoding='utf-8') as f:
            json.dump(
                {
                    'reference_clock': 'utc',
                    'display_utc_offset_min': 480,
                    'display_tz_label': '北京时间',
                    'overlap_min_speech_s': 15,
                },
                f,
            )
        self.ffmpeg = shutil.which('ffmpeg') or ri.FFMPEG
        self.ffprobe = shutil.which('ffprobe') or ri.FFPROBE
        self._patches = [
            mock.patch.object(ri, 'ROOT', self.tmpdir),
            mock.patch.object(ri, 'DB_PATH', self.db_path),
            mock.patch.object(ri, 'CONFIG_PATH', self.cfg_path),
            mock.patch.object(ri, 'MEDIA_DIR', self.media_dir),
            mock.patch.object(ri, 'INBOX_DIR', self.inbox_dir),
            mock.patch.object(ri, 'LOG_PATH', self.log_path),
            mock.patch.object(ri, 'FFMPEG', self.ffmpeg),
            mock.patch.object(ri, 'FFPROBE', self.ffprobe),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_test_wav(self, name: str, duration_s: float = 2.5) -> str:
        t = np.linspace(0, duration_s, int(ri.SR * duration_s), endpoint=False, dtype=np.float32)
        # Quiet floor on first 0.6s so 15th-percentile VAD floor sits well below the active 440Hz burst
        env = np.where(t >= 0.6, 0.25, 0.001).astype(np.float32)
        samples = (env * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        path = os.path.join(self.tmpdir, name)
        with open(path, 'wb') as f:
            f.write(ri.wav_bytes(samples))
        return path

    def test_pcm_dedup_different_container_metadata(self) -> None:
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            self.skipTest('ffmpeg/ffprobe not installed')
        wav_path = self._write_test_wav('tone.wav', duration_s=2.0)
        m4a_1 = os.path.join(self.tmpdir, 'memo_1.m4a')
        m4a_2 = os.path.join(self.tmpdir, 'memo_2.m4a')
        _make_m4a(self.ffmpeg, wav_path, m4a_1, '2026-12-05T10:00:00Z')
        _make_m4a(self.ffmpeg, wav_path, m4a_2, '2026-12-05T10:00:23Z')
        self.assertNotEqual(ri.sha256_file(m4a_1), ri.sha256_file(m4a_2))

        asr_calls = []

        def fake_asr(samples):
            asr_calls.append(len(samples))
            return {'text': 'test utterance'}

        con = ri.db()
        try:
            with mock.patch.object(ri, 'asr', side_effect=fake_asr):
                res1 = ri.ingest_file(
                    con, m4a_1, device_id='iphone', source_adapter='cf_inbox',
                    source_ref='cf:item1', title='新录音 16', upload_utc_ms=1796513880000,
                )
                self.assertIn('media_id', res1)
                self.assertEqual(len(asr_calls), 1)

                res2 = ri.ingest_file(
                    con, m4a_2, device_id='iphone', source_adapter='cf_inbox',
                    source_ref='cf:item2', title='新录音 16 副本', upload_utc_ms=1796513903000,
                )
                self.assertIn('skipped', res2)
                self.assertEqual(res2['media_id'], res1['media_id'])
                self.assertEqual(len(asr_calls), 1)  # skipped before transcribing

                media_cnt = con.execute('SELECT COUNT(*) FROM media').fetchone()[0]
                batch_cnt = con.execute("SELECT COUNT(*) FROM ingest_batches WHERE status='ready'").fetchone()[0]
                self.assertEqual(media_cnt, 1)
                self.assertEqual(batch_cnt, 1)
        finally:
            con.close()

    def test_legacy_migration_and_backfill_pcm_sha256(self) -> None:
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            self.skipTest('ffmpeg/ffprobe not installed')
        wav_path = self._write_test_wav('legacy.wav', duration_s=1.5)
        m4a_1 = os.path.join(self.tmpdir, 'legacy_1.m4a')
        m4a_2 = os.path.join(self.tmpdir, 'legacy_2.m4a')
        _make_m4a(self.ffmpeg, wav_path, m4a_1, '2026-12-05T11:00:00Z')
        _make_m4a(self.ffmpeg, wav_path, m4a_2, '2026-12-05T11:00:30Z')

        # Create a legacy schema without pcm_sha256 on media
        con_old = sqlite3.connect(self.db_path)
        con_old.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE devices (device_id TEXT PRIMARY KEY, label TEXT NOT NULL, kind TEXT NOT NULL,
                                  created_at_ms INTEGER NOT NULL);
            CREATE TABLE clock_observations (obs_id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
                                              at_utc_ms INTEGER NOT NULL, offset_ms INTEGER NOT NULL,
                                              uncertainty_ms INTEGER NOT NULL, method TEXT NOT NULL, detail_json TEXT);
            CREATE TABLE ingest_batches (batch_id TEXT PRIMARY KEY, source_adapter TEXT NOT NULL,
                                          device_id TEXT NOT NULL, ingested_at_ms INTEGER NOT NULL,
                                          range_start_ms INTEGER, range_end_ms INTEGER,
                                          clock_offset_ms INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
                                          manifest_json TEXT, source_ref TEXT UNIQUE, error TEXT);
            CREATE TABLE media (media_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, device_id TEXT NOT NULL,
                                path TEXT NOT NULL, sha256 TEXT NOT NULL UNIQUE, bytes INTEGER NOT NULL,
                                duration_ms INTEGER NOT NULL, title TEXT, device_start_ms INTEGER,
                                start_source TEXT NOT NULL, start_ms INTEGER NOT NULL,
                                start_uncertainty_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL);
            CREATE TABLE l0_utterances (utterance_id TEXT PRIMARY KEY, source_adapter TEXT NOT NULL,
                                         device_id TEXT NOT NULL, ingest_batch_id TEXT, channel TEXT NOT NULL,
                                         start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, ts_precision TEXT NOT NULL,
                                         text_raw TEXT NOT NULL, text_clean TEXT NOT NULL, raw_speaker_id TEXT,
                                         speaker_ref TEXT NOT NULL DEFAULT 'spk:unknown', speaker_confidence REAL,
                                         speaker_provisional INTEGER NOT NULL DEFAULT 0, lang TEXT, emotion TEXT,
                                         audio_events_json TEXT NOT NULL DEFAULT '[]', tag_window_start_ms INTEGER,
                                         tag_window_end_ms INTEGER, audio_ref_json TEXT,
                                         audio_available INTEGER NOT NULL DEFAULT 1, updated_at_ms INTEGER NOT NULL);
            CREATE TABLE media_overlaps (media_id TEXT NOT NULL, other_source TEXT NOT NULL,
                                          overlap_start_ms INTEGER NOT NULL, overlap_end_ms INTEGER NOT NULL,
                                          lag_ms INTEGER NOT NULL, score REAL NOT NULL, detail_json TEXT,
                                          PRIMARY KEY (media_id, other_source));
            """
        )
        sha1 = ri.sha256_file(m4a_1)
        con_old.execute(
            "INSERT INTO ingest_batches VALUES ('bat_old', 'cf_inbox', 'iphone', 1000, 1000, 2500, 0, 'ready',"
            " '{}', 'cf:old', NULL)"
        )
        con_old.execute(
            "INSERT INTO media VALUES ('med_old', 'bat_old', 'iphone', ?, ?, 1000, 1500, 'Old', NULL,"
            " 'export_time_minus_duration', 1000, 86400000, 1000)",
            (m4a_1, sha1),
        )
        con_old.commit()
        con_old.close()

        con = ri.db()
        try:
            cols = {r['name'] for r in con.execute('PRAGMA table_info(media)')}
            self.assertIn('pcm_sha256', cols)
            bf = ri.backfill_pcm_sha256(con)
            self.assertEqual(bf, {'updated': 1, 'missing': []})
            pcm_val = con.execute("SELECT pcm_sha256 FROM media WHERE media_id='med_old'").fetchone()[0]
            self.assertTrue(pcm_val)
            with mock.patch.object(ri, 'asr', side_effect=AssertionError('asr must not run')):
                res = ri.ingest_file(
                    con, m4a_2, device_id='iphone', source_adapter='cf_inbox',
                    source_ref='cf:dup', title='Dup', upload_utc_ms=1796514000000,
                )
            self.assertIn('skipped', res)
            self.assertEqual(res['media_id'], 'med_old')
        finally:
            con.close()

    def test_media_overlaps_stores_measured_lag_ms(self) -> None:
        con = ri.db()
        try:
            con.execute(
                "INSERT INTO ingest_batches VALUES ('bat_m1', 'cf_inbox', 'iphone', 1000, 1000, 21000, 0, 'staged',"
                " '{}', 'cf:m1', NULL)"
            )
            con.execute(
                "INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms,"
                " title, device_start_ms, start_source, start_ms, start_uncertainty_ms, updated_at_ms)"
                " VALUES ('med_m1', 'bat_m1', 'iphone', 'x.m4a', 'sha_m1', 'pcm_m1', 100, 20000,"
                " 'Live Memo', 1796500000000, 'm4a:creation_time', 1796500000000, 2000, 1000)"
            )
            win_off = 21150
            con.execute(
                "INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method)"
                " VALUES ('win', 1796500000000, ?, 100, 'sntp:time.apple.com')",
                (win_off,),
            )
            con.commit()

            # Build 20s speech-like signal (varying amplitude) so envelope cross-correlation has a sharp peak
            rng = np.random.default_rng(42)
            t = np.linspace(0, 20.0, 20 * ri.SR, endpoint=False, dtype=np.float32)
            mod = 0.2 + 0.8 * (np.sin(2 * np.pi * 1.3 * t) > 0).astype(np.float32)
            samples = (mod * 0.2 * rng.standard_normal(len(t))).astype(np.float32)
            memo_env = ri.envelope(samples)

            # Uncalibrated live memo searches from lo = start_ms - (30_000 + dur_ms=20_000) = start_ms - 50_000.
            # Place memo at 5020 frames (50.20s) into win_env so matched UTC is start_ms + 200ms.
            win_env = np.full(len(memo_env) + 7000, -7.0, dtype=np.float32)
            win_env[5020: 5020 + len(memo_env)] = memo_env
            cov = np.ones(len(win_env), dtype=bool)

            with (
                mock.patch.object(ri, 'win_mic_envelope', return_value=(win_env, cov, 2)),
                mock.patch.object(ri, 'asr', return_value={'text': 'aligned line'}),
            ):
                res = ri._process(
                    con, 'bat_m1', 'med_m1', 'x.m4a', 'iphone', 'cf_inbox', 'live',
                    1796500000000, 'm4a:creation_time', 1796500000000, 2000, 20000,
                    samples=samples, dev_off=0,
                )
            self.assertEqual(res['start_source'], 'audio_match:win_mic')
            ov = con.execute("SELECT * FROM media_overlaps WHERE media_id='med_m1'").fetchone()
            self.assertIsNotNone(ov)
            self.assertEqual(ov['lag_ms'], win_off + 200)
            self.assertEqual(ov['overlap_start_ms'], 1796500000200)
            self.assertEqual(ov['overlap_end_ms'], 1796500020200)
            self.assertTrue(json.loads(ov['detail_json'])['accepted'])
        finally:
            con.close()

    def _seed_query_db(self) -> tuple[int, int]:
        con = ri.db()
        try:
            # 2026-12-05T04:00:00Z = 2026-12-05 12:00:00 +08:00
            t0 = int(dt.datetime(2026, 12, 5, 4, 0, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
            t1 = t0 + 3_600_000  # 05:00Z / 13:00+08
            con.execute(
                "INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method)"
                " VALUES ('win', ?, 21000, 100, 'sntp:time.apple.com')",
                (t0,),
            )
            con.execute(
                "INSERT INTO ingest_batches VALUES ('bat_cal', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready',"
                " '{}', 'cf:cal', NULL)",
                (t0, t0, t0 + 60_000),
            )
            con.execute(
                "INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms,"
                " title, device_start_ms, start_source, start_ms, start_uncertainty_ms, updated_at_ms)"
                " VALUES ('med_cal', 'bat_cal', 'iphone', 'cal.m4a', 'sha_cal', 'pcm_cal', 100, 60000,"
                " 'Calibrated Memo', ?, 'audio_match:win_mic', ?, 130, ?)",
                (t0, t0, t0),
            )
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel,"
                " start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms)"
                " VALUES ('utt_cal_1', 'cf_inbox', 'iphone', 'bat_cal', 'mic', ?, ?, 'exact',"
                " 'hello alpha', 'hello alpha', '{\"media_id\": \"med_cal\"}', ?)",
                (t0 + 1000, t0 + 5000, t0),
            )

            con.execute(
                "INSERT INTO ingest_batches VALUES ('bat_est', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready',"
                " '{}', 'cf:est', NULL)",
                (t1, t1, t1 + 60_000),
            )
            con.execute(
                "INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms,"
                " title, device_start_ms, start_source, start_ms, start_uncertainty_ms, updated_at_ms)"
                " VALUES ('med_est', 'bat_est', 'iphone', 'est.m4a', 'sha_est', 'pcm_est', 100, 60000,"
                " 'Estimated Export', NULL, 'export_time_minus_duration', ?, 86400000, ?)",
                (t1, t1),
            )
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel,"
                " start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms)"
                " VALUES ('utt_est_1', 'cf_inbox', 'iphone', 'bat_est', 'mic', ?, ?, 'exact',"
                " 'secret beta', 'secret beta', '{\"media_id\": \"med_est\"}', ?)",
                (t1 + 2000, t1 + 6000, t1),
            )
            con.execute(
                "INSERT INTO ingest_batches VALUES ('bat_up', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready',"
                " '{}', 'cf:up', NULL)",
                (t1 + 120_000, t1 + 120_000, t1 + 180_000),
            )
            con.execute(
                "INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms,"
                " title, device_start_ms, start_source, start_ms, start_uncertainty_ms, updated_at_ms)"
                " VALUES ('med_up', 'bat_up', 'iphone', 'up.m4a', 'sha_up', 'pcm_up', 100, 60000,"
                " 'Estimated Upload', NULL, 'upload_minus_duration', ?, 86400000, ?)",
                (t1 + 120_000, t1 + 120_000),
            )
            con.execute(
                "INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel,"
                " start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms)"
                " VALUES ('utt_up_1', 'cf_inbox', 'iphone', 'bat_up', 'mic', ?, ?, 'exact',"
                " 'gamma upload', 'gamma upload', '{\"media_id\": \"med_up\"}', ?)",
                (t1 + 122_000, t1 + 125_000, t1 + 120_000),
            )
            con.commit()
            return t0, t1
        finally:
            con.close()

    def test_timeline_tz_titles_and_estimated_flags(self) -> None:
        self._seed_query_db()
        from_iso = '2026-12-05T00:00:00Z'
        to_iso = '2026-12-05T12:00:00Z'

        # Default display TZ (+08:00): t0 (04:00Z) should appear as 12:00:01
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ri.main(['reeng_ingest.py', 'timeline', from_iso, to_iso, '--no-live'])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn('2026-12-05 12:00:01.000', out)
        self.assertIn('med_cal "Calibrated Memo"', out)
        self.assertIn('med_est "Estimated Export"', out)
        self.assertIn('med_up "Estimated Upload"', out)
        self.assertIn('ESTIMATED:export_time_minus_duration', out)
        self.assertIn('ESTIMATED:upload_minus_duration', out)

        # --tz utc should render 04:00:01; --tz local should succeed
        buf_utc = io.StringIO()
        with contextlib.redirect_stdout(buf_utc):
            ri.main(['reeng_ingest.py', 'timeline', from_iso, to_iso, '--tz', 'utc', '--no-live'])
        self.assertIn('2026-12-05 04:00:01.000', buf_utc.getvalue())

        buf_local = io.StringIO()
        with contextlib.redirect_stdout(buf_local):
            rc_local = ri.main(['reeng_ingest.py', 'timeline', from_iso, to_iso, '--tz', 'local', '--no-live'])
        self.assertEqual(rc_local, 0)
        self.assertIn('med_cal', buf_local.getvalue())

        # --exclude-estimated drops both estimated rows
        buf_ex = io.StringIO()
        with contextlib.redirect_stdout(buf_ex):
            ri.main(['reeng_ingest.py', 'timeline', from_iso, to_iso, '--exclude-estimated', '--no-live'])
        self.assertIn('med_cal', buf_ex.getvalue())
        self.assertNotIn('med_est', buf_ex.getvalue())
        self.assertNotIn('med_up', buf_ex.getvalue())

        # --only-estimated keeps only estimated rows
        buf_only = io.StringIO()
        with contextlib.redirect_stdout(buf_only):
            ri.main(['reeng_ingest.py', 'timeline', from_iso, to_iso, '--only-estimated', '--no-live'])
        self.assertNotIn('med_cal', buf_only.getvalue())
        self.assertIn('med_est', buf_only.getvalue())
        self.assertIn('med_up', buf_only.getvalue())

        # Conflicting flags return exit code 2
        with contextlib.redirect_stderr(io.StringIO()):
            rc_err = ri.main([
                'reeng_ingest.py', 'timeline', from_iso, to_iso,
                '--exclude-estimated', '--only-estimated', '--no-live',
            ])
        self.assertEqual(rc_err, 2)

    def test_retry_after_failed_or_interrupted_ingest(self) -> None:
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            self.skipTest('ffmpeg/ffprobe not installed')
        m4a_a = os.path.join(self.tmpdir, 'a.m4a')
        m4a_b = os.path.join(self.tmpdir, 'b.m4a')
        _make_m4a(self.ffmpeg, self._write_test_wav('a.wav', 2.0), m4a_a, '2026-12-05T10:00:00Z')
        _make_m4a(self.ffmpeg, self._write_test_wav('b.wav', 2.4), m4a_b, '2026-12-05T11:00:00Z')
        con = ri.db()
        try:
            # a failed ingest leaves a 'failed' batch holding the source_ref; the retry must not hit UNIQUE
            with mock.patch.object(ri, 'asr', side_effect=RuntimeError('asr down')), \
                    self.assertRaises(RuntimeError):
                ri.ingest_file(con, m4a_a, source_adapter='cf_inbox', source_ref='cf:a', upload_utc_ms=1796513880000)
            with mock.patch.object(ri, 'asr', return_value={'text': 'line'}):
                res = ri.ingest_file(con, m4a_a, source_adapter='cf_inbox', source_ref='cf:a',
                                     upload_utc_ms=1796513880000)
            self.assertIn('media_id', res)
            failed = con.execute("SELECT source_ref, error FROM ingest_batches WHERE status='failed'").fetchone()
            self.assertIsNone(failed['source_ref'])
            self.assertIn('[was cf:a]', failed['error'])

            # a crash mid-ingest leaves a 'staged' batch + media row with the same audio
            with mock.patch.object(ri, '_process', side_effect=RuntimeError('killed')), \
                    mock.patch.object(ri, 'purge_batch'), self.assertRaises(RuntimeError):
                ri.ingest_file(con, m4a_b, source_adapter='cf_inbox', source_ref='cf:b', upload_utc_ms=1796517480000)
            staged = con.execute("SELECT batch_id FROM ingest_batches WHERE status='staged'").fetchone()
            self.assertIsNotNone(staged)
            # still fresh: it may be running in another process -> retry later, nothing is touched
            with mock.patch.object(ri, 'asr', return_value={'text': 'line'}), \
                    self.assertRaisesRegex(ri.IngestBusy, 'being ingested right now'):
                ri.ingest_file(con, m4a_b, source_adapter='cf_inbox', source_ref='cf:b2', upload_utc_ms=1796517480000)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ingest_batches WHERE status='staged'").fetchone()[0], 1)
            # old enough to be an interrupted run: cleaned up, and the recording is ingested
            con.execute('UPDATE ingest_batches SET ingested_at_ms=ingested_at_ms-? WHERE batch_id=?',
                        (ri.STAGED_STALE_MS + 1, staged['batch_id']))
            con.commit()
            with mock.patch.object(ri, 'asr', return_value={'text': 'line'}):
                res = ri.ingest_file(con, m4a_b, source_adapter='cf_inbox', source_ref='cf:b',
                                     upload_utc_ms=1796517480000)
            self.assertIn('media_id', res)
            old = con.execute('SELECT status, source_ref FROM ingest_batches WHERE batch_id=?',
                              (staged['batch_id'],)).fetchone()
            self.assertEqual((old['status'], old['source_ref']), ('failed', None))
            self.assertEqual(con.execute("SELECT COUNT(*) FROM ingest_batches WHERE status='ready'").fetchone()[0], 2)
            self.assertEqual(con.execute('SELECT COUNT(*) FROM media').fetchone()[0], 2)
        finally:
            con.close()

    def test_estimated_filters_apply_before_limit(self) -> None:
        t0 = 1796500000000
        con = ri.db()
        try:
            def media(mid, src, start):
                bid = 'bat_' + mid
                con.execute("INSERT INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, status) "
                            "VALUES (?, 'cf_inbox', 'iphone', ?, 'ready')", (bid, t0))
                con.execute('INSERT INTO media (media_id, batch_id, device_id, path, sha256, bytes, duration_ms, '
                            "start_source, start_ms, start_uncertainty_ms, updated_at_ms) "
                            "VALUES (?, ?, 'iphone', 'x', ?, 1, 1000, ?, ?, 0, 0)", (mid, bid, mid, src, start))
                return bid

            exact = media('med_exact', 'audio_match:win_mic', t0)
            est = media('med_est', 'export_time_minus_duration', t0 + 500_000)
            rows = [(f'u{i}', exact, t0 + i * 1000, 'early') for i in range(120)]
            rows.append(('u_est', est, t0 + 500_000, 'late'))
            con.executemany("INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, "
                            "channel, start_ms, end_ms, ts_precision, text_raw, text_clean, updated_at_ms) "
                            "VALUES (?, 'cf_inbox', 'iphone', ?, 'mic', ?, ?+500, 'exact', ?, ?, 0)",
                            [(u, b, st, st, tx, tx) for u, b, st, tx in rows])
            con.commit()
        finally:
            con.close()
        con_ro = rq.open_ro(self.db_path)
        try:
            only = rq.query_timeline(con_ro, t0, t0 + 3_600_000, only_estimated=True, limit=10)
            self.assertEqual([i['utterance_id'] for i in only['items']], ['u_est'])
            self.assertEqual(rq.query_search(con_ro, 'late', only_estimated=True, limit=5)['count'], 1)
            newest = rq.query_search(con_ro, 'early', limit=3)
            self.assertEqual([i['utterance_id'] for i in newest['items']], ['u117', 'u118', 'u119'])
            excl = rq.query_timeline(con_ro, t0, t0 + 3_600_000, exclude_estimated=True, limit=200)
            self.assertEqual(len(excl['items']), 120)
        finally:
            con_ro.close()

    def _fake_batch(self, con, bid, status, age_ms, sha, pcm, source_ref=None, error=None):
        t = ri.now_ms() - age_ms
        con.execute('INSERT INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, status, '
                    "source_ref, error) VALUES (?, 'cf_inbox', 'iphone', ?, ?, ?, ?)",
                    (bid, t, status, source_ref, error))
        con.execute('INSERT INTO media (media_id, batch_id, device_id, path, sha256, pcm_sha256, bytes, duration_ms, '
                    "start_source, start_ms, start_uncertainty_ms, updated_at_ms) "
                    "VALUES (?, ?, 'iphone', ?, ?, ?, 1, 1000, 'user_hint', ?, 0, ?)",
                    ('med_' + bid, bid, os.path.join(self.tmpdir, 'gone_' + bid), sha, pcm, t, t))
        con.commit()

    def test_a_typed_date_without_a_year_is_never_in_the_future(self) -> None:
        tz = dt.timezone(dt.timedelta(hours=8))

        def at(*args: int) -> int:
            return int(dt.datetime(*args, tzinfo=tz).timestamp() * 1000)

        new_year = at(2027, 1, 1, 12, 0)
        self.assertEqual(ri.parse_hint('12-03 09:00', new_year), at(2026, 12, 3, 9, 0))
        self.assertEqual(ri.parse_hint('01-01 11:59', new_year), at(2027, 1, 1, 11, 59))
        self.assertEqual(ri.parse_hint('01-01 12:01', new_year), at(2026, 1, 1, 12, 1))
        self.assertEqual(ri.parse_hint('2027-12-03 09:00', new_year), at(2027, 12, 3, 9, 0))
        self.assertEqual(ri.parse_hint('12-03 09:00', at(2026, 12, 30, 12, 0)), at(2026, 12, 3, 9, 0))
        self.assertIsNone(ri.parse_hint('02-29 09:00', at(2028, 2, 28, 12, 0)))

    def test_a_recording_of_an_older_day_gets_scenes_there(self) -> None:
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            self.skipTest('ffmpeg/ffprobe not installed')
        tz = dt.timezone(dt.timedelta(hours=8))

        def ms(day: int, hour: int = 12, minute: int = 0) -> int:
            return int(dt.datetime(2026, 12, day, hour, minute, tzinfo=tz).timestamp() * 1000)

        def tick() -> list[tuple]:
            ri.sem_worker.schedule_l1_windows(con)
            ri.sem_worker.run_worker_once(con, allow_llm=False, pending_dir=self.tmpdir)
            return [tuple(r) for r in con.execute(
                'SELECT s.scene_id, s.primary_date, s.start_ms - u.start_ms FROM l1_scenes s '
                'JOIN l1_scene_utterances USING (scene_id) '
                "JOIN l0_utterances u USING (utterance_id) WHERE u.source_adapter = 'cf_inbox' "
                "AND s.lifecycle != 'tombstoned'")]

        con = ri.db()
        try:
            # Two newer days with speech: these are the ones the tick looks at by itself
            con.execute("INSERT OR IGNORE INTO devices VALUES ('win', 'WIN', 'desktop', 0)")
            for day in (9, 10):
                con.execute(
                    'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, start_ms, end_ms, '
                    'ts_precision, '
                    "text_raw, text_clean, updated_at_ms) VALUES (?, 'desktop_win', 'win', 'mic', ?, ?, 'exact', "
                    "'开会', '开会', 0)",
                    (f'sp:{day}', ms(day), ms(day) + 5000))
            con.commit()
            seg = {
                'start': 0.1,
                'end': 1.9,
                'text': '报价单今天发出去',
                'tag_window_start_ms': 0,
                'tag_window_end_ms': 2000,
            }
            with mock.patch.object(ri, 'asr', return_value={'text': seg['text'], 'segments': [seg]}), \
                 mock.patch.object(ri.rdi, 'model_available', return_value=False):
                ri.ingest_file(
                    con, self._write_test_wav('old.wav', 2.0), 'iphone', 'cf_inbox', 'cf:old', upload_utc_ms=ms(4)
                )
            [(first, date, off)] = tick()
            self.assertEqual((date, off), ('2026-12-04', 0))

            # Moved to another day: the old scene goes, although nothing is left of its day
            ri.retime(con, 'cf:old', '12-03 09:00')
            [(moved, date, off)] = tick()
            self.assertEqual((date, off), ('2026-12-03', 0))
            self.assertEqual(
                con.execute('SELECT lifecycle FROM l1_scenes WHERE scene_id = ?', (first,)).fetchone()[0], 'tombstoned'
            )

            # Moved within the day: the same scene at its new time
            ri.retime(con, 'cf:old', '12-03 11:30')
            self.assertEqual(tick(), [(moved, '2026-12-03', 0)])
            row = con.execute('SELECT * FROM l0_utterances WHERE source_adapter = ?', ('cf_inbox',)).fetchone()
            self.assertLessEqual(row['tag_window_start_ms'], row['start_ms'])
            self.assertLess(row['start_ms'] - row['tag_window_start_ms'], 2000)
        finally:
            con.close()

    def test_unfinished_ingest_edge_cases(self) -> None:
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            self.skipTest('ffmpeg/ffprobe not installed')
        m4a = os.path.join(self.tmpdir, 'c.m4a')
        _make_m4a(self.ffmpeg, self._write_test_wav('c.wav', 2.2), m4a, '2026-12-05T12:00:00Z')
        pcm = ri.sha256_pcm(ri.decode(m4a))
        old = ri.STAGED_STALE_MS + 60_000
        con = ri.db()
        try:
            # same audio held by an interrupted batch (first) and a finished one: it is a duplicate, skip it
            self._fake_batch(con, 'bat_stale', 'staged', old, 'sha_stale', pcm)
            self._fake_batch(con, 'bat_ready', 'ready', 0, 'sha_ready', pcm, source_ref='cf:r')
            with mock.patch.object(ri, 'asr', side_effect=AssertionError('must be skipped')):
                res = ri.ingest_file(con, m4a, source_adapter='cf_inbox', source_ref='cf:c',
                                     upload_utc_ms=1796520000000)
            self.assertEqual(res.get('media_id'), 'med_bat_ready')
            # a finished batch is never "unblocked": its source_ref stays
            self.assertTrue(ri._unblock(con, 'bat_ready'))
            self.assertEqual(con.execute("SELECT source_ref FROM ingest_batches WHERE batch_id='bat_ready'")
                             .fetchone()[0], 'cf:r')

            # a failed batch that still holds a media row with this file's sha: cleaned up, the retry goes through
            con.execute('DELETE FROM media')
            con.execute('DELETE FROM ingest_batches')
            con.commit()
            self._fake_batch(con, 'bat_failed', 'failed', 0, ri.sha256_file(m4a), None, source_ref='cf:c',
                             error='asr down')
            with mock.patch.object(ri, 'asr', return_value={'text': 'line'}):
                res = ri.ingest_file(con, m4a, source_adapter='cf_inbox', source_ref='cf:c',
                                     upload_utc_ms=1796520000000)
            self.assertIn('media_id', res)
            f = con.execute(
                "SELECT status, source_ref, error FROM ingest_batches WHERE batch_id='bat_failed'").fetchone()
            self.assertEqual((f['status'], f['source_ref']), ('failed', None))
            self.assertEqual(f['error'], 'asr down [was cf:c]')

            # retrying from the stored copy itself: the interrupted batch is purged, but not the file being read
            dest = con.execute('SELECT path FROM media').fetchone()[0]
            bid = con.execute("SELECT batch_id FROM ingest_batches WHERE status='ready'").fetchone()[0]
            con.execute("UPDATE ingest_batches SET status='staged', ingested_at_ms=? WHERE batch_id=?",
                        (ri.now_ms() - old, bid))
            con.commit()
            with mock.patch.object(ri, 'asr', return_value={'text': 'line'}):
                res = ri.ingest_file(con, dest, source_adapter='cf_inbox', source_ref='cf:c2',
                                     upload_utc_ms=1796520000000)
            self.assertIn('media_id', res)
            self.assertTrue(os.path.exists(dest))

            # the same retry, but transcription fails: the cleanup must not delete the file being ingested
            bid = con.execute("SELECT batch_id FROM ingest_batches WHERE status='ready'").fetchone()[0]
            con.execute("UPDATE ingest_batches SET status='staged', ingested_at_ms=? WHERE batch_id=?",
                        (ri.now_ms() - old, bid))
            con.commit()
            with mock.patch.object(ri, 'asr', side_effect=RuntimeError('asr down')), self.assertRaises(RuntimeError):
                ri.ingest_file(con, dest, source_adapter='cf_inbox', source_ref='cf:c3', upload_utc_ms=1796520000000)
            self.assertTrue(os.path.exists(dest))
            # another form of the same path is the same file
            rel = os.path.relpath(dest)
            self.assertTrue(ri._same_path(rel, os.path.join(os.path.dirname(dest), '..',
                                                            os.path.basename(os.path.dirname(dest)),
                                                            os.path.basename(dest))))

            # staged_busy: fresh staged -> busy; old staged -> not
            self._fake_batch(con, 'bat_busy', 'staged', 0, 'sha_busy', None, source_ref='cf:busy')
            self._fake_batch(con, 'bat_dead', 'staged', old, 'sha_dead', None, source_ref='cf:dead')
            self.assertTrue(ri.staged_busy(con, 'cf:busy'))
            self.assertFalse(ri.staged_busy(con, 'cf:dead'))

            # a caller's open transaction is refused, not committed behind its back
            con.execute("INSERT INTO settings (key, value) VALUES ('pending', '1')")
            with self.assertRaisesRegex(RuntimeError, 'no open transaction'):
                ri.ingest_file(con, m4a, source_adapter='cf_inbox', source_ref='cf:dead',
                               upload_utc_ms=1796520000000)
            con.rollback()
            self.assertIsNone(con.execute("SELECT 1 FROM settings WHERE key='pending'").fetchone())
            # also for a brand-new recording (no earlier batch to unblock)
            con.execute("INSERT INTO settings (key, value) VALUES ('pending', '1')")
            with self.assertRaisesRegex(RuntimeError, 'no open transaction'):
                ri.ingest_file(con, m4a, source_adapter='cf_inbox', source_ref='cf:brand-new',
                               upload_utc_ms=1796520000000)
            con.rollback()
            self.assertIsNone(con.execute("SELECT 1 FROM settings WHERE key='pending'").fetchone())

            # a failure before the batch is registered leaves no transaction (and no write lock) behind
            with mock.patch.object(ri, 'probe', side_effect=RuntimeError('ffprobe failed')), \
                    self.assertRaises(RuntimeError):
                ri.ingest_file(con, self._write_test_wav('d.wav', 1.7), source_ref='cf:d',
                               upload_utc_ms=1796520000000)
            self.assertFalse(con.in_transaction)
        finally:
            con.close()

    def test_status_without_reeng_data_refuses_to_start_an_empty_database(self) -> None:
        # A deployment whose scheduled task lost REENG_DATA must fail loudly, not carry on with a new empty
        # database in the fallback directory; with REENG_DATA set, a new directory does start a database.
        home = os.path.join(self.tmpdir, 'home')
        os.makedirs(home)
        env = {k: v for k, v in os.environ.items() if k not in ('REENG_DATA', 'RECALL_DATA')}
        env.update(HOME=home, USERPROFILE=home)
        script = os.path.join(_HERE, 'reeng_ingest.py')
        r = subprocess.run([sys.executable, script, 'status'], env=env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('REENG_DATA is not set', r.stderr)
        self.assertFalse(os.path.exists(os.path.join(home, 'reeng-data', 'reeng.db')))

        data = os.path.join(self.tmpdir, 'new-data')
        r = subprocess.run([sys.executable, script, 'status'], env={**env, 'REENG_DATA': data},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        status = json.loads(r.stdout)
        self.assertEqual(status['paths']['db'], os.path.join(data, 'reeng.db'))
        self.assertTrue(os.path.exists(os.path.join(data, 'reeng.db')))

    def test_missing_optional_models_are_skipped_and_named(self) -> None:
        # Speaker and OCR models are optional: their steps skip and exit 0, but the log, the warning and
        # `status` must say which model is missing and which variable sets it
        data = os.path.join(self.tmpdir, 'models-missing')
        os.makedirs(data)
        speaker = os.path.join(self.tmpdir, 'nowhere', 'campplus.onnx')
        env = {**os.environ, 'REENG_DATA': data, 'REENG_SPEAKER_MODEL': speaker,
               'REENG_OCR_MODEL_DIR': os.path.join(self.tmpdir, 'nowhere', 'rapidocr')}
        script = os.path.join(_HERE, 'reeng_ingest.py')

        def run(*args):
            r = subprocess.run([sys.executable, script, *args], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr

        status, err = run('status')
        self.assertIn('speaker_model', status['models_missing'])
        self.assertEqual(status['paths']['speaker_model'], speaker)
        self.assertIn('set REENG_SPEAKER_MODEL', err)

        res, err = run('diarize-backfill')
        self.assertEqual(res['skipped'], 'camplus_unavailable')
        self.assertIn(speaker, res['missing'])
        self.assertIn('diarize-backfill skipped', err)
        self.assertIn('REENG_SPEAKER_MODEL', err)

        res, err = run('ocr-enrich')
        if res.get('skipped') == 'rapidocr_unavailable':    # RapidOCR not installed here (it is optional)
            self.assertIn('REENG_OCR_MODEL_DIR', res['missing'])
            self.assertIn('ocr-enrich skipped', err)
        with open(os.path.join(data, 'logs', 'ingest.log'), encoding='utf-8') as f:
            self.assertIn('set REENG_SPEAKER_MODEL', f.read())

    def test_gateways_refuse_to_serve_a_missing_database(self) -> None:
        # Serving /health and empty answers off a missing database would hide a wrong REENG_DATA
        data = os.path.join(self.tmpdir, 'no-db')
        os.makedirs(data)
        env = {**os.environ, 'REENG_DATA': data, 'REENG_MCP_TOKEN': 'ingest-test-token'}
        script = os.path.join(_HERE, 'reeng_ingest.py')
        for args in (['mcp-serve', '--port', '0'], ['realtime-serve', '--port', '0']):
            r = subprocess.run([sys.executable, script, *args], env=env, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn('ReEng database not found', r.stderr, args)
        self.assertFalse(os.path.exists(os.path.join(data, 'reeng.db')))

    def test_gateways_refuse_to_start_without_a_token(self) -> None:
        # 127.0.0.1 is no exception: a tunnel or proxy in front of the port makes loopback requests come from anywhere
        data = os.path.join(self.tmpdir, 'no-token')
        os.makedirs(data)
        env = {k: v for k, v in os.environ.items() if k not in ('REENG_MCP_TOKEN', 'RECALL_MCP_TOKEN')}
        env['REENG_DATA'] = data
        script = os.path.join(_HERE, 'reeng_ingest.py')
        removed_flag = '--' + '-'.join(('insecure', 'no', 'auth'))  # in parts: a repo search for it finds no use
        for cmd in ('mcp-serve', 'realtime-serve'):
            r = subprocess.run(
                [sys.executable, script, cmd, '--host', '127.0.0.1', '--port', '0'],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r.returncode, 2, cmd)
            self.assertIn('REENG_MCP_TOKEN=<token>', r.stderr, cmd)
            self.assertIn('Authorization: Bearer <token>', r.stderr, cmd)
            self.assertNotIn('Traceback', r.stderr, cmd)
            r = subprocess.run(
                [sys.executable, script, cmd, removed_flag, '--port', '0'],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r.returncode, 2, cmd)
            self.assertIn(f'unrecognized arguments: {removed_flag}', r.stderr, cmd)


if __name__ == '__main__':
    unittest.main()
