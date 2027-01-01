"""SenseVoiceSmall OpenAI-Compatible ASR server (CPU/ONNX) with verbose tags & timestamps.

Preserves SenseVoice 28s chunk language, emotion, audio events, and token-level timestamps
on `response_format="verbose_json"` while keeping `response_format="json"` 100% backward-compatible
for clients that only read the text (such as a screen recorder sharing this server).
"""
from __future__ import annotations

import asyncio
import io
import os
import threading
import time
from collections import Counter
from typing import Any

# Enforce 0-VRAM CPU-only execution before importing sherpa_onnx or silero_gate.
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "-1")
os.environ.setdefault("ORT_DISABLE_CUDA", "1")

import av
import numpy as np
import sherpa_onnx
import soundfile as sf
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse

MODEL_DIR = os.environ.get("SENSEVOICE_MODEL_DIR") or os.path.expanduser("~/.cache/reeng/models/sensevoice-small")
MODEL_FILE = os.path.join(MODEL_DIR, "model.int8.onnx")
TOKENS_FILE = os.path.join(MODEL_DIR, "tokens.txt")
NUM_THREADS = int(os.environ.get("SENSEVOICE_NUM_THREADS", "4"))
HOST = os.environ.get("ASR_HOST", "127.0.0.1")
PORT = int(os.environ.get("ASR_PORT", "8090"))
TARGET_SR = 16000
MAX_CHUNK_SECS = 28

app = FastAPI(title="SenseVoiceSmall OpenAI-Compatible ASR (CPU/ONNX)")

_recognizer: sherpa_onnx.OfflineRecognizer | None = None
_infer_lock = threading.Lock()


def _strip_sv_tag(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.startswith("<|") and s.endswith("|>"):
        s = s[2:-2].strip()
    return s


def clean_sensevoice_lang(raw: Any) -> str | None:
    """Normalize SenseVoice language tag such as '<|zh|>' -> 'zh' (or None if unknown)."""
    tag = _strip_sv_tag(raw).lower()
    if not tag or tag in ("unknown", "nospeech", "lang_unknown"):
        return None
    return tag


def clean_sensevoice_emotion(raw: Any) -> str | None:
    """Normalize SenseVoice emotion tag such as '<|EMO_UNKNOWN|>' -> None or '<|HAPPY|>' -> 'HAPPY'."""
    tag = _strip_sv_tag(raw).upper()
    if not tag or tag in ("EMO_UNKNOWN", "UNKNOWN", "NEUTRAL"):
        return None
    return tag


def clean_sensevoice_event(raw: Any) -> tuple[str | None, list[str]]:
    """Normalize SenseVoice event tag such as '<|Speech|>' or '<|BGM|>' -> (event_name, non_speech_events)."""
    tag = _strip_sv_tag(raw)
    if not tag:
        return None, []
    events: list[str] = []
    # One tag, or several in a row: <|BGM|><|Speech|>
    parts = [p.strip() for p in tag.replace("|><|", ",").split(",") if p.strip()]
    primary = parts[0] if parts else tag
    for p in parts:
        if p in ("Speech", "Event_UNK", "UNKNOWN", ""):
            continue
        if p not in events:
            events.append(p)
    return primary, events


def get_recognizer() -> sherpa_onnx.OfflineRecognizer:
    global _recognizer
    if _recognizer is None:
        if not os.path.isfile(MODEL_FILE):
            raise RuntimeError(f"Model file not found: {MODEL_FILE} (set SENSEVOICE_MODEL_DIR)")
        if not os.path.isfile(TOKENS_FILE):
            raise RuntimeError(f"Tokens file not found: {TOKENS_FILE}")
        _recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=MODEL_FILE,
            tokens=TOKENS_FILE,
            num_threads=NUM_THREADS,
            use_itn=True,
            language="auto",
            provider="cpu",
            debug=False,
        )
    return _recognizer


def decode_audio_to_16k_mono(data: bytes) -> np.ndarray:
    """Decode WAV/MP3/M4A/FLAC/OGG bytes into 16kHz mono float32 numpy array."""
    try:
        audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
        mono = audio.mean(axis=1)
        if sr != TARGET_SR:
            new_len = int(round(len(mono) * TARGET_SR / sr))
            if new_len <= 0:
                return np.zeros(0, dtype=np.float32)
            x_old = np.linspace(0.0, 1.0, len(mono), endpoint=False)
            x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
            mono = np.interp(x_new, x_old, mono).astype(np.float32)
        return np.ascontiguousarray(mono, dtype=np.float32)
    except Exception:  # noqa: BLE001  # not a format soundfile reads: PyAV takes over
        pass

    chunks = []
    with av.open(io.BytesIO(data)) as container:
        audio_stream = next((s for s in container.streams if s.type == "audio"), None)
        if audio_stream is None:
            raise ValueError("No audio stream found in input")
        resampler = av.audio.resampler.AudioResampler(
            format="fltp", layout="mono", rate=TARGET_SR
        )
        for frame in container.decode(audio_stream):
            for resampled in resampler.resample(frame):
                arr = resampled.to_ndarray()
                if arr.ndim == 2:
                    arr = arr[0]
                chunks.append(arr.astype(np.float32, copy=False))
        for resampled in resampler.resample(None):
            arr = resampled.to_ndarray()
            if arr.ndim == 2:
                arr = arr[0]
            chunks.append(arr.astype(np.float32, copy=False))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.ascontiguousarray(np.concatenate(chunks), dtype=np.float32)


def _load_vad_gate() -> Any:
    """The optional Silero silence gate: on when a `silero_gate` module is importable, unless disabled."""
    if os.environ.get("ASR_DISABLE_SILERO_GATE") == "1":
        print("[asr-sensevoice] Silero gate off (ASR_DISABLE_SILERO_GATE=1)", flush=True)
        return None
    why = None
    try:
        from silero_gate import Gate
    except ImportError as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name == "silero_gate":
            why = "no silero_gate module on the Python path"
        else:
            why = f"silero_gate is there but cannot be imported ({exc})"
    else:
        try:
            gate = Gate()
        except Exception as exc:  # noqa: BLE001  # any failure of the optional gate leaves ASR running without it
            why = f"silero_gate.Gate() failed to initialize ({type(exc).__name__}: {exc})"
    if why is not None:
        print(
            f"[asr-sensevoice] Silero gate off: {why}; transcribing every request. "
            "To turn it on see the Silero silence gate section of docs/install.md",
            flush=True,
        )
        return None
    print("[asr-sensevoice] Silero gate on", flush=True)
    return gate


_vad_gate = _load_vad_gate()


def transcribe_samples_detailed(
    samples: np.ndarray,
    *,
    recognizer: Any = None,
    gate: Any = _vad_gate,
) -> dict[str, Any]:
    """Decode audio in <=28s chunks, preserving SenseVoice tags and token timestamps."""
    empty_res: dict[str, Any] = {
        "text": "",
        "language": None,
        "emotion": None,
        "audio_events": [],
        "segments": [],
        "gate_status": "empty",
    }
    if len(samples) == 0:
        return empty_res

    gate_status = "disabled"
    if gate is not None:
        gate_status = gate.test(samples)
        if gate_status == "rejected":
            return {**empty_res, "gate_status": "rejected"}

    rec = recognizer if recognizer is not None else get_recognizer()
    chunk_len = MAX_CHUNK_SECS * TARGET_SR
    texts: list[str] = []
    segments: list[dict[str, Any]] = []
    langs: Counter[str] = Counter()
    emotions: Counter[str] = Counter()
    all_events: list[str] = []

    with _infer_lock:
        for idx, start in enumerate(range(0, len(samples), chunk_len)):
            seg = samples[start : start + chunk_len]
            if len(seg) < int(0.05 * TARGET_SR):
                continue
            stream = rec.create_stream()
            stream.accept_waveform(TARGET_SR, seg)
            rec.decode_stream(stream)
            r = stream.result

            text = (getattr(r, "text", "") or "").strip()
            lang = clean_sensevoice_lang(getattr(r, "lang", None))
            emotion = clean_sensevoice_emotion(getattr(r, "emotion", None))
            event_name, non_speech_events = clean_sensevoice_event(getattr(r, "event", None))

            chunk_start_s = start / float(TARGET_SR)
            chunk_end_s = (start + len(seg)) / float(TARGET_SR)
            raw_tokens = list(getattr(r, "tokens", None) or [])
            raw_ts = list(getattr(r, "timestamps", None) or [])
            abs_timestamps = [round(chunk_start_s + float(t), 3) for t in raw_ts]

            if abs_timestamps:
                seg_start_s = max(chunk_start_s, min(chunk_end_s, abs_timestamps[0]))
                seg_end_s = min(chunk_end_s, max(abs_timestamps[-1] + 0.12, seg_start_s + 0.05))
            else:
                seg_start_s = chunk_start_s
                seg_end_s = chunk_end_s

            if text:
                texts.append(text)
            if lang:
                langs[lang] += 1
            if emotion:
                emotions[emotion] += 1
            for ev in non_speech_events:
                if ev not in all_events:
                    all_events.append(ev)

            if text or non_speech_events:
                segments.append(
                    {
                        "id": len(segments),
                        "chunk_idx": idx,
                        "start": round(seg_start_s, 3),
                        "end": round(seg_end_s, 3),
                        "text": text,
                        "lang": lang,
                        "emotion": emotion,
                        "event": event_name,
                        "audio_events": non_speech_events,
                        "tag_window_start_ms": int(round(chunk_start_s * 1000)),
                        "tag_window_end_ms": int(round(chunk_end_s * 1000)),
                        "tokens": raw_tokens,
                        "timestamps": abs_timestamps,
                    }
                )

    dominant_lang = langs.most_common(1)[0][0] if langs else None
    dominant_emo = emotions.most_common(1)[0][0] if emotions else None
    return {
        "text": " ".join(texts).strip(),
        "language": dominant_lang,
        "emotion": dominant_emo,
        "audio_events": all_events,
        "segments": segments,
        "gate_status": gate_status,
    }


@app.on_event("startup")
def _startup() -> None:
    t0 = time.perf_counter()
    get_recognizer()
    dt = time.perf_counter() - t0
    print(f"[asr-sensevoice] Loaded SenseVoiceSmall ONNX (CPU, threads={NUM_THREADS}) in {dt:.2f}s", flush=True)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "model": "sensevoice-small",
        "provider": "cpu",
        "num_threads": NUM_THREADS,
        "verbose_tags": True,
    }


@app.get("/v1/models")
def list_models():
    return {
        "object": "list",
        "data": [
            {
                "id": "sensevoice-small",
                "object": "model",
                "owned_by": "local",
            }
        ],
    }


@app.post("/v1/audio/transcriptions")
async def create_transcription(
    file: UploadFile = File(...),  # noqa: B008  # how FastAPI declares a form field
    model: str = Form("sensevoice-small"),  # noqa: ARG001  # part of the OpenAI request
    language: str | None = Form(None),
    prompt: str | None = Form(None),  # noqa: ARG001  # likewise
    response_format: str = Form("json"),
):
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty audio file")

    try:
        samples = await asyncio.to_thread(decode_audio_to_16k_mono, raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to decode audio: {exc}") from exc

    duration = len(samples) / float(TARGET_SR)
    detail = await asyncio.to_thread(transcribe_samples_detailed, samples)
    text = detail["text"]

    fmt = (response_format or "json").lower()
    if fmt == "text":
        return PlainTextResponse(text)
    if fmt == "verbose_json":
        return JSONResponse(
            {
                "task": "transcribe",
                "language": detail["language"] or language or "auto",
                "duration": round(duration, 3),
                "text": text,
                "emotion": detail["emotion"],
                "audio_events": detail["audio_events"],
                "segments": detail["segments"],
            }
        )
    return JSONResponse({"text": text})


if _vad_gate is not None:

    @app.on_event("startup")
    def _warm_gate():
        with _vad_gate.lock:
            _vad_gate.start()

    @app.on_event("shutdown")
    def _close_gate():
        _vad_gate.close()


@app.get("/health/gate")
def gate_status():
    if _vad_gate is None:
        return {"profile": "disabled", "worker_ready": False}
    return _vad_gate.health()


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
