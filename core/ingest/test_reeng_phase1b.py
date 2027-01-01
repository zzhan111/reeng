"""Unit tests for Phase 1B: SenseVoice verbose_json tags, RapidOCR enrichment, and CAM++ diarization."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT_REPO = os.path.abspath(os.path.join(_HERE, '..', '..'))
for _p in (_HERE, os.path.abspath(os.path.join(_HERE, '..'))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import reeng_diarize as rdi
import reeng_fts as rfts
import reeng_ingest as ri
import reeng_ocr as rocr
import reeng_query as rq
import screen_source as ssrc


def _load_win_asr_server(silero_gate: types.ModuleType | None | str = 'disabled'):
    """Load adapters/win_asr/server.py with stubbed optional runtime packages for off-WIN unit tests.

    silero_gate: 'disabled' sets ASR_DISABLE_SILERO_GATE=1; None makes `import silero_gate` fail as if it were
    not installed; a module stands in for it.
    """
    stubs: dict[str, types.ModuleType | None] = {}
    env = {k: v for k, v in os.environ.items() if k != 'ASR_DISABLE_SILERO_GATE'}
    if silero_gate == 'disabled':
        env['ASR_DISABLE_SILERO_GATE'] = '1'
    else:
        stubs['silero_gate'] = silero_gate

    class _DummyResp:
        def __init__(self, body, status_code=200):
            self.body = body
            self.status_code = status_code

    class _DummyFastAPI:
        def __init__(self, **kw):
            self.routes = {}

        def on_event(self, _ev):
            return lambda fn: fn

        def get(self, path):
            def dec(fn):
                self.routes[('GET', path)] = fn
                return fn
            return dec

        def post(self, path):
            def dec(fn):
                self.routes[('POST', path)] = fn
                return fn
            return dec

    if 'fastapi' not in sys.modules:
        fa = types.ModuleType('fastapi')
        fa.FastAPI = _DummyFastAPI
        fa.File = lambda d=None: d
        fa.Form = lambda d=None: d
        fa.UploadFile = object
        fa.HTTPException = RuntimeError
        far = types.ModuleType('fastapi.responses')
        far.JSONResponse = lambda data: _DummyResp(data)
        far.PlainTextResponse = lambda data: _DummyResp(data)
        fa.responses = far
        stubs['fastapi'] = fa
        stubs['fastapi.responses'] = far

    for name in ('av', 'soundfile', 'uvicorn', 'sherpa_onnx'):
        if name not in sys.modules:
            m = types.ModuleType(name)
            if name == 'sherpa_onnx':
                m.OfflineRecognizer = object
            stubs[name] = m

    mod_name = 'win_asr_server_test_mod'
    server_path = os.path.join(_ROOT_REPO, 'adapters', 'win_asr', 'server.py')
    spec = importlib.util.spec_from_file_location(mod_name, server_path)
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs), mock.patch.dict(os.environ, env, clear=True):
        assert spec and spec.loader
        spec.loader.exec_module(mod)
    return mod


class _FakeResult:
    def __init__(
        self, text, lang='<|zh|>', emotion='<|EMO_UNKNOWN|>', event='<|Speech|>', tokens=None, timestamps=None
    ):
        self.text = text
        self.lang = lang
        self.emotion = emotion
        self.event = event
        self.tokens = tokens or []
        self.timestamps = timestamps or []


class _FakeStream:
    def __init__(self, result):
        self.result = result
        self.samples = None

    def accept_waveform(self, _sr, seg):
        self.samples = seg

    def input_finished(self):
        pass


class _FakeRecognizer:
    def __init__(self, results):
        self._results = list(results)
        self._idx = 0

    def create_stream(self):
        r = self._results[min(self._idx, len(self._results) - 1)]
        self._idx += 1
        return _FakeStream(r)

    def decode_stream(self, _stream):
        pass


class Phase1BServerAndIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_p1b_asr_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.cfg_path = os.path.join(self.tmpdir, 'config.json')
        self.media_dir = os.path.join(self.tmpdir, 'media')
        self.inbox_dir = os.path.join(self.tmpdir, 'inbox')
        self.log_path = os.path.join(self.tmpdir, 'logs', 'ingest.log')
        with open(self.cfg_path, 'w', encoding='utf-8') as f:
            json.dump({'reference_clock': 'utc', 'overlap_min_speech_s': 15}, f)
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

    def test_win_asr_tags_multichunk_and_backward_compat(self) -> None:
        srv = _load_win_asr_server()
        # 31s audio -> two chunks (28s + 3s)
        samples = np.ones(31 * srv.TARGET_SR, dtype=np.float32) * 0.1
        fake_rec = _FakeRecognizer([
            _FakeResult(
                '第一段内容',
                lang='<|zh|>',
                emotion='<|HAPPY|>',
                event='<|Speech|>',
                tokens=['第', '一', '段'],
                timestamps=[0.4, 0.8, 1.2],
            ),
            _FakeResult(
                'second segment',
                lang='<|en|>',
                emotion='<|EMO_UNKNOWN|>',
                event='<|BGM|>',
                tokens=['second', 'segment'],
                timestamps=[0.2, 0.9],
            ),
        ])
        detail = srv.transcribe_samples_detailed(samples, recognizer=fake_rec, gate=None)
        self.assertEqual(detail['text'], '第一段内容 second segment')
        self.assertEqual(detail['language'], 'zh')
        self.assertEqual(detail['emotion'], 'HAPPY')
        self.assertEqual(detail['audio_events'], ['BGM'])
        self.assertEqual(len(detail['segments']), 2)
        self.assertEqual(detail['segments'][0]['tag_window_start_ms'], 0)
        self.assertEqual(detail['segments'][0]['tag_window_end_ms'], 28000)
        self.assertEqual(detail['segments'][1]['tag_window_start_ms'], 28000)
        self.assertEqual(detail['segments'][1]['tag_window_end_ms'], 31000)
        # Second chunk timestamps shifted by +28s
        self.assertAlmostEqual(detail['segments'][1]['timestamps'][0], 28.2, places=3)
        self.assertGreaterEqual(detail['segments'][1]['start'], 28.2)

        # Silero gate rejection returns empty text & segments
        gate = mock.Mock()
        gate.test.return_value = 'rejected'
        rej = srv.transcribe_samples_detailed(samples, recognizer=fake_rec, gate=gate)
        self.assertEqual(rej['text'], '')
        self.assertEqual(rej['segments'], [])
        self.assertEqual(rej['gate_status'], 'rejected')

        # HTTP endpoint keeps json response format clean while verbose_json carries tags & segments
        class _DummyUpload:
            def __init__(self, payload_bytes):
                self._b = payload_bytes

            async def read(self):
                return self._b

        wav_payload = ri.wav_bytes(np.zeros(srv.TARGET_SR, dtype=np.float32))
        with mock.patch.object(srv, 'decode_audio_to_16k_mono', return_value=samples), \
             mock.patch.object(srv, 'transcribe_samples_detailed', return_value=detail):
            r_json = asyncio.run(srv.create_transcription(_DummyUpload(wav_payload), response_format='json'))
            self.assertEqual(set(r_json.body.keys()), {'text'})
            r_verb = asyncio.run(srv.create_transcription(_DummyUpload(wav_payload), response_format='verbose_json'))
            self.assertEqual(r_verb.body['language'], 'zh')
            self.assertEqual(r_verb.body['emotion'], 'HAPPY')
            self.assertEqual(r_verb.body['audio_events'], ['BGM'])
            self.assertEqual(len(r_verb.body['segments']), 2)

    def test_win_asr_starts_without_silero_gate_and_says_why(self) -> None:
        # A fresh install has no silero_gate module: the server must still load and transcribe, gate off
        no_gate_class = types.ModuleType('silero_gate')  # importable, but not the expected interface
        failing_init = types.ModuleType('silero_gate')  # importable, but Gate() raises (e.g. its model is missing)

        class _FailingGate:
            def __init__(self):
                raise FileNotFoundError('silero_vad.onnx not found')

        failing_init.Gate = _FailingGate
        cases = (
            (None, 'no silero_gate module'),
            (no_gate_class, 'cannot be imported'),
            (failing_init, 'failed to initialize (FileNotFoundError: silero_vad.onnx not found)'),
        )
        for gate, why in cases:
            with self.subTest(why=why):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    srv = _load_win_asr_server(silero_gate=gate)
                self.assertIsNone(srv._vad_gate)
                self.assertIn('Silero gate off', out.getvalue())
                self.assertIn(why, out.getvalue())
                self.assertEqual(srv.gate_status(), {'profile': 'disabled', 'worker_ready': False})
                rec = _FakeRecognizer([_FakeResult('你好')])
                res = srv.transcribe_samples_detailed(np.ones(srv.TARGET_SR, dtype=np.float32), recognizer=rec)
                self.assertEqual((res['text'], res['gate_status']), ('你好', 'disabled'))

    def test_win_asr_cpu_env_guards_before_silero_gate(self) -> None:
        observed: dict[str, str | None] = {}

        class _FakeGate:
            def __init__(self):
                observed['CUDA_VISIBLE_DEVICES'] = os.environ.get('CUDA_VISIBLE_DEVICES')
                observed['ORT_DISABLE_CUDA'] = os.environ.get('ORT_DISABLE_CUDA')

        sg_mod = types.ModuleType('silero_gate')
        sg_mod.Gate = _FakeGate

        stubs: dict[str, types.ModuleType] = {'silero_gate': sg_mod}
        for name in ('fastapi', 'fastapi.responses', 'av', 'soundfile', 'uvicorn', 'sherpa_onnx'):
            if name not in sys.modules:
                m = types.ModuleType(name)
                if name == 'fastapi':
                    class _FA:
                        def __init__(self, **_kw): pass
                        def on_event(self, _e): return lambda fn: fn
                        def get(self, _p): return lambda fn: fn
                        def post(self, _p): return lambda fn: fn
                    m.FastAPI = _FA
                    m.File = lambda d=None: d
                    m.Form = lambda d=None: d
                    m.UploadFile = object
                    m.HTTPException = RuntimeError
                elif name == 'fastapi.responses':
                    m.JSONResponse = lambda d: d
                    m.PlainTextResponse = lambda d: d
                elif name == 'sherpa_onnx':
                    m.OfflineRecognizer = object
                stubs[name] = m

        env_clean = {
            k: v
            for k, v in os.environ.items()
            if k not in ('CUDA_VISIBLE_DEVICES', 'ORT_DISABLE_CUDA', 'ASR_DISABLE_SILERO_GATE')
        }
        server_path = os.path.join(_ROOT_REPO, 'adapters', 'win_asr', 'server.py')
        spec = importlib.util.spec_from_file_location('win_asr_server_env_guard_test', server_path)
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, stubs), mock.patch.dict(os.environ, env_clean, clear=True):
            assert spec and spec.loader
            spec.loader.exec_module(mod)
        self.assertEqual(observed.get('CUDA_VISIBLE_DEVICES'), '-1')
        self.assertEqual(observed.get('ORT_DISABLE_CUDA'), '1')

    def test_ingest_releases_sqlite_lock_during_asr_calls(self) -> None:
        # 5.0s WAV with two distinct speech bursts separated by 1.5s silence -> 2 speech_segments
        dur_s = 5.0
        t = np.linspace(0, dur_s, int(ri.SR * dur_s), endpoint=False, dtype=np.float32)
        env = np.full(len(t), 0.001, dtype=np.float32)
        env[(t >= 0.4) & (t <= 1.4)] = 0.25
        env[(t >= 2.9) & (t <= 4.1)] = 0.25
        samples = (env * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        wav_path = os.path.join(self.tmpdir, 'multiseg.wav')
        with open(wav_path, 'wb') as f:
            f.write(ri.wav_bytes(samples))

        con = ri.db()
        tx_states: list[bool] = []
        call_idx = 0

        def spy_asr(_wav):
            nonlocal call_idx
            call_idx += 1
            tx_states.append(bool(con.in_transaction))
            return {'text': f'第{call_idx}段语音'}

        try:
            with mock.patch.object(ri, 'asr', side_effect=spy_asr), \
                 mock.patch.object(rdi, 'model_available', return_value=False):
                res = ri.ingest_file(con, wav_path, 'iphone', 'cf_inbox', 'cf:multiseg1', upload_utc_ms=1765000000000)
            self.assertGreaterEqual(len(tx_states), 2)
            self.assertTrue(
                all(st is False for st in tx_states), f'Expected no open tx during ASR calls, got {tx_states}'
            )
            self.assertEqual(res['lines'], len(tx_states))
            self.assertFalse(con.in_transaction)
            bat = con.execute("SELECT status FROM ingest_batches WHERE source_ref='cf:multiseg1'").fetchone()
            self.assertEqual(bat['status'], 'ready')
        finally:
            con.close()

    def test_reeng_ingest_persists_verbose_tags_and_legacy_fallback(self) -> None:
        # 1. Verify legacy server payload fallback
        legacy = ri.parse_asr_response({'text': '兼容旧接口文本'}, 4.0)
        self.assertEqual(legacy['text'], '兼容旧接口文本')
        self.assertEqual(len(legacy['segments']), 1)
        self.assertFalse(legacy['segments'][0]['has_timestamps'])

        # 2. Verify ingest _process persists lang/emotion/audio_events/tag_window & token timestamps
        dur_s = 3.0
        t = np.linspace(0, dur_s, int(ri.SR * dur_s), endpoint=False, dtype=np.float32)
        env = np.where(t >= 0.6, 0.25, 0.001).astype(np.float32)
        samples = (env * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
        wav_path = os.path.join(self.tmpdir, 'memo.wav')
        with open(wav_path, 'wb') as f:
            f.write(ri.wav_bytes(samples))

        rich_payload = {
            'task': 'transcribe',
            'language': 'zh',
            'emotion': 'SURPRISED',
            'audio_events': ['Laughter'],
            'text': '明天下午三点对一下方案',
            'segments': [
                {
                    'id': 0,
                    'start': 0.2,
                    'end': 1.8,
                    'text': '明天下午三点对一下方案',
                    'lang': 'zh',
                    'emotion': 'SURPRISED',
                    'audio_events': ['Laughter'],
                    'tag_window_start_ms': 0,
                    'tag_window_end_ms': 2400,
                    'timestamps': [0.2, 0.5, 1.68],
                }
            ],
        }
        upload_ms = 1765000000000
        con = ri.db()
        try:
            with mock.patch.object(ri, 'asr', return_value=rich_payload), \
                 mock.patch.object(rdi, 'model_available', return_value=False):
                res = ri.ingest_file(con, wav_path, 'iphone', 'cf_inbox', 'cf:tagtest1', upload_utc_ms=upload_ms)
            self.assertEqual(res['lines'], 1)
            row = con.execute('SELECT * FROM l0_utterances').fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row['lang'], 'zh')
            self.assertEqual(row['emotion'], 'SURPRISED')
            self.assertEqual(json.loads(row['audio_events_json']), ['Laughter'])
            self.assertIsNotNone(row['tag_window_start_ms'])
            self.assertGreater(row['tag_window_end_ms'], row['tag_window_start_ms'])
            self.assertEqual(row['end_ms'] - row['start_ms'], 1600)
        finally:
            con.close()


class Phase1BOcrTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_p1b_ocr_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.con = ri.sqlite3.connect(self.db_path)
        self.con.row_factory = ri.sqlite3.Row
        self.con.executescript(ri.SCHEMA)
        rfts.ensure_fts_schema(self.con)
        self.con.commit()

    def tearDown(self) -> None:
        self.con.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _indexed_spans(self) -> set[str]:
        return {r[0] for r in self.con.execute(
            'SELECT s.span_id FROM l0_screen_fts f JOIN l0_screen_spans s ON s.rowid = f.rowid'
        )}

    def test_rapidocr_enrich_fts_guard_and_redaction(self) -> None:
        img_chat = os.path.join(self.tmpdir, 'weixin.jpg')
        img_a11y = os.path.join(self.tmpdir, 'ding_a11y.jpg')
        img_sec = os.path.join(self.tmpdir, 'weixin_sec.jpg')
        for p in (img_chat, img_a11y, img_sec):
            with open(p, 'wb') as f:
                f.write(b'fakejpg')

        now = 1765160000000
        # Span 1: Weixin.exe weak windows OCR with snapshot
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:100', 'desktop_frames', 'win', None, 'frame', now, now + 5000,
             'Weixin.exe', '微信', None, 'im_chat', 'ocr', '微 信', '微信', 0,
             json.dumps({'first_id': 100, 'last_id': 100, 'snapshot_path': img_chat}), now),
        )
        # Span 2: DingTalk rich accessibility span (must NOT be downgraded if OCR is weaker)
        rich_a11y = '项目排期纪要：本周五下午两点前完成接口联调与灰度发布验证，赵总与赵六共同负责最终回归测试清单确认。'
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:101', 'desktop_frames', 'win', None, 'frame', now - 10000, now - 5000,
             'DingTalk.exe', '钉钉文档', None, 'im_chat', 'accessibility', rich_a11y, rich_a11y, 0,
             json.dumps({'first_id': 101, 'last_id': 101, 'snapshot_path': img_a11y}), now),
        )
        # Span 3: Weixin.exe payment/password window -> redacted by rules & wipes FTS
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:102', 'desktop_frames', 'win', None, 'frame', now - 20000, now - 15000,
             'Weixin.exe', '微信 - 支付密码', None, 'im_chat', 'ocr', '普通', '普通', 0,
             json.dumps({'first_id': 102, 'last_id': 102, 'snapshot_path': img_sec}), now),
        )
        rfts.upsert_screen_fts(self.con, 'sp_frame:102', 'Weixin.exe', '微信', None, '普通')
        self.con.commit()

        # Verify reading-order sort output parser too
        sorted_lines = rocr.parse_rapidocr_output(
            [
                ([[200, 10], [300, 10], [300, 30], [200, 30]], '右栏', 0.92),
                ([[10, 10], [100, 10], [100, 30], [10, 30]], '左栏', 0.95),
                ([[10, 50], [120, 50], [120, 70], [10, 70]], '第二行', 0.91),
                ([[10, 90], [80, 90], [80, 110], [10, 110]], '噪点', 0.20),
            ],
            min_score=0.55,
        )
        self.assertEqual(sorted_lines, ['左栏', '右栏', '第二行'])

        # Also verify rapidocr v3 ndarray boxes/scores object shape
        v3_obj = types.SimpleNamespace(
            boxes=np.array([[[10, 10], [100, 10], [100, 30], [10, 30]], [[10, 50], [120, 50], [120, 70], [10, 70]]]),
            txts=('微信群聊', '讨论需求'),
            scores=np.array([0.96, 0.88]),
        )
        self.assertEqual(rocr.parse_rapidocr_output(v3_obj, min_score=0.55), ['微信群聊', '讨论需求'])
        # Boxes keep their coordinates (rounded, as left/top/right/bottom) for placing text on controls
        self.assertEqual(rocr.parse_rapidocr_boxes(v3_obj, min_score=0.9), [((10, 10, 100, 30), '微信群聊', 0.96)])
        self.assertEqual(rocr.parse_rapidocr_boxes([([[5.6, 9], [40, 9], [40.4, 20.5], [5.6, 20.5]], '通讯录', 0.9),
                                                    (None, '无框', 0.9)]),
                         [((6, 9, 40, 20), '通讯录', 0.9)])

        def fake_ocr(path: str):
            if path == img_chat:
                return ['张三：明早十点同步智能客服报价方案，apikey=sk-proj-abcdefghijklmnopqrstuvwxyz123456'], {
                    'engine': 'test', 'elapsed_ms': 35,
                }
            if path == img_a11y:
                return ['短文本'], {'engine': 'test', 'elapsed_ms': 20}
            return ['请输入银行卡支付密码验证身份'], {'engine': 'test', 'elapsed_ms': 25}

        # Wait gate when the screen source backlog >= 4
        busy_dir = os.path.join(self.tmpdir, 'pending')
        os.makedirs(busy_dir)
        for i in range(4):
            open(os.path.join(busy_dir, f'p{i}.wav'), 'wb').close()
        deferred = rocr.enrich_screen_spans(self.con, ocr_fn=fake_ocr, pending_dir=busy_dir)
        self.assertEqual(deferred['deferred'], 'asr_backlog')

        # Normal run
        res = rocr.enrich_screen_spans(self.con, ocr_fn=fake_ocr, limit=10)
        self.assertTrue(res['ok'])
        self.assertEqual(res['candidates'], 3)
        self.assertEqual(res['enriched'], 2)
        self.assertEqual(res['preserved_a11y'], 1)
        self.assertEqual(res['redacted_by_ocr'], 1)

        s100 = self.con.execute(
            "SELECT text_source, text_clean, meta_json FROM l0_screen_spans WHERE span_id='sp_frame:100'"
        ).fetchone()
        self.assertEqual(s100['text_source'], 'rapidocr')
        self.assertIn('智能客服报价方案', s100['text_clean'])
        self.assertIn('[secret]', s100['text_clean'])
        self.assertNotIn('abcdefghijklmnopqrstuvwxyz', s100['text_clean'])
        self.assertTrue(json.loads(s100['meta_json'])['rapidocr_done'])

        # FTS search hits Chinese term extracted by RapidOCR
        hits = rq.query_search(self.con, '报价方案', scope='screen')
        self.assertEqual([h['span_id'] for h in hits['items']], ['sp_frame:100'])

        # Rich accessibility span kept intact + merged
        s101 = self.con.execute(
            "SELECT text_source, text_clean FROM l0_screen_spans WHERE span_id='sp_frame:101'"
        ).fetchone()
        self.assertIn('接口联调与灰度发布验证', s101['text_clean'])
        self.assertEqual(s101['text_source'], 'hybrid_rapidocr')

        # Auth/payment window redacted and removed from FTS
        s102 = self.con.execute(
            "SELECT redacted, text_clean, meta_json FROM l0_screen_spans WHERE span_id='sp_frame:102'"
        ).fetchone()
        self.assertEqual(s102['redacted'], 1)
        self.assertEqual(s102['text_clean'], '')
        self.assertNotIn('snapshot_path', json.loads(s102['meta_json']))
        self.assertEqual(self._indexed_spans(), {'sp_frame:100', 'sp_frame:101'})

        # Idempotent re-run sees 0 pending candidates
        res2 = rocr.enrich_screen_spans(self.con, ocr_fn=fake_ocr, limit=10)
        self.assertEqual(res2['candidates'], 0)

    def test_ocr_models_that_cannot_be_downloaded_are_skipped_and_named(self) -> None:
        # RapidOCR installed, its models neither present nor downloadable: skip like the other optional models,
        # name the directory and the variable, leave no (half-)empty model directory, count no span as failed
        img = os.path.join(self.tmpdir, 'weixin.jpg')
        with open(img, 'wb') as f:
            f.write(b'fakejpg')
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:300', 'desktop_frames', 'win', None, 'frame', 1765160000000, 1765160005000,
             'Weixin.exe', '微信', None, 'im_chat', 'ocr', '微 信', '微信', 0,
             json.dumps({'first_id': 300, 'last_id': 300, 'snapshot_path': img}), 1765160000000),
        )
        self.con.commit()
        model_dir = os.path.join(self.tmpdir, 'models', 'rapidocr')
        downloads = {'ok': False}

        class FakeRapidOCR:  # what rapidocr 3.x does: construct freely, fetch each model on first use
            def __init__(self, params):
                self.root = params['Global.model_root_dir']
                self.loaded = False

            def _load(self, task):
                os.makedirs(self.root, exist_ok=True)
                with open(os.path.join(self.root, f'ch_fake_{task}_mobile.onnx'), 'wb') as fh:
                    fh.write(b'\0' * (200_000 if downloads['ok'] else 7))  # partial file under the final name
                if not downloads['ok']:
                    raise OSError('download failed: network unreachable')

            def _load_det_model(self):
                self._load('det')

            def _load_cls_model(self):
                self._load('cls')

            def _load_rec_model(self):
                self._load('rec')
                self.loaded = True

            def __call__(self, image_path):
                if not self.loaded:
                    for task in ('det', 'cls', 'rec'):
                        self._load(task)
                return []

        fake = types.ModuleType('rapidocr')
        fake.RapidOCR = FakeRapidOCR
        fake.EngineType = types.SimpleNamespace(ONNXRUNTIME='onnxruntime')
        fake.OCRVersion = types.SimpleNamespace(PPOCRV5='v5', PPOCRV4='v4')
        with (mock.patch.dict(sys.modules, {'rapidocr': fake}), mock.patch.object(rocr, 'DEFAULT_MODEL_DIR', model_dir),
              mock.patch.object(rocr, '_DEFAULT_ENGINE', None)):
            res = rocr.enrich_screen_spans(self.con, limit=10)
            self.assertEqual(res['skipped'], 'rapidocr_model_unavailable')
            self.assertIn(model_dir, res['missing'])
            self.assertIn('REENG_OCR_MODEL_DIR', res['missing'])
            self.assertEqual(res['errors'], 0)
            self.assertFalse(os.path.exists(model_dir))
            self.assertFalse(rocr.model_dir_ready())
            meta = json.loads(self.con.execute(
                "SELECT meta_json FROM l0_screen_spans WHERE span_id = 'sp_frame:300'").fetchone()[0])
            self.assertNotIn('rapidocr_errors', meta)
            os.makedirs(model_dir)  # a directory left with partial downloads does not count as the models
            for task in ('det', 'rec', 'cls'):
                with open(os.path.join(model_dir, f'ch_fake_{task}_mobile.onnx'), 'wb') as fh:
                    fh.write(b'\0' * 7)
            self.assertFalse(rocr.model_dir_ready())
            self.assertEqual(rocr.enrich_screen_spans(self.con, limit=10)['skipped'], 'rapidocr_model_unavailable')

            downloads['ok'] = True  # once the download works, OCR runs as before
            res = rocr.enrich_screen_spans(self.con, limit=10)
            self.assertNotIn('skipped', res)
            self.assertEqual((res['candidates'], res['errors']), (1, 0))
            self.assertTrue(rocr.model_dir_ready())

    def test_mid_ocr_redaction_toctou_and_hybrid_reprocess(self) -> None:
        img_toctou = os.path.join(self.tmpdir, 'toctou.jpg')
        img_hybrid = os.path.join(self.tmpdir, 'hybrid.jpg')
        for p in (img_toctou, img_hybrid):
            with open(p, 'wb') as f:
                f.write(b'fakejpg')

        now = 1765161000000
        # Span A: candidate that gets concurrently redacted while ocr_fn is executing
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp_frame:200', 'desktop_frames', 'win', None, 'frame', now, now + 4000,
             'Weixin.exe', '微信聊天', None, 'im_chat', 'ocr', '旧文本', '旧文本', 0,
             json.dumps({'first_id': 200, 'last_id': 200, 'snapshot_path': img_toctou}), now),
        )
        # Span B: already enriched as hybrid_rapidocr with rich accessibility text
        rich_text = '需求评审会议纪要：后端接口本周四冻结，周五上午十点完成全链路压测与灰度演练方案确认。'
        self.con.execute(
            'INSERT INTO l0_screen_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                'sp_frame:201', 'desktop_frames', 'win', None, 'frame', now - 10000, now - 6000, 'DingTalk.exe',
                '钉钉文档', None, 'im_chat', 'hybrid_rapidocr', rich_text, rich_text, 0,
                json.dumps({
                    'first_id': 201, 'last_id': 201, 'snapshot_path': img_hybrid, 'rapidocr_snap': img_hybrid,
                    'rapidocr_done': True,
                }),
                now,
            ),
        )
        self.con.commit()

        def toctou_ocr(path: str):
            if path == img_toctou:
                # Simulate another writer redacting sp_frame:200 mid-OCR
                self.con.execute(
                    "UPDATE l0_screen_spans SET redacted=1, text_raw='', text_clean='', "
                    "window_title='[redacted]', meta_json='{\"redacted\":true}' WHERE span_id='sp_frame:200'"
                )
                rfts.delete_screen_fts(self.con, 'sp_frame:200')
                self.con.commit()
                return ['不应该写回的敏感聊天记录'], {'engine': 'test', 'elapsed_ms': 15}
            return ['补充截图短词'], {'engine': 'test', 'elapsed_ms': 10}

        res = rocr.enrich_screen_spans(self.con, ocr_fn=toctou_ocr, reprocess=True, limit=10)
        self.assertTrue(res['ok'])
        # Only sp_frame:201 updated; sp_frame:200 was blocked by AND redacted=0
        self.assertEqual(res['enriched'], 1)
        self.assertEqual(res['preserved_a11y'], 1)
        self.assertEqual(res['redacted_by_ocr'], 0)

        s200 = self.con.execute(
            "SELECT redacted, text_clean, meta_json FROM l0_screen_spans WHERE span_id='sp_frame:200'"
        ).fetchone()
        self.assertEqual(s200['redacted'], 1)
        self.assertEqual(s200['text_clean'], '')
        self.assertNotIn('snapshot_path', json.loads(s200['meta_json']))
        self.assertNotIn('sp_frame:200', self._indexed_spans())

        # Span B retained rich accessibility text AND kept text_source='hybrid_rapidocr'
        s201 = self.con.execute(
            "SELECT text_source, text_clean FROM l0_screen_spans WHERE span_id='sp_frame:201'"
        ).fetchone()
        self.assertEqual(s201['text_source'], 'hybrid_rapidocr')
        self.assertIn('需求评审会议纪要', s201['text_clean'])
        self.assertIn('补充截图短词', s201['text_clean'])

        # Reprocessing a hybrid_rapidocr span keeps the merged text, even when the new OCR text is longer
        res_big = rocr.enrich_screen_spans(
            self.con,
            ocr_fn=lambda _p: (
                [
                    '这是一段非常非常长的OCR识别文本内容用于验证二次重跑时不会把原有的混合无障碍文本直接覆盖丢失并且继续追加保留全部重要信息'
                    * 2
                ],
                {'engine': 'test', 'elapsed_ms': 10},
            ),
            reprocess=True,
            limit=10,
        )
        self.assertEqual(res_big['enriched'], 1)
        s201_after = self.con.execute(
            "SELECT text_source, text_clean FROM l0_screen_spans WHERE span_id='sp_frame:201'"
        ).fetchone()
        self.assertEqual(s201_after['text_source'], 'hybrid_rapidocr')
        self.assertIn('需求评审会议纪要', s201_after['text_clean'])

class Phase1BDiarizeTests(unittest.TestCase):
    def setUp(self) -> None:
        prev = ssrc.use(ssrc.ScreenSource(
            utterance_adapter='desktop_win', utterance_id_prefix='sp:', mic_overlap_source='desktop_win:mic',
        ))
        self.addCleanup(ssrc.use, prev)
        self.tmpdir = tempfile.mkdtemp(prefix='reeng_p1b_spk_')
        self.db_path = os.path.join(self.tmpdir, 'reeng.db')
        self.con = ri.sqlite3.connect(self.db_path)
        self.con.row_factory = ri.sqlite3.Row
        ri.ensure_schema(self.con)
        self.con.commit()

    def tearDown(self) -> None:
        self.con.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_three_tier_gating_aliases_and_backfill(self) -> None:
        from semantic import schema as sem_schema

        sem_schema.ensure_semantic_schema(self.con)
        # Pre-bind mobile:iphone:1 -> spk:self
        self.con.execute(
            "INSERT OR IGNORE INTO speaker_registry VALUES ('spk:self', '我', 'claimed', 1, 'confirmed', 1000)"
        )
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_aliases VALUES ('mobile:iphone:1', 'spk:self', 1000, 'user')"
        )

        # Synthetic 30s audio; embed_fn inspects mean amplitude to emit distinct speaker unit vectors
        samples = np.zeros(30 * rdi.SR, dtype=np.float32)
        intervals = [
            ('utt_short', 0, 700, 0.2),       # < 1.0s -> Skip
            ('utt_matchonly', 1000, 1400, 0.2),  # 1.4s -> MatchOnly (speaker 1 -> spk:self)
            ('utt_miss', 3000, 1300, 0.8),    # 1.3s -> MatchOnly miss (never learns new speaker)
            ('utt_spk1_a', 5000, 3000, 0.2),  # 3.0s -> creates local_id 1 (-> spk:self via alias)
            ('utt_spk2_a', 9000, 3500, 0.5),  # 3.5s -> creates local_id 2 (-> spk:mobile:iphone:2)
        ]
        for _uid, off_ms, dur_ms, amp in intervals:
            i0 = off_ms * rdi.SR // 1000
            i1 = (off_ms + dur_ms) * rdi.SR // 1000
            samples[i0:i1] = amp

        wav_path = os.path.join(self.tmpdir, 'rec.wav')
        with open(wav_path, 'wb') as f:
            f.write(ri.wav_bytes(samples))

        t0 = 1765160000000
        self.con.execute(
            "INSERT INTO ingest_batches VALUES ('bat_1', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready', '{}', 'cf:m1', "
            "NULL)",
            (t0, t0, t0 + 30000),
        )
        self.con.execute(
            "INSERT INTO media VALUES ('med_1', 'bat_1', 'iphone', ?, 'sha1', 'psha1', 100, 30000, 'memo', ?, 'm4a', "
            "?, 2000, ?)",
            (wav_path, t0, t0, t0),
        )
        for uid, off_ms, dur_ms, _ in intervals:
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, '
                'start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    uid, 'cf_inbox', 'iphone', 'bat_1', 'mic', t0 + off_ms, t0 + off_ms + dur_ms, 'exact', '测试',
                    '测试', json.dumps({'kind': 'media', 'media_id': 'med_1', 'offset_ms': off_ms, 'dur_ms': dur_ms}),
                    t0,
                ),
            )
        self.con.commit()

        v_spk1 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        v_spk2 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        v_spk3 = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)

        def fake_embed(seg: np.ndarray) -> np.ndarray:
            amp = float(np.mean(np.abs(seg)))
            if amp < 0.35:
                return v_spk1
            if amp < 0.65:
                return v_spk2
            return v_spk3

        res = rdi.backfill_media_diarization(
            self.con,
            decode_fn=lambda _p: samples,
            embed_fn=fake_embed,
        )
        self.assertEqual(res['media_processed'], 1)
        self.assertEqual(res['assigned'], 3)
        self.assertEqual(res['skipped_short'], 1)
        self.assertEqual(res['match_only_miss'], 1)
        self.assertEqual(res['new_speakers'], 2)

        rows = {
            r['utterance_id']: dict(r)
            for r in self.con.execute(
                'SELECT utterance_id, raw_speaker_id, speaker_ref, speaker_provisional FROM l0_utterances'
            )
        }
        self.assertEqual(rows['utt_short']['speaker_ref'], 'spk:unknown')
        self.assertEqual(rows['utt_miss']['speaker_ref'], 'spk:unknown')
        self.assertEqual(rows['utt_spk1_a']['raw_speaker_id'], 'mobile:iphone:1')
        self.assertEqual(rows['utt_spk1_a']['speaker_ref'], 'spk:self')
        self.assertEqual(rows['utt_spk1_a']['speaker_provisional'], 0)
        self.assertEqual(rows['utt_matchonly']['speaker_ref'], 'spk:self')
        self.assertEqual(rows['utt_matchonly']['speaker_provisional'], 1)
        self.assertEqual(rows['utt_spk2_a']['speaker_ref'], 'spk:mobile:iphone:2')

        # Persistent centroid + speaker_registry populated
        vp_cnt = self.con.execute('SELECT COUNT(*) FROM speaker_voiceprints').fetchone()[0]
        self.assertEqual(vp_cnt, 2)
        reg2 = self.con.execute(
            "SELECT display_name FROM speaker_registry WHERE speaker_ref='spk:mobile:iphone:2'"
        ).fetchone()
        self.assertEqual(reg2['display_name'], '手机说话人 2')

        # Idempotent backfill skips already diarized media unless force=True
        res2 = rdi.backfill_media_diarization(self.con, decode_fn=lambda _p: samples, embed_fn=fake_embed)
        self.assertEqual(res2['media_processed'], 0)
        self.assertEqual(res2['media_skipped_done'], 1)

    def test_diarize_to_l1_l2_then_rebind_raw_key_to_self(self) -> None:
        from semantic import schema as sem_schema
        from semantic import semantic_db as sdb
        from semantic import semantic_query as sq
        from semantic import worker

        sem_schema.ensure_semantic_schema(self.con)
        # Ensure spk:self exists in registry WITHOUT any pre-existing mobile:iphone:1 alias
        self.con.execute(
            "INSERT OR IGNORE INTO speaker_registry VALUES ('spk:self', '我', 'claimed', 1, 'confirmed', 1000)"
        )

        # 2 utterances on 2026-12-07T10:00Z (18:00+08)
        t0 = 1796637600_000
        samples = np.zeros(12 * rdi.SR, dtype=np.float32)
        samples[0: 3 * rdi.SR] = 0.25
        samples[4 * rdi.SR: 7 * rdi.SR] = 0.65

        self.con.execute(
            "INSERT INTO ingest_batches VALUES ('bat_rb', 'cf_inbox', 'iphone', ?, ?, ?, 0, 'ready', '{}', 'cf:rb1', "
            "NULL)",
            (t0, t0, t0 + 12000),
        )
        self.con.execute(
            "INSERT INTO media VALUES ('med_rb', 'bat_rb', 'iphone', '/tmp/rb.wav', 'sha_rb', 'psha_rb', 100, 12000, "
            "'memo', ?, 'wav', ?, 2000, ?)",
            (t0, t0, t0),
        )
        self.con.execute(
            'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, '
            'start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            ('u_rb1', 'cf_inbox', 'iphone', 'bat_rb', 'mic', t0, t0 + 3000, 'exact',
             '我周五前把合同发给你', '我周五前把合同发给你',
             json.dumps({'kind': 'media', 'media_id': 'med_rb', 'offset_ms': 0, 'dur_ms': 3000}), t0),
        )
        self.con.execute(
            'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, ingest_batch_id, channel, '
            'start_ms, end_ms, ts_precision, text_raw, text_clean, audio_ref_json, updated_at_ms) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            ('u_rb2', 'cf_inbox', 'iphone', 'bat_rb', 'mic', t0 + 4000, t0 + 7000, 'exact',
             '好的收到', '好的收到',
             json.dumps({'kind': 'media', 'media_id': 'med_rb', 'offset_ms': 4000, 'dur_ms': 3000}), t0),
        )
        self.con.commit()

        v1 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        v2 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        rdi.diarize_utterances(
            self.con, 'iphone', samples,
            [
                {'utterance_id': 'u_rb1', 'offset_ms': 0, 'dur_ms': 3000},
                {'utterance_id': 'u_rb2', 'offset_ms': 4000, 'dur_ms': 3000},
            ],
            embed_fn=lambda seg: v1 if float(np.mean(np.abs(seg))) < 0.45 else v2,
        )

        # Mock LLM emits commitment attributed to the current speaker of u_rb1
        class _RebindMockLLM:
            model_tag = 'inkling-2-mini-mock'
            backend_tag = 'cpu-mock'

            def is_breaker_open(self):
                return False

            def extract_json(
                self, *, system_prompt, user_prompt, schema_name, json_schema, max_tokens=4096, temperature=0.1
            ):
                promisor = 'spk:self' if 'spk:self' in user_prompt else 'spk:mobile:iphone:1'
                promisee = 'spk:mobile:iphone:2'
                return {
                    'data': {
                        'title': '合同发送确认',
                        'topics': ['合同'],
                        'summary_bullets': [{'text': '周五前发合同', 'evidence_indices': [1]}],
                        'participants': [{
                            'speaker_ref': promisor, 'display_name': '说话人', 'role_hint': None,
                            'confidence_grade': 'high',
                        }],
                        'decisions': [],
                        'commitments': [{
                            'promisor': promisor,
                            'promisee': promisee,
                            'direction': 'owed_to_me',
                            'what': '周五前发合同',
                            'due_raw': '周五前',
                            'confidence_grade': 'high',
                            'evidence_indices': [1],
                        }],
                        'action_items': [],
                        'open_questions': [],
                        'entities': [],
                    },
                    'usage': {'prompt_tokens': 100, 'completion_tokens': 80},
                    'timings': {},
                    'elapsed_ms': 50,
                    'model_id': self.model_tag,
                    'backend_tag': self.backend_tag,
                }

        mock_llm = _RebindMockLLM()
        worker.schedule_l1_windows(self.con, dates=['2026-12-07'], now_ms=t0 + 600_000, enqueue_l2=True)
        w1 = worker.run_worker_once(self.con, llm_client=mock_llm, now_ms=t0 + 600_000)
        self.assertEqual(w1['done'], 1)
        su_before = self.con.execute(
            "SELECT effective_speaker_ref FROM l1_scene_utterances WHERE utterance_id='u_rb1'"
        ).fetchone()
        self.assertEqual(su_before[0], 'spk:mobile:iphone:1')
        rad_before = sq.query_commitments_radar(self.con, status='all')
        self.assertEqual(rad_before['commitments'][0]['direction'], 'third_party')

        # Now bind mobile:iphone:1 (which had NO speaker_aliases row!) to spk:self
        ren = sdb.rename_speaker(self.con, 'spk:self', '我', bind_raw_keys=['mobile:iphone:1'], is_self=True)
        self.assertGreaterEqual(ren['rebound_jobs'], 1)
        queued = self.con.execute(
            "SELECT job_type, target_key FROM job_queue WHERE status='queued' ORDER BY priority ASC"
        ).fetchall()
        self.assertTrue(any(r['job_type'] == 'l1_window' and r['target_key'] == '2026-12-07' for r in queued))

        w2 = worker.run_worker_once(self.con, llm_client=mock_llm, now_ms=t0 + 610_000)
        self.assertGreaterEqual(w2['done'], 2)  # l1_window + l2_extract
        su_after = self.con.execute(
            "SELECT effective_speaker_ref FROM l1_scene_utterances WHERE utterance_id='u_rb1'"
        ).fetchone()
        self.assertEqual(su_after[0], 'spk:self')
        rad_after = sq.query_commitments_radar(self.con, status='all')
        self.assertEqual(rad_after['commitments'][0]['promisor'], 'spk:self')
        self.assertEqual(rad_after['commitments'][0]['direction'], 'i_owe')

    def test_win_diarize_interleaved_chunks_cap_and_pending_backoff(self) -> None:
        from semantic import schema as sem_schema

        sem_schema.ensure_semantic_schema(self.con)
        now = 1796801000_000
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:self', '机主', 'claimed', 1, 'confirmed', ?)",
            (now,),
        )
        v_self = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        self.con.execute(
            'INSERT OR REPLACE INTO speaker_voiceprints VALUES (?,?,?,?,?,?,?,?)',
            ('spk:self', 'win', 0, 4, 20, ri.sqlite3.Binary(v_self.tobytes()), rdi.MODEL_ID, now),
        )

        sp_dir = os.path.join(self.tmpdir, 'sp_data_ilv')
        os.makedirs(sp_dir, exist_ok=True)
        for cn in ('c1.mp4', 'c2.mp4', 'c3.mp4'):
            with open(os.path.join(sp_dir, cn), 'wb') as f:
                f.write(b'stub')

        # Interleaved sp_ids: c1 has [100, 105], c2 has [101, 102]
        for uid, cn in (('sp:100', 'c1.mp4'), ('sp:101', 'c2.mp4'), ('sp:102', 'c2.mp4'), ('sp:105', 'c1.mp4')):
            ref_json = json.dumps({'kind': 'desktop_chunk', 'chunk_name': cn, 'offset_ms': 0, 'dur_ms': 3000})
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
                'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, audio_ref_json, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (uid, 'desktop_win', 'win', 'mic', now, now + 3000, 'exact', '测试', '测试', 'sp:2', ref_json, now),
            )
        self.con.commit()

        pcm = np.ones(5 * rdi.SR, dtype=np.float32) * 0.2
        r1 = rdi.diarize_source_utterances(
            self.con, audio_dir=sp_dir, max_chunks=1,
            decode_fn=lambda _p: pcm, embed_fn=lambda _s: v_self,
        )
        self.assertTrue(r1['hit_cap'])
        self.assertEqual(r1['chunks_processed'], 1)
        self.assertEqual(r1['assigned'], 2)  # sp:100 & sp:105 from c1
        # Watermark must NOT skip interleaved c2 (min sp_id=101 -> wm=100)
        self.assertEqual(r1['max_id'], 100)

        r2 = rdi.diarize_source_utterances(
            self.con, audio_dir=sp_dir, max_chunks=5,
            decode_fn=lambda _p: pcm, embed_fn=lambda _s: v_self,
        )
        self.assertFalse(r2['hit_cap'])
        self.assertEqual(r2['chunks_processed'], 1)
        self.assertEqual(r2['assigned'], 2)  # sp:101 & sp:102 from c2
        self.assertEqual(r2['max_id'], 102)

        # Pending ASR backlog >= 4 defers immediately without advancing watermark
        pending_dir = os.path.join(self.tmpdir, 'sp_pending')
        os.makedirs(pending_dir, exist_ok=True)
        for i in range(4):
            with open(os.path.join(pending_dir, f'p{i}.json'), 'w', encoding='utf-8') as f:
                f.write('{}')
        self.con.execute(
            'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
            'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, audio_ref_json, updated_at_ms) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            ('sp:110', 'desktop_win', 'win', 'mic', now, now + 3000, 'exact', '新一句', '新一句', 'sp:2',
             json.dumps({'kind': 'desktop_chunk', 'chunk_name': 'c3.mp4', 'offset_ms': 0, 'dur_ms': 3000}), now),
        )
        self.con.commit()
        r3 = rdi.diarize_source_utterances(
            self.con, audio_dir=sp_dir, pending_dir=pending_dir,
            decode_fn=lambda _p: pcm, embed_fn=lambda _s: v_self,
        )
        self.assertTrue(r3['deferred'])
        self.assertEqual(r3['chunks_processed'], 0)
        self.assertEqual(rdi._get_setting(self.con, rdi.WIN_DIARIZE_WM_KEY), '102')

    def test_cluster_win_unknowns_batch_groups_min_size_media_and_claims(self) -> None:
        from semantic import l1_engine as l1
        from semantic import schema as sem_schema
        from semantic import speaker_claim as sem_claim

        sem_schema.ensure_semantic_schema(self.con)
        now = 1796870000_000
        rng = np.random.default_rng(7)

        def near(base: list[float], noise: float = 0.15) -> np.ndarray:
            v = np.array(base, dtype=np.float32) + rng.normal(0, noise, 8).astype(np.float32)
            return rdi._l2_norm(v)

        e = np.eye(8, dtype=np.float32)
        v_self = rdi._l2_norm(e[0])
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:self', '机主', 'claimed', 1, 'confirmed', ?)", (now,)
        )
        self.con.execute(
            'INSERT OR REPLACE INTO speaker_voiceprints VALUES (?,?,?,?,?,?,?,?)',
            ('spk:self', 'win', 0, 8, 30, ri.sqlite3.Binary(v_self.tobytes()), rdi.MODEL_ID, now),
        )
        self_win = (0.56 * e[0] + 0.828 * e[7]).tolist()  # user's voice on the far-field WIN mic: cos ~0.56 to gallery
        spec = (
            [(f'x{i}', 3000, near(e[1].tolist())) for i in range(4)]       # stranger X: 4 -> new cluster
            + [(f'y{i}', 3000, near(e[2].tolist())) for i in range(2)]     # stranger Y: 2 < min_size -> unknown
            + [(f's{i}', 4000, near(self_win, 0.02)) for i in range(5)]    # self on WIN mic -> cluster + claim
            + [('short', 2000, near(e[1].tolist())), ('long', 25000, near(e[1].tolist()))]  # out of 2.5-20s range
            + [('media', 3000, near(e[1].tolist()))]                       # inside a media scene -> excluded
        )
        noise_text = {'dot': '.'}  # hallucinated punctuation-only segment -> skipped
        spec += [('dot', 3000, near(e[1].tolist()))]
        sp_dir = os.path.join(self.tmpdir, 'sp_bc')
        os.makedirs(sp_dir, exist_ok=True)
        emb: dict[str, np.ndarray] = {}
        for k, (tag, dur, vec) in enumerate(spec):
            cname = f'c{k}.mp4'
            with open(os.path.join(sp_dir, cname), 'wb') as f:
                f.write(b'stub')
            emb[cname] = vec
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
                'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, audio_ref_json, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    f'sp:{k + 1}', 'desktop_win', 'win', 'mic', now + k * 30000, now + k * 30000 + dur, 'exact',
                    noise_text.get(tag, f'{tag} 这台相机的成色不错'), noise_text.get(tag, f'{tag} 这台相机的成色不错'),
                    'sp:242',
                    json.dumps({'kind': 'desktop_chunk', 'chunk_name': cname, 'offset_ms': 0, 'dur_ms': dur}), now,
                ),
            )
        uid = {tag: f'sp:{k + 1}' for k, (tag, _d, _v) in enumerate(spec)}
        # Put the 'media' utterance inside a media_consumption L1 scene
        cols = self.con.execute('PRAGMA table_info(l1_scenes)').fetchall()
        vals = {c['name']: (0 if 'INT' in c['type'] or 'REAL' in c['type'] else '{}') for c in cols}
        vals.update({'scene_id': 'scn_media', 'scene_type': 'media_consumption', 'lifecycle': 'sealed',
                     'media_subtype': None, 'media_ingest_path': None, 'split_from_scene_id': None,
                     'primary_date': '2026-12-11', 'tx_state': 'complete'})
        self.con.execute(
            f"INSERT INTO l1_scenes ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", list(vals.values())
        )
        self.con.execute(
            "INSERT INTO l1_scene_utterances VALUES ('scn_media', 0, ?, 'primary', 'spk:unknown', 0)", (uid['media'],)
        )
        self.con.commit()

        current = {'name': ''}

        def fake_decode(path: str) -> np.ndarray:
            current['name'] = os.path.basename(path)
            return np.ones(30 * rdi.SR, dtype=np.float32) * 0.1

        def fake_embed(_seg: np.ndarray) -> np.ndarray:
            return emb[current['name']]

        kw = {'since_ms': now - 1, 'until_ms': now + 86_400_000, 'audio_dir': sp_dir,
              'decode_fn': fake_decode, 'embed_fn': fake_embed}
        dry = rdi.cluster_win_unknowns(self.con, dry_run=True, **kw)
        self.assertEqual(dry['groups_kept'], 2)
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM speaker_voiceprints WHERE device_id='wincl'").fetchone()[0], 0
        )

        vp_self_before = tuple(
            self.con.execute(
                "SELECT embedding_blob, sample_count FROM speaker_voiceprints WHERE speaker_ref='spk:self'"
            ).fetchone()
        )
        res = rdi.cluster_win_unknowns(self.con, **kw)
        self.assertEqual(res['candidates'], 14)  # media utterance excluded at SQL level
        self.assertEqual(
            (res['filtered']['too_short'], res['filtered']['too_long']), (1, 1)
        )  # 2.000s filler, 25s run-on
        self.assertEqual(res['filtered']['noise_text'], 1)
        self.assertEqual(res['new_clusters'], 2)
        self.assertEqual(res['clustered_utterances'], 9)
        self.assertEqual(res['left_unknown'], 2)
        self.assertEqual(res['claims_created'], 1)
        refs = dict(self.con.execute('SELECT utterance_id, speaker_ref FROM l0_utterances').fetchall())
        x_refs = {refs[uid[f'x{i}']] for i in range(4)}
        s_refs = {refs[uid[f's{i}']] for i in range(5)}
        self.assertEqual(len(x_refs), 1)
        self.assertEqual(len(s_refs), 1)
        self.assertTrue(next(iter(x_refs)).startswith('spk:wincl:'))
        self.assertNotEqual(x_refs, s_refs)
        for tag in ('y0', 'y1', 'short', 'long', 'media', 'dot'):
            self.assertIn(refs[uid[tag]], (None, 'spk:unknown'), tag)
        self.assertEqual({r[0] for r in self.con.execute('SELECT raw_speaker_id FROM l0_utterances')}, {'sp:242'})
        self.assertEqual(
            vp_self_before,
            tuple(
                self.con.execute(
                    "SELECT embedding_blob, sample_count FROM speaker_voiceprints WHERE speaker_ref='spk:self'"
                ).fetchone()
            ),
        )
        s_ref = next(iter(s_refs))
        claim = self.con.execute('SELECT * FROM speaker_claim_candidates').fetchone()
        self.assertEqual(
            (claim['speaker_ref'], claim['suggested_ref'], claim['status']), (s_ref, 'spk:self', 'pending')
        )

        # Approving the claim makes that cluster a WIN-mic prototype of the user (alias wincl:<n> -> spk:self)
        sem_claim.resolve_speaker_claim(self.con, claim['candidate_id'], approve=True)
        gallery = rdi._load_win_prototypes(self.con)
        self.assertEqual(len(gallery['spk:self']), 2)
        reg = {'aliases': dict(self.con.execute('SELECT raw_speaker_key, speaker_ref FROM speaker_aliases').fetchall()),
               'directory': {'spk:self': {'display_name': '机主', 'is_self': True}}}
        row = dict(self.con.execute('SELECT raw_speaker_id, speaker_ref, speaker_confidence, speaker_provisional '
                                    'FROM l0_utterances WHERE utterance_id=?', (uid['s0'],)).fetchone())
        self.assertEqual(l1._normalize_speaker_ref(row, reg)[0], 'spk:self')

        # A later day with more of stranger X joins the existing cluster instead of minting a new one
        for j in range(3):
            k = 100 + j
            cname = f'd2_{j}.mp4'
            with open(os.path.join(sp_dir, cname), 'wb') as f:
                f.write(b'stub')
            emb[cname] = near(e[1].tolist())
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
                'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, audio_ref_json, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    f'sp:{k}', 'desktop_win', 'win', 'mic', now + 86_400_000 + j * 10000,
                    now + 86_400_000 + j * 10000 + 3000, 'exact', '镜头再看一下', '镜头再看一下', 'sp:9',
                    json.dumps({'kind': 'desktop_chunk', 'chunk_name': cname, 'offset_ms': 0, 'dur_ms': 3000}), now,
                ),
            )
        self.con.commit()
        res2 = rdi.cluster_win_unknowns(
            self.con, **{**kw, 'since_ms': now + 86_400_000, 'until_ms': now + 2 * 86_400_000}
        )
        self.assertEqual((res2['new_clusters'], res2['joined_existing']), (0, 1))
        self.assertEqual(
            self.con.execute("SELECT speaker_ref FROM l0_utterances WHERE utterance_id='sp:100'").fetchone()[0],
            next(iter(x_refs)),
        )

    def _seed_win_utts(self, sp_dir: str, emb: dict, specs: list, now: int, *, raw: str = 'sp:242') -> dict:
        os.makedirs(sp_dir, exist_ok=True)
        uid = {}
        for tag, start, dur, vec in specs:
            cname = f'{tag}.mp4'
            with open(os.path.join(sp_dir, cname), 'wb') as f:
                f.write(b'stub')
            emb[cname] = vec
            uid[tag] = f'sp:{tag}'
            self.con.execute(
                'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
                'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, audio_ref_json, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (uid[tag], 'desktop_win', 'win', 'mic', now + start, now + start + dur, 'exact',
                 '这台相机成色不错', '这台相机成色不错', raw,
                 json.dumps({'kind': 'desktop_chunk', 'chunk_name': cname, 'offset_ms': 0, 'dur_ms': dur}), now),
            )
        self.con.commit()
        return uid

    def test_win_cluster_review_regressions(self) -> None:
        from semantic import l1_engine as l1
        from semantic import schema as sem_schema
        from semantic import semantic_db as sdb
        from semantic import speaker_claim as sem_claim

        sem_schema.ensure_semantic_schema(self.con)
        now = 1796870000_000
        rng = np.random.default_rng(3)
        e = np.eye(8, dtype=np.float32)

        def near(i: int, noise: float = 0.1) -> np.ndarray:
            return rdi._l2_norm(e[i] + rng.normal(0, noise, 8).astype(np.float32))

        v_self = rdi._l2_norm(e[0])
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:self', '机主', 'claimed', 1, 'confirmed', ?)", (now,)
        )
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:mobile:iphone:15', '樑山伯', 'claimed', 0, "
            "'confirmed', ?)",
            (now,),
        )
        self.con.execute(
            'INSERT OR REPLACE INTO speaker_voiceprints VALUES (?,?,?,?,?,?,?,?)',
            ('spk:self', 'win', 0, 8, 30, ri.sqlite3.Binary(v_self.tobytes()), rdi.MODEL_ID, now),
        )
        self.con.commit()
        emb: dict[str, np.ndarray] = {}
        cur = {'n': ''}

        def dec(path: str) -> np.ndarray:
            cur['n'] = os.path.basename(path)
            return np.ones(25 * rdi.SR, dtype=np.float32)

        def embed(_s: np.ndarray) -> np.ndarray:
            return emb[cur['n']]

        sp_dir = os.path.join(self.tmpdir, 'sp_rr')

        # (a) _canonical_raw_key never keys a claim on the mixed screen-source bucket
        self.assertEqual(sem_claim._canonical_raw_key('sp:242', 'spk:wincl:1'), ('wincl:1', 'spk:wincl:1'))
        self.assertEqual(
            sem_claim._canonical_raw_key('sp:242', 'spk:mobile:iphone:43'), ('mobile:iphone:43', 'spk:mobile:iphone:43')
        )
        self.assertEqual(sem_claim._canonical_raw_key('sp:242', 'spk:unknown'), ('win:242', 'spk:win:242'))

        # (b) mid-run ASR backoff writes nothing (whole day is all-or-nothing)
        uid = self._seed_win_utts(sp_dir, emb, [(f'a{i}', i * 5000, 3000, near(1)) for i in range(4)], now)
        pending = os.path.join(self.tmpdir, 'pend')
        os.makedirs(pending, exist_ok=True)

        def dec_then_backlog(path: str) -> np.ndarray:
            for i in range(4):
                open(os.path.join(pending, f'p{i}'), 'w').close()
            return dec(path)

        r_def = rdi.cluster_win_unknowns(self.con, since_ms=now - 1, until_ms=now + 86_400_000, audio_dir=sp_dir,
                                         pending_dir=pending, decode_fn=dec_then_backlog, embed_fn=embed)
        self.assertTrue(r_def['deferred'])
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM speaker_voiceprints WHERE device_id='wincl'").fetchone()[0], 0
        )
        shutil.rmtree(pending)

        kw = {
            'since_ms': now - 1, 'until_ms': now + 86_400_000, 'audio_dir': sp_dir, 'decode_fn': dec,
            'embed_fn': embed,
        }
        r1 = rdi.cluster_win_unknowns(self.con, **kw)
        self.assertEqual(r1['new_clusters'], 1)
        a_ref = self.con.execute('SELECT speaker_ref FROM l0_utterances WHERE utterance_id=?', (uid['a0'],)).fetchone()[
            0
        ]

        # (c) a forced WIN rematch must not wipe batch-cluster results
        rf = rdi.diarize_source_utterances(self.con, audio_dir=sp_dir, force=True, decode_fn=dec, embed_fn=embed,
                                               since_ms=now - 1)
        self.assertGreaterEqual(rf['unmatched'], 4)
        self.assertEqual(
            self.con.execute('SELECT speaker_ref FROM l0_utterances WHERE utterance_id=?', (uid['a0'],)).fetchone()[0],
            a_ref,
        )

        # (d) one earlier-run centroid absorbs at most ONE group per run; both groups would match it
        day2 = now + 86_400_000
        self._seed_win_utts(
            sp_dir, emb,
            [(f'b{i}', 86_400_000 + i * 5000, 3000, rdi._l2_norm(e[1] + 0.35 * e[2])) for i in range(3)]
            + [(f'c{i}', 86_400_000 + 60000 + i * 5000, 3000, rdi._l2_norm(e[1] + 0.35 * e[3])) for i in range(3)],
            now,
        )
        r2 = rdi.cluster_win_unknowns(
            self.con, **{**kw, 'since_ms': day2, 'until_ms': day2 + 86_400_000, 'link_threshold': 0.95}
        )
        self.assertEqual(r2['groups_kept'], 2)
        self.assertEqual((r2['joined_existing'], r2['new_clusters']), (1, 1))

        # (e) approving a claim for a CONFIRMED person keeps 'confirmed' (no freeze downgrade)
        sdb.rename_speaker(self.con, 'spk:mobile:iphone:15', '樑山伯', bind_raw_keys=[a_ref[4:]])
        self.con.commit()
        st = self.con.execute(
            "SELECT calibration_state FROM speaker_registry WHERE speaker_ref='spk:mobile:iphone:15'"
        ).fetchone()[0]
        self.assertEqual(st, 'confirmed')

        # (f) L1: a stale raw-id alias never overrides a CAM++/cluster ref; cluster alias chains resolve (2 hops)
        aliases = dict(self.con.execute('SELECT raw_speaker_key, speaker_ref FROM speaker_aliases').fetchall())
        aliases.update({'win:242': 'spk:person:wrong', 'mobile:iphone:15': 'spk:person:liangshanbo'})
        reg = {'aliases': aliases, 'directory': {}}
        row = {'raw_speaker_id': 'sp:242', 'speaker_ref': a_ref}
        self.assertEqual(l1._normalize_speaker_ref(row, reg)[0], 'spk:person:liangshanbo')
        row_self = {'raw_speaker_id': 'sp:242', 'speaker_ref': 'spk:self'}
        self.assertEqual(l1._normalize_speaker_ref(row_self, reg)[0], 'spk:self')
        row_raw = {'raw_speaker_id': 'sp:242', 'speaker_ref': None}
        self.assertEqual(l1._normalize_speaker_ref(row_raw, reg)[0], 'spk:person:wrong')  # legacy raw alias still works

        # (g) the approved/aliased cluster is neither re-learned as anonymous nor listed as an unnamed speaker
        self.assertNotIn(int(a_ref.split(':')[-1]), rdi._load_win_clusters(self.con, exclude_refs=set()))
        from semantic import semantic_query as sq

        listed = {
            x['speaker_ref'] for x in sq.query_speakers(self.con, only_unnamed=True, limit=100, cfg={})['speakers']
        }
        self.assertNotIn(a_ref, listed)

    def test_win_cluster_review_round2_regressions(self) -> None:
        from semantic import schema as sem_schema
        from semantic import semantic_db as sdb
        from semantic import speaker_claim as sem_claim

        sem_schema.ensure_semantic_schema(self.con)
        now = 1796870000_000
        e = np.eye(8, dtype=np.float32)
        v = lambda *w: rdi._l2_norm(sum(c * e[i] for i, c in w).astype(np.float32))  # noqa: E731
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:mobile:iphone:15', '陈', 'claimed', 0, 'confirmed', "
            "?)",
            (now,),
        )
        self.con.execute(
            'INSERT OR REPLACE INTO speaker_voiceprints VALUES (?,?,?,?,?,?,?,?)',
            ('spk:mobile:iphone:15', 'win', 0, 8, 30, ri.sqlite3.Binary(v((0, 1.0)).tobytes()), rdi.MODEL_ID, now),
        )
        # earlier-run anonymous centroids: wincl:1 (free) and wincl:2 (awaiting review -> frozen)
        for lid, vec in ((1, v((1, 1.0))), (2, v((2, 1.0)))):
            self.con.execute(
                'INSERT INTO speaker_voiceprints VALUES (?,?,?,?,?,?,?,?)',
                (f'spk:wincl:{lid}', 'wincl', lid, 8, 6, ri.sqlite3.Binary(vec.tobytes()), rdi.MODEL_ID, now),
            )
        self.con.execute(
            "INSERT INTO speaker_claim_candidates (candidate_id, raw_speaker_key, speaker_ref, suggested_name, "
            "suggested_ref, "
            "evidence_kind, confidence, supporting_scenes, evidence_json, status, created_at_ms, updated_at_ms) "
            "VALUES ('c2', 'wincl:2', 'spk:wincl:2', '某人', NULL, 'multi_signal', 0.5, 1, '[]', 'pending', ?, ?)",
            (now, now),
        )
        self.con.commit()

        # (a) pending-claim centroid is frozen; free one is loadable
        loaded = rdi._load_win_clusters(self.con, exclude_refs=set())
        self.assertIn(1, loaded)
        self.assertNotIn(2, loaded)

        # (b) greedy by similarity: the closer (smaller) group takes wincl:1, the bigger looser one starts a new cluster
        emb: dict[str, np.ndarray] = {}
        cur = {'n': ''}
        sp_dir = os.path.join(self.tmpdir, 'sp_r2')
        specs = [(f'g{i}', i * 5000, 3000, v((1, 1.0), (3, 0.62))) for i in range(6)] \
            + [(f'h{i}', 100000 + i * 5000, 3000, v((1, 1.0), (4, 0.05))) for i in range(3)]
        uid = self._seed_win_utts(sp_dir, emb, specs, now)

        def dec(path: str) -> np.ndarray:
            cur['n'] = os.path.basename(path)
            return np.ones(25 * rdi.SR, dtype=np.float32)

        res = rdi.cluster_win_unknowns(self.con, since_ms=now - 1, until_ms=now + 86_400_000, audio_dir=sp_dir,
                                       decode_fn=dec, embed_fn=lambda _s: emb[cur['n']], link_threshold=0.95)
        self.assertNotIn('skipped', res)  # counters live under 'filtered'; 'skipped' means the whole day was skipped

        def ref(k: str) -> str:
            return self.con.execute(
                'SELECT speaker_ref FROM l0_utterances WHERE utterance_id=?', (uid[k],)
            ).fetchone()[0]

        self.assertEqual(ref('h0'), 'spk:wincl:1')
        self.assertNotIn(ref('g0'), ('spk:wincl:1', 'spk:wincl:2', 'spk:unknown'))

        # (c) a thin (<5) centroid bound to a CONFIRMED person still never becomes a gallery prototype
        self.con.execute("INSERT INTO speaker_voiceprints VALUES ('spk:wincl:9','wincl',9,8,4,?,?,?)",
                         (ri.sqlite3.Binary(v((5, 1.0)).tobytes()), rdi.MODEL_ID, now))
        self.con.execute(
            "INSERT INTO speaker_aliases (raw_speaker_key, speaker_ref, bound_at_ms, bound_by) "
            "VALUES ('wincl:9','spk:mobile:iphone:15',?,'user')",
            (now,),
        )
        self.con.commit()
        self.assertEqual(len(rdi._load_win_prototypes(self.con).get('spk:mobile:iphone:15', [])), 1)
        with self.assertRaises(ValueError):  # a merged cluster cannot be renamed back into a separate person
            sdb.rename_speaker(self.con, 'spk:wincl:9', '别人')

        # (d) a pending same-name cross-modal claim gains the voice target instead of being ignored;
        #     a registered person's short name ('陈') is not pruned as a placeholder
        self.con.execute(
            "INSERT INTO speaker_claim_candidates (candidate_id, raw_speaker_key, speaker_ref, suggested_name, "
            "suggested_ref, "
            "evidence_kind, confidence, supporting_scenes, evidence_json, status, created_at_ms, updated_at_ms) "
            "VALUES ('x7', 'wincl:7', 'spk:wincl:7', '陈', NULL, 'meeting_title_1on1', 0.4, 1, ?, 'pending', ?, ?)",
            (json.dumps([{'kind': 'meeting_title_1on1', 'scene_id': 'sc1'}]), now, now))
        self.assertTrue(rdi._insert_win_cluster_claim(
            self.con, cluster_ref='spk:wincl:7', known_ref='spk:mobile:iphone:15', known_name='陈', score=0.7,
            margin=0.2, size=6, cohesion=0.7, examples=[], now=now))
        row = self.con.execute(
            "SELECT suggested_ref, COUNT(*) FROM speaker_claim_candidates WHERE raw_speaker_key='wincl:7'"
        ).fetchone()
        self.assertEqual(tuple(row), ('spk:mobile:iphone:15', 1))
        kind, ev = self.con.execute(
            "SELECT evidence_kind, evidence_json FROM speaker_claim_candidates WHERE candidate_id='x7'"
        ).fetchone()
        self.assertEqual(kind, 'multi_signal')
        self.assertEqual(
            [x['kind'] for x in json.loads(ev)], ['meeting_title_1on1', 'win_voice_similarity']
        )  # merged, not replaced
        sem_claim.prune_invalid_pending_claims(self.con)
        self.assertEqual(
            self.con.execute("SELECT COUNT(*) FROM speaker_claim_candidates WHERE candidate_id='x7'").fetchone()[0], 1
        )

        # (e) naming a cluster directly re-runs the days whose L0 carries it, though L1 still shows the old bucket
        self.con.execute(
            "INSERT INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, lifecycle, tx_state, scene_type, "
            "scene_type_confidence, "
            "primary_device_id, tracks_json, sub_windows_json, governance_json, l1_cache_key, l1_content_hash, "
            "l1_rule_ver, updated_at_ms) "
            "VALUES ('s1','2026-12-09',?,?,'sealed','complete','meeting',0.9,'win','[]','[]','{}','k','h','v',?)",
            (now, now + 1000, now),
        )
        self.con.execute("UPDATE l0_utterances SET speaker_ref='spk:wincl:1' WHERE utterance_id=?", (uid['h1'],))
        self.con.execute(
            "INSERT INTO l1_scene_utterances (scene_id, local_idx, utterance_id, track_role, effective_speaker_ref) "
            "VALUES ('s1',0,?,'primary','spk:win:242')",
            (uid['h1'],),
        )
        self.con.commit()
        out = sdb.rename_speaker(self.con, 'spk:wincl:1', '老张', bind_raw_keys=['wincl:1'])
        self.con.commit()
        self.assertGreaterEqual(int(out.get('rebound_jobs') or out.get('rebound_scenes') or 0), 1, out)

        # (f) the FIRST name for an anonymous cluster re-runs its days even without raw keys (the cloud path),
        #     also when L1 already shows the anonymous cluster; a later rename stays recompute-free
        self.con.execute("DELETE FROM job_queue")
        self.con.execute("UPDATE l1_scene_utterances SET effective_speaker_ref='spk:wincl:4' WHERE scene_id='s1'")
        self.con.execute("UPDATE l0_utterances SET speaker_ref='spk:wincl:4' WHERE utterance_id=?", (uid['h1'],))
        self.con.execute(
            "INSERT INTO speaker_registry VALUES ('spk:wincl:4', '电脑说话人 4', 'diarization_label', 0, "
            "'uncalibrated', ?)",
            (now,),
        )
        self.con.commit()
        sdb.rename_speaker(self.con, 'spk:wincl:4', '老李')
        self.con.commit()
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM job_queue WHERE job_type='l1_window'").fetchone()[0], 1)
        self.con.execute("DELETE FROM job_queue")
        sdb.rename_speaker(self.con, 'spk:wincl:4', '冯工')
        self.con.commit()
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM job_queue WHERE job_type='l1_window'").fetchone()[0], 0)

        # (g) merge guard: not fooled by a self-pointing alias row; also covers merged phone voices
        self.con.execute(
            "INSERT INTO speaker_aliases (raw_speaker_key, speaker_ref, bound_at_ms, bound_by) "
            "VALUES ('spk:wincl:9','spk:wincl:9',?,'user')",
            (now,),
        )
        self.con.execute(
            "INSERT INTO speaker_aliases (raw_speaker_key, speaker_ref, bound_at_ms, bound_by) "
            "VALUES ('mobile:iphone:17','spk:self',?,'user')",
            (now,),
        )
        self.con.commit()
        for ref in ('spk:wincl:9', 'spk:mobile:iphone:17'):
            with self.assertRaises(ValueError):
                sdb.rename_speaker(self.con, ref, '别人')
        self.assertFalse(self.con.in_transaction)
        fresh = ri.sqlite3.connect(':memory:')  # guard runs after schema setup: no 'no such table' on a new DB
        sdb.rename_speaker(fresh, 'spk:wincl:1', '老张')

    def test_claim_revert_unbind_and_merge_repoint(self) -> None:
        from semantic import schema as sem_schema
        from semantic import semantic_db as sdb
        from semantic import speaker_claim as sem_claim

        sem_schema.ensure_semantic_schema(self.con)
        now = 1796870000_000
        e = np.eye(8, dtype=np.float32)
        ex = self.con.execute

        def one(sql: str, *args: object) -> object:
            r = ex(sql, args).fetchone()
            return r[0] if r else None

        def reg(ref: str, name: str, source: str = 'claimed', cal: str = 'claimed') -> None:
            ex('INSERT INTO speaker_registry VALUES (?, ?, ?, 0, ?, ?)', (ref, name, source, cal, now))

        def vp(ref: str, dev: str, lid: int, samples: int, axis: int) -> None:
            vec = ri.sqlite3.Binary(rdi._l2_norm(e[axis]).tobytes())
            ex('INSERT INTO speaker_voiceprints VALUES (?,?,?,8,?,?,?,?)',
               (ref, dev, lid, samples, vec, rdi.MODEL_ID, now))

        def utt(uid: str, dev: str, raw: str, ref: str, date: str, *,
                src: str = 'desktop_win', upd: int = now) -> None:
            ex('INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, start_ms, end_ms, '
               'ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, updated_at_ms) '
               "VALUES (?,?,?,'mic',?,?,'exact','盘点表下午发我','盘点表下午发我',?,?,?)",
               (uid, src, dev, now, now + 3000, raw, ref, upd))
            if date:
                ex('INSERT INTO l1_scenes (scene_id, primary_date, start_ms, end_ms, lifecycle, tx_state, scene_type, '
                   'scene_type_confidence, primary_device_id, tracks_json, sub_windows_json, governance_json, '
                   'l1_cache_key, l1_content_hash, l1_rule_ver, updated_at_ms) '
                   "VALUES (?,?,?,?,'sealed','complete','meeting',0.9,?,'[]','[]','{}','k','h','v',?)",
                   (f's_{uid}', date, now, now + 3000, dev, now))
                ex('INSERT INTO l1_scene_utterances (scene_id, local_idx, utterance_id, track_role, '
                   "effective_speaker_ref) VALUES (?, 0, ?, 'primary', ?)", (f's_{uid}', uid, ref))

        def claim(cid: str, raw: str, name: str, sugg: str | None, status: str, upd: int = now) -> None:
            ex('INSERT INTO speaker_claim_candidates (candidate_id, raw_speaker_key, speaker_ref, suggested_name, '
               'suggested_ref, evidence_kind, confidence, supporting_scenes, evidence_json, status, created_at_ms, '
               "updated_at_ms) VALUES (?,?,?,?,?,'self_intro_utterance',0.5,1,'[]',?,?,?)",
               (cid, raw, f'spk:{raw}', name, sugg, status, now, upd))

        def status(cid: str) -> object:
            return one('SELECT status FROM speaker_claim_candidates WHERE candidate_id=?', cid)

        def alias(rk: str) -> object:
            return one('SELECT speaker_ref FROM speaker_aliases WHERE raw_speaker_key=?', rk)

        def queued() -> set[str]:
            return {r[0] for r in ex("SELECT target_key FROM job_queue WHERE job_type='l1_window'")}

        def protos(ref: str) -> int:
            return len(rdi._load_win_prototypes(self.con).get(ref, []))

        # 李四 is known through a phone voice; wincl:25 is a 6-sample anonymous WIN cluster
        luo = 'spk:person:lisi'
        reg(luo, '李四')
        reg('spk:wincl:25', '电脑说话人 25', 'diarization_label', 'uncalibrated')
        vp('spk:mobile:iphone:40', 'iphone', 40, 30, 1)
        vp('spk:wincl:25', 'wincl', 25, 6, 2)
        ex("INSERT INTO speaker_aliases VALUES ('mobile:iphone:40', ?, ?, 'user')", (luo, now))
        utt('sp:w25', 'win', 'sp:242', 'spk:wincl:25', '2026-12-17')
        utt('sp:old', 'win', 'sp:9', luo, '', upd=now - 1)  # matched to her before the approval
        self.assertTrue(rdi._insert_win_cluster_claim(
            self.con, cluster_ref='spk:wincl:25', known_ref=luo, known_name='李四', score=0.606,
            margin=0.138, size=6, cohesion=0.7, examples=[], now=now))
        cid = 'spkc_wincl_25_ac9a400e9c'
        claim('b25', 'wincl:25', '老李', None, 'pending')
        claim('c25', 'wincl:25', '甲方是', None, 'rejected', now + 5)  # the user's own earlier decision
        self.con.commit()

        # (a) approving binds the cluster, rejects its pending sibling and adds a gallery prototype for her
        sem_claim.resolve_speaker_claim(self.con, cid, approve=True)
        self.assertEqual((alias('wincl:25'), status('b25'), protos(luo)), (luo, 'rejected', 2))
        bound_at = int(one("SELECT bound_at_ms FROM speaker_aliases WHERE raw_speaker_key='wincl:25'"))
        utt('sp:late', 'win', 'sp:9', luo, '', upd=bound_at + 1)  # matched through the borrowed prototype
        with self.assertRaises(ValueError):  # an approved claim is final for resolve
            sem_claim.resolve_speaker_claim(self.con, cid, approve=False)
        with self.assertRaises(ValueError):
            sem_claim.resolve_speaker_claim(self.con, cid, approve=True)
        ex('DELETE FROM job_queue')
        self.con.commit()

        # (b) revert: binding gone, claim + the sibling it rejected back to review, the user's own rejection kept
        res = sem_claim.revert_speaker_claim(self.con, cid)
        self.assertEqual((res['status'], res['reopened_siblings']), ('pending', ['b25']))
        self.assertEqual((status(cid), status('b25'), status('c25')), ('pending', 'pending', 'rejected'))
        unbound = res['unbound']
        self.assertEqual((alias('wincl:25'), unbound['removed'], unbound['was_bound_to']), (None, True, luo))
        self.assertEqual(protos(luo), 1)
        self.assertNotIn(25, rdi._load_win_clusters(self.con, exclude_refs=set()))  # pending again -> frozen
        self.assertEqual(one("SELECT COUNT(*) FROM speaker_voiceprints WHERE speaker_ref='spk:wincl:25'"), 1)
        self.assertEqual(queued(), {'2026-12-17'})
        self.assertEqual(res['possibly_misassigned_since_bind']['count'], 1)  # sp:late, not sp:old
        # reported, never rewritten
        self.assertEqual(one("SELECT speaker_ref FROM l0_utterances WHERE utterance_id='sp:late'"), luo)
        with self.assertRaises(ValueError):
            sem_claim.revert_speaker_claim(self.con, cid)

        # (c) a claim that named the voice itself gets its label back on revert
        reg('spk:wincl:9', '电脑说话人 9', 'diarization_label', 'uncalibrated')
        claim('e9', 'wincl:9', '老王', None, 'pending')
        self.con.commit()
        sem_claim.resolve_speaker_claim(self.con, 'e9', approve=True)
        sem_claim.revert_speaker_claim(self.con, 'e9')
        row = ex('SELECT display_name, name_source, calibration_state FROM speaker_registry '
                 "WHERE speaker_ref='spk:wincl:9'")
        self.assertEqual(tuple(row.fetchone()), ('电脑说话人 9', 'diarization_label', 'uncalibrated'))
        self.assertIsNone(alias('wincl:9'))

        # (d) rejecting an auto-applied claim also undoes its binding and name (screen-source bucket, raw-id alias)
        reg('spk:win:7', '张三', 'context_inferred', 'uncalibrated')
        ex("INSERT INTO speaker_aliases VALUES ('win:7', 'spk:win:7', ?, 'auto')", (now,))
        claim('d7', 'win:7', '张三', None, 'auto_applied')
        utt('sp:w7', 'win', 'sp:7', 'spk:unknown', '2026-12-16')
        ex('DELETE FROM job_queue')
        self.con.commit()
        out = sem_claim.resolve_speaker_claim(self.con, 'd7', approve=False)
        self.assertEqual((out['status'], out['unbound']['removed'], alias('win:7')), ('rejected', True, None))
        self.assertEqual(one("SELECT display_name FROM speaker_registry WHERE speaker_ref='spk:win:7'"), '说话人 7')
        self.assertEqual(queued(), {'2026-12-16'})

        # (e) merging a phone voice re-points pending claims that targeted it (else the merge guard blocks approval)
        reg('spk:mobile:iphone:15', '樑山伯', cal='confirmed')
        reg('spk:mobile:iphone:2', '樑山伯')
        claim('p30', 'wincl:30', '樑山伯', 'spk:mobile:iphone:2', 'pending')
        self.con.commit()
        merged = sdb.rename_speaker(self.con, 'spk:mobile:iphone:15', '樑山伯', bind_raw_keys=['mobile:iphone:2'])
        self.assertEqual(merged['repointed_claims'], 1)
        sugg = one("SELECT suggested_ref FROM speaker_claim_candidates WHERE candidate_id='p30'")
        self.assertEqual(sugg, 'spk:mobile:iphone:15')
        sem_claim.resolve_speaker_claim(self.con, 'p30', approve=True)
        self.assertEqual(alias('wincl:30'), 'spk:mobile:iphone:15')

        # (f) undoing the merge: phone rows diarized meanwhile carry the target in L0 and go back to their own voice
        utt('m1', 'iphone', 'mobile:iphone:2', 'spk:mobile:iphone:15', '2026-12-15', src='cf_inbox')
        utt('m2', 'iphone', 'mobile:iphone:15', 'spk:mobile:iphone:15', '', src='cf_inbox')
        ex('DELETE FROM job_queue')
        self.con.commit()
        with self.assertRaises(ValueError):
            sdb.unbind_speaker_alias(self.con, 'mobile:iphone:2', expected_ref=luo)
        self.assertEqual(alias('mobile:iphone:2'), 'spk:mobile:iphone:15')
        un = sdb.unbind_speaker_alias(self.con, 'mobile:iphone:2', expected_ref='spk:mobile:iphone:15')
        self.assertEqual((un['removed'], un['l0_restored'], un['dates']), (True, 1, ['2026-12-15']))
        refs = dict(ex("SELECT utterance_id, speaker_ref FROM l0_utterances WHERE utterance_id IN ('m1','m2')"))
        self.assertEqual(refs, {'m1': 'spk:mobile:iphone:2', 'm2': 'spk:mobile:iphone:15'})
        self.assertEqual(queued(), {'2026-12-15'})
        self.assertFalse(sdb.unbind_speaker_alias(self.con, 'mobile:iphone:2')['removed'])
        self.assertFalse(self.con.in_transaction)

    def test_close_timbre_open_set_rejection_and_confirmed_centroid_freeze(self) -> None:
        from semantic import schema as sem_schema

        sem_schema.ensure_semantic_schema(self.con)
        now = 1796870000_000
        # Confirmed speaker A (e.g. 樑山伯) with 54 samples must NOT drift on close-timbre input
        v_a = rdi._l2_norm(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32))
        v_close = rdi._l2_norm(np.array([0.57, 0.8216, 0.0, 0.0], dtype=np.float32))  # cos(v_a, v_close) = 0.57
        v_b = rdi._l2_norm(
            np.array([0.65, 0.7599, 0.0, 0.0], dtype=np.float32)
        )  # cos(v_a, v_b) = 0.65 (similar male voice, e.g. 说话人 B)

        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:mobile:iphone:15', '樑山伯', 'claimed', 0, "
            "'confirmed', ?)",
            (now,),
        )
        self.con.execute(
            'INSERT OR REPLACE INTO speaker_voiceprints VALUES (?,?,?,?,?,?,?,?)',
            ('spk:mobile:iphone:15', 'iphone', 15, 4, 54, ri.sqlite3.Binary(v_a.tobytes()), rdi.MODEL_ID, now),
        )

        # 1. WIN open-set guard: unenrolled voice with cos=0.57 (< 0.60) is rejected instead of assigned to 樑山伯
        sp_dir = os.path.join(self.tmpdir, 'sp_open')
        os.makedirs(sp_dir, exist_ok=True)
        with open(os.path.join(sp_dir, 'c_open.mp4'), 'wb') as f:
            f.write(b'stub')
        self.con.execute(
            'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
            'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, speaker_ref, audio_ref_json, '
            'updated_at_ms) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                'sp:901', 'desktop_win', 'win', 'mic', now, now + 3000, 'exact', '别用人', '别用人', None,
                'spk:mobile:iphone:15',
                json.dumps({'kind': 'desktop_chunk', 'chunk_name': 'c_open.mp4', 'offset_ms': 0, 'dur_ms': 3000}),
                now,
            ),
        )
        self.con.commit()
        pcm = np.ones(5 * rdi.SR, dtype=np.float32) * 0.2
        r_force = rdi.diarize_source_utterances(
            self.con, audio_dir=sp_dir, force=True, decode_fn=lambda _p: pcm, embed_fn=lambda _s: v_close,
        )
        self.assertEqual(r_force['assigned'], 0)
        self.assertEqual(r_force['reset_unknown'], 1)
        row = self.con.execute("SELECT speaker_ref FROM l0_utterances WHERE utterance_id='sp:901'").fetchone()
        self.assertEqual(row['speaker_ref'], 'spk:unknown')

        # 2. Once 说话人 B (v_b) is enrolled, v_b utterance separates cleanly from 樑山伯 (v_a) by margin >= 0.10
        self.con.execute(
            "INSERT OR REPLACE INTO speaker_registry VALUES ('spk:person:b', '说话人 B', 'claimed', 0, 'confirmed', ?)",
            (now,),
        )
        self.con.execute(
            'INSERT OR REPLACE INTO speaker_voiceprints VALUES (?,?,?,?,?,?,?,?)',
            ('spk:person:b', 'win', 45, 4, 53, ri.sqlite3.Binary(v_b.tobytes()), rdi.MODEL_ID, now),
        )
        self.con.commit()
        r_sep = rdi.diarize_source_utterances(
            self.con, audio_dir=sp_dir, force=True, decode_fn=lambda _p: pcm, embed_fn=lambda _s: v_b,
        )
        self.assertEqual(r_sep['assigned'], 1)
        row2 = self.con.execute("SELECT speaker_ref FROM l0_utterances WHERE utterance_id='sp:901'").fetchone()
        self.assertEqual(row2['speaker_ref'], 'spk:person:b')

        # 3. Mobile confirmed centroid freeze: >= 20 samples confirmed centroid never drifts even on high-score match
        vp_before = self.con.execute(
            "SELECT sample_count, embedding_blob FROM speaker_voiceprints WHERE speaker_ref='spk:mobile:iphone:15'"
        ).fetchone()
        self.con.execute(
            'INSERT INTO l0_utterances (utterance_id, source_adapter, device_id, channel, '
            'start_ms, end_ms, ts_precision, text_raw, text_clean, updated_at_ms) VALUES (?,?,?,?,?,?,?,?,?,?)',
            ('u_freeze', 'cf_inbox', 'iphone', 'mic', now, now + 3000, 'exact', '测试冻结', '测试冻结', now),
        )
        self.con.commit()
        v_near_a = rdi._l2_norm(np.array([0.85, 0.5268, 0.0, 0.0], dtype=np.float32))
        rdi.diarize_utterances(
            self.con, 'iphone', pcm, [{'utterance_id': 'u_freeze', 'offset_ms': 0, 'dur_ms': 3000}],
            embed_fn=lambda _s: v_near_a,
        )
        vp_after = self.con.execute(
            "SELECT sample_count, embedding_blob FROM speaker_voiceprints WHERE speaker_ref='spk:mobile:iphone:15'"
        ).fetchone()
        self.assertEqual(tuple(vp_before), tuple(vp_after))


if __name__ == '__main__':
    unittest.main()
