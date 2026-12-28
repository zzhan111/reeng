"""semantic_vec.py — 0-VRAM CPU ONNX Semantic Embedding & Vector Search (SQLite BLOB + NumPy).

Provides true Chinese/English meaning-based semantic recall fused with ReEng's CJK FTS5 via RRF:
- Pure-Python BERT WordPiece tokenizer (zero dependency on `tokenizers` / `transformers` / `torch`).
- CPU-only `onnxruntime` inference (`BAAI/bge-small-zh-v1.5`, 512-dim, ~24 MB int8 ONNX, 0 MiB GPU VRAM).
- Stores L2-normalized float16 vectors in `semantic_embeddings` inside `reeng.db` (zero external vector DB).
- Cosine similarity over a matrix cached in the process (NumPy, or the standard library without it).
- Never holds SQLite write locks during CPU ONNX inference.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import struct
import threading
import time
import unicodedata
from typing import Any

import reeng_fts as rfts

from . import l2_engine as l2
from . import schema as sem_schema

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:
    np = None  # type: ignore[assignment]

try:
    import onnxruntime as ort  # type: ignore[import-not-found]
except ImportError:
    ort = None  # type: ignore[assignment]

DEFAULT_MODEL_ID = 'bge-small-zh-v1.5'
DEFAULT_QUERY_PREFIX = '为这个句子生成表示以用于检索相关文章：'
VALID_ENTITY_TYPES = ('memory_fact', 'l2_scene', 'l0_utterance')
DEFAULT_MIN_SCORE = 0.48
_MIN_UTTERANCE_CHARS = 6


# ---------------------------------------------------------------------------
# Pure-Python BERT WordPiece Tokenizer (Chinese + English)
# Reimplements the algorithm of tokenization.py from google-research/bert (Copyright 2018 The Google AI Language
# Team Authors, Apache-2.0); the CJK and punctuation ranges match it. See THIRD_PARTY_NOTICES.md.
# ---------------------------------------------------------------------------


def _is_whitespace(ch: str) -> bool:
    if ch in (' ', '\t', '\n', '\r'):
        return True
    return unicodedata.category(ch) == 'Zs'


def _is_control(ch: str) -> bool:
    if ch in ('\t', '\n', '\r'):
        return False
    cat = unicodedata.category(ch)
    return cat.startswith('C')


def _is_punctuation(ch: str) -> bool:
    cp = ord(ch)
    if (33 <= cp <= 47) or (58 <= cp <= 64) or (91 <= cp <= 96) or (123 <= cp <= 126):
        return True
    return unicodedata.category(ch).startswith('P')


def _is_chinese_char(cp: int) -> bool:
    return (
        (0x4E00 <= cp <= 0x9FFF)
        or (0x3400 <= cp <= 0x4DBF)
        or (0x20000 <= cp <= 0x2A6DF)
        or (0x2A700 <= cp <= 0x2B73F)
        or (0x2B740 <= cp <= 0x2B81F)
        or (0x2B820 <= cp <= 0x2CEAF)
        or (0xF900 <= cp <= 0xFAFF)
        or (0x2F800 <= cp <= 0x2FA1F)
    )


def _strip_accents(token: str) -> str:
    nfd = unicodedata.normalize('NFD', token)
    return ''.join(ch for ch in nfd if unicodedata.category(ch) != 'Mn')


class BertWordPieceTokenizer:
    """Zero-dependency BERT WordPiece tokenizer matching HuggingFace `BertTokenizer` for Chinese/English."""

    def __init__(self, vocab_path: str, *, do_lower_case: bool = True) -> None:
        self.vocab: dict[str, int] = {}
        with open(vocab_path, encoding='utf-8') as fh:
            for idx, line in enumerate(fh):
                tok = line.rstrip('\r\n')
                if tok:
                    self.vocab[tok] = idx
        self.do_lower_case = bool(do_lower_case)
        self.cls_id = self.vocab.get('[CLS]', 101)
        self.sep_id = self.vocab.get('[SEP]', 102)
        self.pad_id = self.vocab.get('[PAD]', 0)
        self.unk_id = self.vocab.get('[UNK]', 100)

    def _basic_tokenize(self, text: str) -> list[str]:
        cleaned: list[str] = []
        for ch in text:
            cp = ord(ch)
            if cp == 0 or cp == 0xFFFD or _is_control(ch):
                continue
            if _is_whitespace(ch):
                cleaned.append(' ')
            elif _is_chinese_char(cp):
                cleaned.append(' ')
                cleaned.append(ch)
                cleaned.append(' ')
            else:
                cleaned.append(ch)
        raw_tokens = ''.join(cleaned).strip().split()
        out: list[str] = []
        for tok in raw_tokens:
            if self.do_lower_case and not (len(tok) == 1 and _is_chinese_char(ord(tok))):
                tok = _strip_accents(tok.lower())
            buf: list[str] = []
            for ch in tok:
                if _is_punctuation(ch):
                    if buf:
                        out.append(''.join(buf))
                        buf = []
                    out.append(ch)
                else:
                    buf.append(ch)
            if buf:
                out.append(''.join(buf))
        return out

    def _wordpiece_tokenize(self, token: str) -> list[int]:
        if len(token) > 100:
            return [self.unk_id]
        if token in self.vocab:
            return [self.vocab[token]]
        sub_ids: list[int] = []
        start = 0
        n = len(token)
        while start < n:
            end = n
            cur_id: int | None = None
            while start < end:
                sub = token[start:end] if start == 0 else ('##' + token[start:end])
                vid = self.vocab.get(sub)
                if vid is not None:
                    cur_id = vid
                    break
                end -= 1
            if cur_id is None:
                return [self.unk_id]
            sub_ids.append(cur_id)
            start = end
        return sub_ids

    def encode(self, text: str, *, max_len: int = 256) -> list[int]:
        ids = [self.cls_id]
        cap = max(2, int(max_len)) - 1
        for tok in self._basic_tokenize(text):
            wp = self._wordpiece_tokenize(tok)
            if len(ids) + len(wp) > cap:
                rem = cap - len(ids)
                if rem > 0:
                    ids.extend(wp[:rem])
                break
            ids.extend(wp)
        ids.append(self.sep_id)
        return ids

    def encode_batch(
        self, texts: list[str], *, max_len: int = 256
    ) -> tuple[list[list[int]], list[list[int]], list[list[int]]]:
        seq_list = [self.encode(t, max_len=max_len) for t in texts]
        pad_len = max((len(s) for s in seq_list), default=2)
        ids_out: list[list[int]] = []
        mask_out: list[list[int]] = []
        type_out: list[list[int]] = []
        for s in seq_list:
            pad_n = pad_len - len(s)
            ids_out.append(s + [self.pad_id] * pad_n)
            mask_out.append([1] * len(s) + [0] * pad_n)
            type_out.append([0] * pad_len)
        return ids_out, mask_out, type_out


# ---------------------------------------------------------------------------
# Vector Packing & CPU ONNX Embedder
# ---------------------------------------------------------------------------


def _normalize_list(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return [0.0] * len(vec)
    inv = 1.0 / norm
    return [v * inv for v in vec]


def pack_vec(vec: Any) -> bytes:
    """Pack a normalized 1D float vector into compact little-endian float16 bytes."""
    if np is not None:
        arr = np.asarray(vec, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(arr))
        if norm > 1e-12:
            arr = arr / norm
        return arr.astype('<f2').tobytes()
    vals = _normalize_list([float(x) for x in vec])
    return struct.pack(f'<{len(vals)}e', *vals)


def unpack_vec_list(blob: bytes, dim: int) -> list[float]:
    if len(blob) == dim * 2:
        return list(struct.unpack(f'<{dim}e', blob))
    if len(blob) == dim * 4:
        return list(struct.unpack(f'<{dim}f', blob))
    raise ValueError(f'unexpected vector blob length {len(blob)} for dim={dim}')


def resolve_embedding_model_dir(cfg: dict[str, Any] | None = None) -> str | None:
    cfg = cfg or {}
    cands: list[str] = []
    if cfg.get('embedding_model_dir'):
        cands.append(str(cfg['embedding_model_dir']))
    env_dir = (os.environ.get('REENG_EMBED_MODEL_DIR') or os.environ.get('RECALL_EMBED_MODEL_DIR') or '').strip()
    if env_dir:
        cands.append(env_dir)
    cands.extend([
        os.path.expanduser('~/.cache/reeng/models/bge-small-zh-v1.5'),
        os.path.expanduser('~/.cache/recall/models/bge-small-zh-v1.5'),
    ])
    for d in cands:
        if os.path.isdir(d) and os.path.isfile(os.path.join(d, 'vocab.txt')):
            for fname in ('model_quantized.onnx', 'model.onnx'):
                if os.path.isfile(os.path.join(d, fname)):
                    return d
    return None


class BgeOnnxEmbedder:
    """Strictly CPU-only ONNX Runtime embedder for BAAI/bge-small-zh-v1.5 (0 MiB GPU VRAM)."""

    def __init__(
        self,
        model_dir: str,
        *,
        model_id: str = DEFAULT_MODEL_ID,
        max_len: int = 256,
        query_prefix: str = DEFAULT_QUERY_PREFIX,
        num_threads: int | None = None,
    ) -> None:
        if ort is None or np is None:
            raise RuntimeError('onnxruntime and numpy are required for BgeOnnxEmbedder')
        vocab_path = os.path.join(model_dir, 'vocab.txt')
        onnx_path = None
        for fname in ('model_quantized.onnx', 'model.onnx'):
            cand = os.path.join(model_dir, fname)
            if os.path.isfile(cand):
                onnx_path = cand
                break
        if not onnx_path or not os.path.isfile(vocab_path):
            raise FileNotFoundError(f'BGE ONNX model or vocab.txt missing in {model_dir}')

        self.model_dir = model_dir
        self.model_id = str(model_id)
        self.max_len = max(32, int(max_len))
        self.query_prefix = str(query_prefix or '')
        self.tokenizer = BertWordPieceTokenizer(vocab_path, do_lower_case=True)

        so = ort.SessionOptions()
        so.intra_op_num_threads = int(num_threads or min(8, os.cpu_count() or 4))
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(onnx_path, sess_options=so, providers=['CPUExecutionProvider'])
        self._input_names = {inp.name for inp in self.session.get_inputs()}
        self._lock = threading.Lock()
        probe = self.embed_documents(['test'])
        self.dim = int(len(probe[0]))

    def _run_batch(self, texts: list[str]) -> list[Any]:
        if not texts:
            return []
        ids, mask, ttypes = self.tokenizer.encode_batch(texts, max_len=self.max_len)
        feeds: dict[str, Any] = {
            'input_ids': np.asarray(ids, dtype=np.int64),
            'attention_mask': np.asarray(mask, dtype=np.int64),
        }
        if 'token_type_ids' in self._input_names:
            feeds['token_type_ids'] = np.asarray(ttypes, dtype=np.int64)
        with self._lock:
            outputs = self.session.run(None, feeds)
        hidden = np.asarray(outputs[0], dtype=np.float32)
        cls_vecs = hidden[:, 0, :] if hidden.ndim == 3 else hidden
        norms = np.linalg.norm(cls_vecs, axis=1, keepdims=True)
        norms = np.where(norms > 1e-12, norms, 1.0)
        normed = cls_vecs / norms
        return [normed[i] for i in range(normed.shape[0])]

    def embed_documents(self, texts: list[str], *, batch_size: int = 32) -> list[Any]:
        out: list[Any] = []
        bs = max(1, int(batch_size))
        for i in range(0, len(texts), bs):
            out.extend(self._run_batch(texts[i : i + bs]))
        return out

    def embed_query(self, query: str) -> Any:
        q = (self.query_prefix + str(query or '').strip()) if self.query_prefix else str(query or '').strip()
        return self._run_batch([q])[0]


_EMBEDDER_LOCK = threading.Lock()
_EMBEDDER_CACHE: dict[str, BgeOnnxEmbedder] = {}


def get_default_embedder(cfg: dict[str, Any] | None = None) -> BgeOnnxEmbedder | None:
    """Return a cached CPU BgeOnnxEmbedder if onnxruntime + model files exist, else None."""
    if ort is None or np is None:
        return None
    mdir = resolve_embedding_model_dir(cfg)
    if not mdir:
        return None
    with _EMBEDDER_LOCK:
        cached = _EMBEDDER_CACHE.get(mdir)
        if cached is not None:
            return cached
        try:
            emb = BgeOnnxEmbedder(mdir)
        except Exception:  # noqa: BLE001
            return None
        _EMBEDDER_CACHE[mdir] = emb
        return emb


# ---------------------------------------------------------------------------
# Content Builders & Incremental Sync (Zero Lock Held During Inference)
# ---------------------------------------------------------------------------


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def _l2_payload_to_embed_text(payload_json: str) -> str:
    try:
        pj = json.loads(payload_json or '{}')
    except (TypeError, ValueError):
        return ''
    if not isinstance(pj, dict):
        return ''
    parts: list[str] = []
    parts.append(l2.scene_title(pj))
    topics = [str(t).strip() for t in (pj.get('topics') or []) if str(t).strip()]
    if topics:
        parts.append('主题: ' + '、'.join(topics[:6]))
    for b in (pj.get('summary_bullets') or [])[:6]:
        if isinstance(b, dict) and b.get('text'):
            parts.append(str(b['text']).strip())
    for d in (pj.get('decisions') or [])[:5]:
        if isinstance(d, dict) and d.get('statement'):
            parts.append('决定: ' + str(d['statement']).strip())
    for c in (pj.get('commitments') or [])[:5]:
        if isinstance(c, dict) and c.get('what'):
            parts.append('承诺: ' + str(c['what']).strip())
    for a in (pj.get('action_items') or [])[:5]:
        if isinstance(a, dict) and a.get('title'):
            parts.append('待办: ' + str(a['title']).strip())
    for q in (pj.get('open_questions') or [])[:4]:
        if isinstance(q, dict) and q.get('question'):
            parts.append('问题: ' + str(q['question']).strip())
    return '\n'.join(p for p in parts if p)[:1200]


def _collect_candidates_for_type(con: sqlite3.Connection, entity_type: str) -> list[tuple[str, str | None, str]]:
    """Return list of `(entity_id, scene_id, text)` tuples for `entity_type`."""
    rows_out: list[tuple[str, str | None, str]] = []
    if entity_type == 'memory_fact':
        if not rfts.has_table(con, 'memory_facts'):
            return []
        sql = (
            'SELECT mf.fact_id, mf.source_scene_id, mf.fact_type, mf.predicate, mf.object_value, '
            'COALESCE(sr.display_name, mf.subject_ref) AS subject '
            'FROM memory_facts mf LEFT JOIN speaker_registry sr ON sr.speaker_ref = mf.subject_ref '
            "WHERE mf.status = 'active' ORDER BY mf.valid_from_ms DESC"
        )
        for r in con.execute(sql):
            txt = f"[{r['fact_type']}] {r['subject']} {r['predicate']}: {r['object_value']}".strip()
            if txt:
                rows_out.append((str(r['fact_id']), r['source_scene_id'], txt[:600]))
        return rows_out

    if entity_type == 'l2_scene':
        if not (rfts.has_table(con, 'l2_extractions') and rfts.has_table(con, 'l1_scenes')):
            return []
        sql = (
            'SELECT l.scene_id, l.payload_json '
            'FROM l2_extractions l JOIN l1_scenes s ON s.scene_id = l.scene_id '
            "WHERE l.is_active = 1 AND s.lifecycle != 'tombstoned' "
            "AND l.extraction_status IN ('ok', 'commentary_only', 'provisional') "
            'ORDER BY s.start_ms DESC'
        )
        for r in con.execute(sql):
            txt = _l2_payload_to_embed_text(str(r['payload_json'] or ''))
            if txt:
                rows_out.append((str(r['scene_id']), str(r['scene_id']), txt))
        return rows_out

    if entity_type == 'l0_utterance':
        if not rfts.has_table(con, 'l0_utterances'):
            return []
        # The live scene of each utterance: re-segmentation moves utterances and leaves their old links behind
        sql = (
            'SELECT u.utterance_id, live.scene_id, u.text_clean '
            'FROM l0_utterances u LEFT JOIN ('
            '  SELECT su.utterance_id, MIN(su.scene_id) AS scene_id FROM l1_scene_utterances su '
            "  JOIN l1_scenes s ON s.scene_id = su.scene_id WHERE s.lifecycle != 'tombstoned' GROUP BY su.utterance_id"
            ') live ON live.utterance_id = u.utterance_id '
            'WHERE length(trim(u.text_clean)) >= ? '
            'ORDER BY u.start_ms DESC'
        )
        for r in con.execute(sql, (_MIN_UTTERANCE_CHARS,)):
            txt = str(r['text_clean'] or '').strip()
            if len(txt) >= _MIN_UTTERANCE_CHARS:
                rows_out.append((str(r['utterance_id']), r['scene_id'], txt[:400]))
        return rows_out

    raise ValueError(f'unsupported entity_type: {entity_type!r}')


def sync_embeddings(
    con: sqlite3.Connection,
    embedder: Any,
    *,
    entity_types: tuple[str, ...] | list[str] = ('memory_fact', 'l2_scene', 'l0_utterance'),
    batch_size: int = 64,
    max_items_per_type: int | None = None,
) -> dict[str, Any]:
    """Index new and changed entities into `semantic_embeddings`; no write lock is held during inference."""
    t0 = time.perf_counter()
    sem_schema.ensure_semantic_schema(con)
    model_id = str(getattr(embedder, 'model_id', DEFAULT_MODEL_ID))
    summary: dict[str, Any] = {'ok': True, 'model_id': model_id, 'types': {}, 'embedded_total': 0, 'pruned_total': 0}

    for etype in entity_types:
        if etype not in VALID_ENTITY_TYPES:
            raise ValueError(f'invalid entity_type: {etype!r}')
        cands = _collect_candidates_for_type(con, etype)
        existing = {
            str(r['entity_id']): (str(r['content_hash']), r['scene_id'])
            for r in con.execute(
                'SELECT entity_id, content_hash, scene_id FROM semantic_embeddings WHERE entity_type = ? '
                'AND model_id = ?',
                (etype, model_id),
            )
        }
        live_ids = {eid for eid, _, _ in cands}
        stale_ids = [eid for eid in existing if eid not in live_ids]

        to_embed: list[tuple[str, str | None, str, str]] = []
        moved: list[tuple[str | None, str]] = []  # same text, now in another scene: no new vector needed
        for eid, sid, txt in cands:
            ch = _text_hash(txt)
            old_hash, old_sid = existing.get(eid, (None, None))
            if old_hash != ch:
                to_embed.append((eid, sid, txt, ch))
            elif old_sid != sid:
                moved.append((sid, eid))
        if max_items_per_type is not None and len(to_embed) > int(max_items_per_type):
            to_embed = to_embed[: int(max_items_per_type)]

        # Run CPU ONNX inference strictly OUTSIDE any SQLite write transaction
        embedded_cnt = 0
        bs = max(1, int(batch_size))
        for i in range(0, len(to_embed), bs):
            chunk = to_embed[i : i + bs]
            vecs = embedder.embed_documents([c[2] for c in chunk], batch_size=bs)
            now_ms = int(time.time() * 1000)
            rows_to_write = []
            for (eid, sid, _txt, ch), vec in zip(chunk, vecs, strict=True):
                dim = int(len(vec))
                rows_to_write.append((etype, eid, sid, model_id, dim, ch, pack_vec(vec), now_ms))
            outer_tx = con.in_transaction
            if not outer_tx:
                con.execute('BEGIN IMMEDIATE')
            try:
                con.executemany(
                    'INSERT INTO semantic_embeddings (entity_type, entity_id, scene_id, model_id, dim, content_hash, '
                    'vec_blob, updated_at_ms) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(entity_type, entity_id, model_id) DO UPDATE SET '
                    'scene_id=excluded.scene_id, dim=excluded.dim, content_hash=excluded.content_hash, '
                    'vec_blob=excluded.vec_blob, updated_at_ms=excluded.updated_at_ms',
                    rows_to_write,
                )
                if not outer_tx:
                    con.commit()
            except BaseException:
                if not outer_tx and con.in_transaction:
                    con.rollback()
                raise
            embedded_cnt += len(rows_to_write)

        pruned_cnt = 0
        if stale_ids or moved:
            outer_tx = con.in_transaction
            if not outer_tx:
                con.execute('BEGIN IMMEDIATE')
            try:
                con.executemany(
                    'DELETE FROM semantic_embeddings WHERE entity_type = ? AND entity_id = ? AND model_id = ?',
                    [(etype, eid, model_id) for eid in stale_ids],
                )
                now_ms = int(time.time() * 1000)  # a new timestamp also makes readers reload their cached matrix
                con.executemany(
                    'UPDATE semantic_embeddings SET scene_id = ?, updated_at_ms = ? '
                    'WHERE entity_type = ? AND entity_id = ? AND model_id = ?',
                    [(sid, now_ms, etype, eid, model_id) for sid, eid in moved],
                )
                if not outer_tx:
                    con.commit()
            except BaseException:
                if not outer_tx and con.in_transaction:
                    con.rollback()
                raise
            pruned_cnt = len(stale_ids)

        summary['types'][etype] = {
            'candidates': len(cands),
            'embedded': embedded_cnt,
            'skipped_unchanged': len(cands) - len(to_embed)
            if max_items_per_type is None
            else max(0, len(existing) - pruned_cnt),
            'pruned': pruned_cnt,
            'moved': len(moved),
        }
        summary['embedded_total'] += embedded_cnt
        summary['pruned_total'] += pruned_cnt

    summary['took_ms'] = round((time.perf_counter() - t0) * 1000.0, 2)
    return summary


# ---------------------------------------------------------------------------
# Cached Fast Vector Cosine Search (?mode=ro Safe)
# ---------------------------------------------------------------------------

_VEC_CACHE_LOCK = threading.Lock()
_VEC_MATRIX_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}


def clear_vec_cache() -> None:
    with _VEC_CACHE_LOCK:
        _VEC_MATRIX_CACHE.clear()


def _db_cache_id(con: sqlite3.Connection) -> str:
    try:
        rows = con.execute('PRAGMA database_list').fetchall()
        for r in rows:
            if r[1] == 'main':
                return str(r[2] or f'mem:{id(con)}')
    except sqlite3.Error:
        pass
    return f'mem:{id(con)}'


def _load_matrix_cached(
    con: sqlite3.Connection,
    entity_type: str,
    model_id: str,
) -> dict[str, Any] | None:
    stat = con.execute(
        'SELECT COUNT(*), COALESCE(MAX(updated_at_ms), 0), COALESCE(MAX(dim), 0) '
        'FROM semantic_embeddings WHERE entity_type = ? AND model_id = ?',
        (entity_type, model_id),
    ).fetchone()
    if not stat or int(stat[0] or 0) == 0:
        return None
    row_cnt, max_ts, dim = int(stat[0]), int(stat[1]), int(stat[2])
    db_id = _db_cache_id(con)
    ckey = (db_id, entity_type, model_id)
    sig = (row_cnt, max_ts, dim)

    if not db_id.startswith('mem:'):
        with _VEC_CACHE_LOCK:
            cached = _VEC_MATRIX_CACHE.get(ckey)
            if cached is not None and cached['sig'] == sig:
                return cached

    rows = con.execute(
        'SELECT entity_id, scene_id, dim, vec_blob FROM semantic_embeddings WHERE entity_type = ? AND model_id = ?',
        (entity_type, model_id),
    ).fetchall()
    entity_ids: list[str] = []
    scene_ids: list[str | None] = []
    blobs: list[bytes] = []
    for r in rows:
        if int(r[2]) != dim:
            continue
        entity_ids.append(str(r[0]))
        scene_ids.append(str(r[1]) if r[1] is not None else None)
        blobs.append(bytes(r[3]))
    if not entity_ids:
        return None

    if np is not None and len(blobs[0]) == dim * 2:
        mat = np.frombuffer(b''.join(blobs), dtype='<f2').reshape(len(entity_ids), dim).astype(np.float32)
        entry = {
            'sig': sig, 'dim': dim, 'entity_ids': entity_ids, 'scene_ids': scene_ids, 'mat_np': mat, 'mat_list': None,
        }
    else:
        mat_list = [unpack_vec_list(b, dim) for b in blobs]
        entry = {
            'sig': sig, 'dim': dim, 'entity_ids': entity_ids, 'scene_ids': scene_ids, 'mat_np': None,
            'mat_list': mat_list,
        }

    if not db_id.startswith('mem:'):
        with _VEC_CACHE_LOCK:
            if len(_VEC_MATRIX_CACHE) > 24:
                _VEC_MATRIX_CACHE.clear()
            _VEC_MATRIX_CACHE[ckey] = entry
    return entry


def search_vectors(
    con: sqlite3.Connection,
    query: str,
    *,
    entity_type: str,
    limit: int = 12,
    min_score: float = DEFAULT_MIN_SCORE,
    exclude_scene_ids: set[str] | frozenset[str] | None = None,
    only_scene_ids: set[str] | frozenset[str] | None = None,
    embedder: Any = None,
    cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Run cosine similarity search against `semantic_embeddings` on a read-only connection."""
    q = str(query or '').strip()
    if not q or not rfts.has_table(con, 'semantic_embeddings'):
        return []
    emb = embedder if embedder is not None else get_default_embedder(cfg)
    if emb is None:
        return []
    model_id = str(getattr(emb, 'model_id', DEFAULT_MODEL_ID))
    cached = _load_matrix_cached(con, entity_type, model_id)
    if cached is None:
        return []

    q_vec = emb.embed_query(q)
    excluded = set(exclude_scene_ids) if exclude_scene_ids else set()
    eids = cached['entity_ids']
    sids = cached['scene_ids']

    scored: list[tuple[float, int]] = []
    if np is not None and cached['mat_np'] is not None:
        qv = np.asarray(q_vec, dtype=np.float32).reshape(-1)
        if qv.shape[0] != cached['dim']:
            return []
        qnorm = float(np.linalg.norm(qv))
        if qnorm > 1e-12:
            qv = qv / qnorm
        sims = cached['mat_np'] @ qv
        idxs = np.where(sims >= float(min_score))[0]
        if idxs.size == 0:
            return []
        order = idxs[np.argsort(-sims[idxs])]
        for idx_np in order:
            idx = int(idx_np)
            sid = sids[idx]
            if only_scene_ids is not None and sid not in only_scene_ids:
                continue
            if excluded and sid and sid in excluded:
                continue
            scored.append((float(sims[idx]), idx))
            if len(scored) >= int(limit):
                break
    else:
        qv_list = _normalize_list([float(x) for x in q_vec])
        if len(qv_list) != cached['dim']:
            return []
        for idx, row_vec in enumerate(cached['mat_list'] or []):
            sid = sids[idx]
            if only_scene_ids is not None and sid not in only_scene_ids:
                continue
            if excluded and sid and sid in excluded:
                continue
            sim = sum(a * b for a, b in zip(row_vec, qv_list, strict=True))
            if sim >= float(min_score):
                scored.append((float(sim), idx))
        scored.sort(key=lambda x: -x[0])
        scored = scored[: int(limit)]

    return [
        {
            'entity_type': entity_type,
            'entity_id': eids[idx],
            'scene_id': sids[idx],
            'score': round(sc, 4),
        }
        for sc, idx in scored
    ]


def query_vec_status(con: sqlite3.Connection, *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read-only summary of `semantic_embeddings` coverage and local CPU model availability."""
    mdir = resolve_embedding_model_dir(cfg)
    counts: dict[str, int] = {}
    by_model: dict[str, int] = {}
    if rfts.has_table(con, 'semantic_embeddings'):
        for r in con.execute('SELECT entity_type, COUNT(*) FROM semantic_embeddings GROUP BY entity_type'):
            counts[str(r[0])] = int(r[1])
        for r in con.execute('SELECT model_id, COUNT(*) FROM semantic_embeddings GROUP BY model_id'):
            by_model[str(r[0])] = int(r[1])
    return {
        'ok': True,
        'onnxruntime_installed': ort is not None,
        'numpy_installed': np is not None,
        'model_dir': mdir,
        'model_ready': bool(mdir and ort is not None and np is not None),
        'embeddings_total': sum(counts.values()),
        'embeddings_by_type': counts,
        'embeddings_by_model': by_model,
    }
