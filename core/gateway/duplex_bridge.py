"""duplex_bridge.py — Full-duplex session coordinator, <5ms Barge-In cancel & LiveKit/Pipecat adapter spec.

Provides:
- Thread-safe `DuplexSession` with sub-millisecond `threading.Event` barge-in cancellation
- `DuplexCopilotEngine` combining `?mode=ro` `<250ms` context-block recall, interruptible chunk streaming,
  and gated async memory writeback (`l0_utterances` + `l0_utterances_fts`)
- `build_livekit_pipecat_config()` zero-dependency bridge specification for optional external voice runners
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

import reeng_fts as rfts
import reeng_query as rq
from semantic import digital_twin as twin
from semantic.ulid import new_ulid

from . import context_block as ctx_bus


def _now_ms() -> int:
    return int(time.time() * 1000)


class DuplexSession:
    """Thread-safe full-duplex session supporting <5ms barge-in interruption."""

    def __init__(self, session_id: str | None = None, *, max_event_backlog: int = 256) -> None:
        self.session_id = session_id or new_ulid('dpx_')
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._state = 'idle'
        self._turn_seq = 0
        self._active_turn_id: str | None = None
        self._cancel_event: threading.Event | None = None
        self._barge_in_count = 0
        self._last_barge_in_ms: float | None = None
        self._event_seq = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=max(32, int(max_event_backlog)))
        self._created_at_ms = _now_ms()
        self._updated_at_ms = self._created_at_ms

    def begin_turn(self, *, turn_id: str | None = None) -> tuple[str, threading.Event]:
        with self._lock:
            if self._cancel_event is not None and not self._cancel_event.is_set():
                # Implicit barge-in supersedes any prior active stream immediately
                self._cancel_event.set()
            self._turn_seq += 1
            tid = turn_id or f'{self.session_id}:t{self._turn_seq}'
            ev = threading.Event()
            self._active_turn_id = tid
            self._cancel_event = ev
            self._state = 'speaking'
            self._updated_at_ms = _now_ms()
            self._emit_locked('turn_started', {'turn_id': tid, 'turn_seq': self._turn_seq})
            return tid, ev

    def trigger_barge_in(self, *, reason: str = 'user_speech') -> dict[str, Any]:
        t0 = time.perf_counter()
        with self._lock:
            cancelled_turn = self._active_turn_id
            had_active = self._cancel_event is not None and not self._cancel_event.is_set()
            if self._cancel_event is not None:
                self._cancel_event.set()
            self._state = 'interrupted' if had_active else 'listening'
            self._barge_in_count += 1
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 4)
            self._last_barge_in_ms = elapsed_ms
            self._updated_at_ms = _now_ms()
            payload = {
                'turn_id': cancelled_turn,
                'had_active_turn': had_active,
                'reason': reason,
                'barge_in_ms': elapsed_ms,
                'barge_in_count': self._barge_in_count,
            }
            self._emit_locked('barge_in', payload)
            return {
                'ok': True,
                'session_id': self.session_id,
                'cancelled_turn_id': cancelled_turn,
                'had_active_turn': had_active,
                'barge_in_ms': elapsed_ms,
                'barge_in_count': self._barge_in_count,
                'reason': reason,
            }

    def finish_turn(self, turn_id: str, *, interrupted: bool = False) -> None:
        with self._lock:
            if self._active_turn_id == turn_id:
                self._state = 'interrupted' if interrupted else 'idle'
                self._active_turn_id = None
                self._cancel_event = None
                self._updated_at_ms = _now_ms()
            self._emit_locked('turn_finished', {'turn_id': turn_id, 'interrupted': interrupted})

    def append_event(self, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            return self._emit_locked(event_type, data)

    def _emit_locked(self, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        self._event_seq += 1
        rec = {
            'seq': self._event_seq,
            'session_id': self.session_id,
            'event': event_type,
            'ts_ms': _now_ms(),
            'data': data,
        }
        self._events.append(rec)
        self._cond.notify_all()
        return rec

    def events_since(self, since_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return [e for e in self._events if int(e['seq']) > int(since_seq)]

    def wait_events(self, since_seq: int = 0, *, timeout: float = 0.5) -> list[dict[str, Any]]:
        with self._cond:
            ev = [e for e in self._events if int(e['seq']) > int(since_seq)]
            if ev:
                return ev
            self._cond.wait(timeout=max(0.01, float(timeout)))
            return [e for e in self._events if int(e['seq']) > int(since_seq)]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                'session_id': self.session_id,
                'state': self._state,
                'turn_seq': self._turn_seq,
                'active_turn_id': self._active_turn_id,
                'barge_in_count': self._barge_in_count,
                'last_barge_in_ms': self._last_barge_in_ms,
                'event_seq': self._event_seq,
                'created_at_ms': self._created_at_ms,
                'updated_at_ms': self._updated_at_ms,
            }


def writeback_duplex_utterance(
    db_path: str,
    *,
    session_id: str,
    turn_id: str,
    text: str,
    speaker_ref: str = 'spk:self',
    channel: str = 'mic',
    ts_ms: int | None = None,
) -> dict[str, Any]:
    """Persist a duplex turn utterance cleanly into `l0_utterances` + `l0_utterances_fts`."""
    raw = twin._sanitize_query_text(text)
    if not raw:
        return {'ok': False, 'written': False, 'reason': 'empty_text'}
    clean = rfts.normalize_cjk_text(raw)
    t_now = int(ts_ms or _now_ms())
    uid = new_ulid('dpxu_', ts_ms=t_now)
    eff_channel = channel if channel in ('mic', 'sys', 'mixed', 'imported') else 'mic'

    con = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute('PRAGMA busy_timeout=15000')
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('BEGIN IMMEDIATE')
        rfts.ensure_fts_schema(con, _migrate=False)
        con.execute(
            'INSERT OR IGNORE INTO l0_utterances '
            '(utterance_id, source_adapter, device_id, ingest_batch_id, channel, '
            'start_ms, end_ms, ts_precision, text_raw, text_clean, raw_speaker_id, '
            'speaker_ref, speaker_confidence, speaker_provisional, lang, updated_at_ms) '
            'VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)',
            (
                uid,
                'duplex_bridge',
                f'duplex:{session_id[:16]}',
                eff_channel,
                t_now,
                t_now,
                'exact',
                raw,
                clean,
                speaker_ref,
                speaker_ref,
                1.0,
                'zh' if rfts._CJK_ONLY_RE.search(clean[:16]) else 'auto',
                t_now,
            ),
        )
        rfts.upsert_utterance_fts(con, uid, clean)
        con.commit()
    except BaseException:
        if con.in_transaction:
            con.rollback()
        raise
    finally:
        con.close()

    return {
        'ok': True,
        'written': True,
        'utterance_id': uid,
        'turn_id': turn_id,
        'session_id': session_id,
    }


class DuplexCopilotEngine:
    """Orchestrates `<250ms` context recall, interruptible copilot streaming, and gated writeback."""

    def __init__(
        self,
        db_path: str,
        *,
        config_path: str | None = None,
        allow_write: bool = False,
        max_sessions: int = 128,
    ) -> None:
        self.db_path = db_path
        self.config_path = config_path
        self.allow_write = bool(allow_write)
        self.max_sessions = max(8, int(max_sessions))
        self._lock = threading.RLock()
        self._sessions: dict[str, DuplexSession] = {}
        self._write_threads: list[threading.Thread] = []

    def get_or_create_session(self, session_id: str | None = None) -> DuplexSession:
        with self._lock:
            if session_id and session_id in self._sessions:
                return self._sessions[session_id]
            sess = DuplexSession(session_id=session_id)
            if len(self._sessions) >= self.max_sessions:
                oldest = min(self._sessions.values(), key=lambda s: s._updated_at_ms)
                self._sessions.pop(oldest.session_id, None)
            self._sessions[sess.session_id] = sess
            return sess

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.snapshot() for s in self._sessions.values()]

    def trigger_barge_in(self, session_id: str, *, reason: str = 'user_speech') -> dict[str, Any]:
        sess = self.get_or_create_session(session_id)
        return sess.trigger_barge_in(reason=reason)

    def handle_turn(
        self,
        text: str,
        *,
        session_id: str | None = None,
        budget_tokens: int = 1200,
        app_name: str | None = None,
        scene_id: str | None = None,
        speaker_ref: str = 'spk:self',
        writeback: bool = False,
        async_writeback: bool = False,
        stream_chunk_chars: int = 48,
        chunk_delay_ms: float = 0.0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        q = twin._sanitize_query_text(text)
        if not q:
            raise ValueError('turn text must be non-empty')
        eff_budget = int(budget_tokens)
        if eff_budget < 1:
            raise ValueError('budget_tokens must be >= 1')
        step = max(8, int(stream_chunk_chars))
        delay_ms = max(0.0, float(chunk_delay_ms))

        sess = self.get_or_create_session(session_id)
        turn_id, cancel_ev = sess.begin_turn()
        finished = False
        interrupted = False

        def _ensure_finished(is_interrupted: bool) -> None:
            nonlocal finished
            if not finished:
                sess.finish_turn(turn_id, interrupted=is_interrupted)
                finished = True

        def emit(ev_type: str, data: dict[str, Any]) -> None:
            rec = sess.append_event(ev_type, {'turn_id': turn_id, **data})
            if on_event is not None:
                on_event(rec)

        try:
            cfg = rq.load_ro_config(self.config_path)
            ro_con = rq.open_ro(self.db_path)
            try:
                ctx_res = ctx_bus.build_context_block(
                    ro_con,
                    query=q,
                    budget_tokens=eff_budget,
                    app_name=app_name,
                    scene_id=scene_id,
                    cfg=cfg,
                )
                if cancel_ev.is_set():
                    interrupted = True
                    _ensure_finished(True)
                    emit('interrupted', {'stage': 'after_recall'})
                    return {
                        'ok': True,
                        'session_id': sess.session_id,
                        'turn_id': turn_id,
                        'interrupted': True,
                        'context_took_ms': ctx_res['took_ms'],
                        'used_tokens': ctx_res['used_tokens'],
                        'chunks_emitted': 0,
                        'response_text': '',
                        'writeback': {'requested': writeback, 'status': 'skipped_interrupted'},
                    }

                draft_res = twin.draft_reply_as_twin(
                    ro_con,
                    q,
                    mode='copilot',
                    audience='internal',
                    budget_tokens=max(1, min(600, int(eff_budget * 0.5))),
                    cfg=cfg,
                )
            finally:
                ro_con.close()

            emit('context_ready', {
                'context_took_ms': ctx_res['took_ms'],
                'used_tokens': ctx_res['used_tokens'],
                'items_count': ctx_res['items_count'],
            })

            full_text = draft_res['draft_text']
            chunks_sent: list[str] = []

            for idx in range(0, len(full_text), step):
                if cancel_ev.is_set():
                    interrupted = True
                    break
                piece = full_text[idx:idx + step]
                chunks_sent.append(piece)
                emit('chunk', {'index': len(chunks_sent) - 1, 'text': piece})
                if delay_ms > 0 and cancel_ev.wait(timeout=delay_ms / 1000.0):  # a barge-in ends the wait at once
                    interrupted = True
                    break

            _ensure_finished(interrupted)
            if interrupted:
                emit('interrupted', {'stage': 'streaming', 'chunks_emitted': len(chunks_sent)})

            wb_info: dict[str, Any] = {'requested': bool(writeback), 'status': 'not_requested'}
            if writeback:
                if not self.allow_write:
                    wb_info = {'requested': True, 'written': False, 'status': 'blocked_read_only'}
                elif async_writeback:
                    def _bg() -> None:
                        with contextlib.suppress(Exception):
                            writeback_duplex_utterance(
                                self.db_path,
                                session_id=sess.session_id,
                                turn_id=turn_id,
                                text=q,
                                speaker_ref=speaker_ref,
                            )

                    th = threading.Thread(target=_bg, daemon=True)
                    with self._lock:
                        th.start()
                        self._write_threads = [t for t in self._write_threads if t.is_alive()] + [th]
                    wb_info = {'requested': True, 'written': True, 'status': 'queued_async'}
                else:
                    wb_res = writeback_duplex_utterance(
                        self.db_path,
                        session_id=sess.session_id,
                        turn_id=turn_id,
                        text=q,
                        speaker_ref=speaker_ref,
                    )
                    wb_info = {'requested': True, 'status': 'written', **wb_res}

            if not interrupted:
                emit('done', {'chunks_emitted': len(chunks_sent), 'grounding_status': draft_res['grounding_status']})

            return {
                'ok': True,
                'session_id': sess.session_id,
                'turn_id': turn_id,
                'interrupted': interrupted,
                'context_took_ms': ctx_res['took_ms'],
                'used_tokens': ctx_res['used_tokens'],
                'grounding_status': draft_res['grounding_status'],
                'chunks_emitted': len(chunks_sent),
                'response_text': ''.join(chunks_sent),
                'context_items_count': ctx_res['items_count'],
                'writeback': wb_info,
            }
        finally:
            _ensure_finished(interrupted or cancel_ev.is_set())

    def flush_writebacks(self, timeout: float = 2.0) -> None:
        with self._lock:
            threads = list(self._write_threads)
        for th in threads:
            th.join(timeout=max(0.1, float(timeout)))
        with self._lock:
            self._write_threads = [t for t in self._write_threads if t.is_alive()]


def build_livekit_pipecat_config(
    *,
    host: str = '127.0.0.1',
    port: int = 8765,
    budget_tokens: int = 1200,
    allow_writeback: bool = False,
) -> dict[str, Any]:
    """Return a zero-dependency declarative LiveKit / Pipecat duplex bridge manifest."""
    base_http = f'http://{host}:{int(port)}'
    base_ws = f'ws://{host}:{int(port)}'
    return {
        'schema_version': 'reeng.duplex.v1',
        'transport': {
            'context_bus_get': f'{base_http}/v1/context-block',
            'barge_in_post': f'{base_http}/v1/session/barge-in',
            'turn_post': f'{base_http}/v1/turn',
            'events_sse': f'{base_http}/v1/events',
            'duplex_ws': f'{base_ws}/v1/ws',
            'twin_action_post': f'{base_http}/v1/twin/action',
        },
        'budget_tokens': int(budget_tokens),
        'writeback_enabled': bool(allow_writeback),
        'barge_in_protocol': {
            'cancel_frame': {'type': 'barge_in', 'reason': 'user_speech'},
            'target_latency_ms': 5.0,
            'policy': 'immediate_event_set_and_flush',
        },
        'pipecat_pipeline': [
            {'stage': 'vad_stt', 'emits': ['vad_start', 'transcript_partial', 'transcript_final']},
            {'stage': 'reeng_context_injector', 'endpoint': f'{base_http}/v1/context-block', 'timeout_ms': 250},
            {'stage': 'cpu_duplex_copilot', 'ws_endpoint': f'{base_ws}/v1/ws'},
            {'stage': 'tts_playback', 'abort_on': 'barge_in'},
        ],
        'livekit_hooks': {
            'on_user_speech_started': {'action': 'send_ws_frame', 'frame': {'type': 'barge_in'}},
            'on_user_turn_committed': {'action': 'query_context_block', 'budget_tokens': int(budget_tokens)},
        },
        'security': {
            'bind_host': host,
            'ro_context_default': True,
            't3_external_exec': 'blocked_fail_closed',
        },
    }
