"""reeng_diarize.py — CPU-only CAM++ speaker diarization for mobile/imported and WIN screen-source audio.

Architecture invariants:
- Strictly CPU-only (`CUDA_VISIBLE_DEVICES=-1`, `ORT_DISABLE_CUDA=1`, `provider='cpu'`).
- Reuses `sherpa_onnx.SpeakerEmbeddingExtractor` (`3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx`).
- Mobile/imported recordings enforce the 3-tier duration gate:
  - < 1.0s: Skip (`spk:unknown`)
  - 1.0s–2.0s: MatchOnly (`speaker_provisional=1`, never creates new centroid)
  - >= 2.0s: MatchAndLearn (matches or allocates `spk:mobile:<device>:<local_id>`)
- WIN screen-source utterances (`diarize_source_utterances`) run in Match-Only + margin-gated mode
  against confirmed/claimed multi-device voiceprints without mutating `raw_speaker_id` or drifting
  confirmed centroids, tracked incrementally via `settings.win_diarize_max_id`.
- Never holds SQLite write locks during audio decode or CAM++ embedding inference.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable
from typing import Any

import numpy as np
import reeng_fts as rfts
import screen_source as ssrc

DEFAULT_SPEAKER_MODEL = (
    os.environ.get('REENG_SPEAKER_MODEL')
    or os.environ.get('RECALL_SPEAKER_MODEL')
    or os.path.expanduser('~/.cache/reeng/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx')
)
MODEL_ID = 'campplus_zh_cn_16k'
SR = 16000
MIN_IDENTIFY_SECS = 1.0
MIN_LEARN_SECS = 2.0
DEFAULT_MATCH_THRESHOLD = 0.56
DEFAULT_UPDATE_THRESHOLD = 0.66
DEFAULT_MOBILE_UPDATE_MIN_MARGIN = 0.08
CONFIRMED_FREEZE_MIN_SAMPLES = 20
DEFAULT_NUM_THREADS = 4
WIN_DIARIZE_WM_KEY = 'win_diarize_max_id'
WIN_DIARIZE_LAST_KEY = 'win_diarize_last_json'
DEFAULT_WIN_MATCH_THRESHOLD = 0.60
DEFAULT_WIN_SHORT_MATCH_THRESHOLD = 0.64
DEFAULT_WIN_MIN_MARGIN = 0.10
DEFAULT_WIN_SHORT_MIN_MARGIN = 0.12
# ReEng-owned WIN clustering (`cluster_win_unknowns`). The screen source's own speaker buckets
# mix many voices (esp. 1-2s fragments), so gallery misses are grouped per day by offline
# average-linkage clustering into `spk:wincl:<n>` instead.
WIN_CLUSTER_DEVICE = 'wincl'
WIN_CLUSTER_MIN_MS = 2_500   # > 2.000s so the recorder's fixed 2s filler slices never take part
WIN_CLUSTER_MAX_MS = 20_000  # longer "utterances" are usually multi-speaker run-ons
DEFAULT_WIN_CLUSTER_LINK_THRESHOLD = 0.50   # average-linkage cosine to merge two groups
DEFAULT_WIN_CLUSTER_MIN_SIZE = 3            # smaller groups stay spk:unknown
DEFAULT_WIN_CLUSTER_JOIN_THRESHOLD = 0.70   # centroid-to-centroid: join an unnamed wincl from an earlier run
DEFAULT_WIN_CLUSTER_SUGGEST_THRESHOLD = 0.55  # propose "this cluster is <known person>" as a claim
DEFAULT_WIN_CLUSTER_SUGGEST_MARGIN = 0.10     # ... only when clearly closer to that person than to the runner-up
DEFAULT_WIN_CLUSTER_SUGGEST_MIN_SAMPLES = 4
DEFAULT_WIN_CLUSTER_SUGGEST_MIN_COHESION = 0.55  # mean pairwise cosine of the run's members
WIN_CLUSTER_GALLERY_MIN_SAMPLES = 5  # an approved wincl centroid needs this many samples to act as a prototype
WIN_CLUSTER_MIN_TEXT_CHARS = 4  # '.', 'I.', '嗯' etc. are usually hallucinated/noise segments
WIN_CLUSTER_EXCLUDED_SCENE_TYPES = ('media_consumption', 'ambient_noise')

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS speaker_voiceprints (
  speaker_ref    TEXT PRIMARY KEY,
  device_id      TEXT NOT NULL,
  local_id       INTEGER NOT NULL,
  dim            INTEGER NOT NULL,
  sample_count   INTEGER NOT NULL DEFAULT 1,
  embedding_blob BLOB NOT NULL,
  model_id       TEXT NOT NULL,
  updated_at_ms  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vp_device ON speaker_voiceprints(device_id, local_id);
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


def _l2_norm(vec: np.ndarray) -> np.ndarray | None:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return None
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm <= 1e-8:
        return None
    return np.ascontiguousarray(arr / norm, dtype=np.float32)


def ensure_voiceprint_schema(con: sqlite3.Connection) -> None:
    """Create speaker_voiceprints idempotently without committing caller transactions."""
    for stmt in _SCHEMA_SQL.strip().split(';'):
        s = stmt.strip()
        if s:
            con.execute(s)


def is_available() -> bool:
    os.environ['CUDA_VISIBLE_DEVICES'] = '-1'
    os.environ['ORT_DISABLE_CUDA'] = '1'
    try:
        import sherpa_onnx
        return hasattr(sherpa_onnx, 'SpeakerEmbeddingExtractor')
    except ImportError:
        return False


def model_available(model_path: str | None = None) -> bool:
    path = model_path or DEFAULT_SPEAKER_MODEL
    return bool(path and os.path.isfile(path) and is_available())


def model_missing(model_path: str | None = None) -> str:
    """Why speaker matching is skipped, for logs and results (the model is optional: callers skip without it)."""
    path = model_path or DEFAULT_SPEAKER_MODEL
    if not (path and os.path.isfile(path)):
        return f'CAM++ speaker model not found: {path} (set REENG_SPEAKER_MODEL)'
    return 'sherpa-onnx is not installed (pip install sherpa-onnx)'


class CamPlusExtractor:
    """Lazy CPU-only CAM++ speaker embedding extractor via sherpa-onnx."""

    def __init__(self, model_path: str | None = None, *, num_threads: int = DEFAULT_NUM_THREADS) -> None:
        self.model_path = model_path or DEFAULT_SPEAKER_MODEL
        self.num_threads = int(num_threads)
        self._extractor: Any = None

    def _ensure_extractor(self) -> Any:
        if self._extractor is not None:
            return self._extractor
        if not self.model_path or not os.path.isfile(self.model_path):
            raise FileNotFoundError(f'CAM++ speaker model not found: {self.model_path}')
        os.environ['CUDA_VISIBLE_DEVICES'] = '-1'
        os.environ['ORT_DISABLE_CUDA'] = '1'
        import sherpa_onnx

        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=self.model_path,
            num_threads=self.num_threads,
            debug=False,
            provider='cpu',
        )
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        return self._extractor

    def _compute_single(self, seg: np.ndarray, sr: int) -> np.ndarray | None:
        ext = self._ensure_extractor()
        stream = ext.create_stream()
        stream.accept_waveform(sr, np.ascontiguousarray(seg, dtype=np.float32))
        stream.input_finished()
        if hasattr(ext, 'is_ready') and not ext.is_ready(stream):
            return None
        emb = ext.compute(stream)
        return _l2_norm(np.asarray(emb, dtype=np.float32))

    def embed(self, samples: np.ndarray, sr: int = SR) -> np.ndarray | None:
        if len(samples) < int(MIN_IDENTIFY_SECS * sr):
            return None
        dur_s = len(samples) / float(sr)
        if dur_s <= 12.0:
            return self._compute_single(samples, sr)
        win_len = int(6.0 * sr)
        max_start = max(0, len(samples) - win_len)
        starts = [0, max_start // 2, max_start]
        vecs: list[np.ndarray] = []
        for st in starts:
            v = self._compute_single(samples[st : st + win_len], sr)
            if v is not None:
                vecs.append(v)
        if not vecs:
            return None
        return _l2_norm(np.mean(vecs, axis=0))


_DEFAULT_EXTRACTOR: CamPlusExtractor | None = None
_DEFAULT_MODEL_PATH: str | None = None


def default_embed_fn(samples: np.ndarray, sr: int = SR, *, model_path: str | None = None) -> np.ndarray | None:
    global _DEFAULT_EXTRACTOR, _DEFAULT_MODEL_PATH
    eff_path = model_path or DEFAULT_SPEAKER_MODEL
    if _DEFAULT_EXTRACTOR is None or eff_path != _DEFAULT_MODEL_PATH:
        _DEFAULT_EXTRACTOR = CamPlusExtractor(model_path=eff_path)
        _DEFAULT_MODEL_PATH = eff_path
    return _DEFAULT_EXTRACTOR.embed(samples, sr=sr)


def _load_aliases(con: sqlite3.Connection) -> dict[str, str]:
    if not rfts.has_table(con, 'speaker_aliases'):
        return {}
    return {
        str(r['raw_speaker_key']): str(r['speaker_ref'])
        for r in con.execute('SELECT raw_speaker_key, speaker_ref FROM speaker_aliases')
    }


def _resolve_mobile_ref(device_id: str, local_id: int, aliases: dict[str, str]) -> tuple[str, str]:
    raw_key = f'mobile:{device_id}:{local_id}'
    default_ref = f'spk:{raw_key}'
    target = aliases.get(raw_key) or aliases.get(default_ref) or default_ref
    return raw_key, target


def diarize_utterances(
    con: sqlite3.Connection,
    device_id: str,
    samples: np.ndarray,
    utt_specs: list[dict[str, Any]],
    *,
    embed_fn: Callable[[np.ndarray], np.ndarray | None] | None = None,
    model_path: str | None = None,
    match_threshold: float = DEFAULT_MATCH_THRESHOLD,
    update_threshold: float = DEFAULT_UPDATE_THRESHOLD,
    sr: int = SR,
) -> dict[str, Any]:
    """Assign `spk:mobile:<device>:<local>` speakers to utterances using 3-tier gating & persistent centroids."""
    t0 = _now_ms()
    ensure_voiceprint_schema(con)
    if not utt_specs:
        return {
            'ok': True,
            'total': 0,
            'assigned': 0,
            'skipped_short': 0,
            'match_only_miss': 0,
            'new_speakers': 0,
            'unique_speakers': 0,
            'took_ms': 0,
        }

    if embed_fn is None:
        eff_model = model_path or DEFAULT_SPEAKER_MODEL
        if not model_available(eff_model):
            return {
                'ok': True,
                'skipped': 'camplus_unavailable',
                'missing': model_missing(eff_model),
                'total': len(utt_specs),
                'assigned': 0,
                'took_ms': _now_ms() - t0,
            }
        embed_fn = functools.partial(default_embed_fn, sr=sr, model_path=eff_model)

    # Read existing centroids + aliases BEFORE computing embeddings
    centroids: dict[int, dict[str, Any]] = {}
    max_local_id = 0
    for r in con.execute(
        'SELECT speaker_ref, local_id, dim, sample_count, embedding_blob '
        'FROM speaker_voiceprints WHERE device_id = ? ORDER BY local_id ASC',
        (device_id,),
    ):
        lid = int(r['local_id'])
        max_local_id = max(max_local_id, lid)
        vec = np.frombuffer(r['embedding_blob'], dtype=np.float32)
        norm_vec = _l2_norm(vec)
        if norm_vec is not None and norm_vec.size == int(r['dim']):
            centroids[lid] = {
                'speaker_ref': str(r['speaker_ref']),
                'local_id': lid,
                'sample_count': int(r['sample_count']),
                'vec': norm_vec,
                'dirty': False,
                'is_new': False,
            }
    aliases = _load_aliases(con)
    confirmed_refs: set[str] = set()
    if rfts.has_table(con, 'speaker_registry'):
        for r in con.execute(
            "SELECT speaker_ref FROM speaker_registry WHERE calibration_state = 'confirmed'"
        ):
            confirmed_refs.add(str(r['speaker_ref']))

    # Compute embeddings strictly OUTSIDE any SQLite write transaction
    learn_items: list[tuple[dict[str, Any], np.ndarray]] = []
    match_only_items: list[tuple[dict[str, Any], np.ndarray]] = []
    skipped_short = 0

    for spec in utt_specs:
        off_ms = max(0, int(spec.get('offset_ms', 0)))
        dur_ms = max(0, int(spec.get('dur_ms', 0)))
        dur_s = dur_ms / 1000.0
        if dur_s < MIN_IDENTIFY_SECS:
            skipped_short += 1
            continue
        i0 = int(round(off_ms * sr / 1000.0))
        i1 = int(round((off_ms + dur_ms) * sr / 1000.0))
        seg = samples[i0:i1]
        if len(seg) < int(MIN_IDENTIFY_SECS * sr):
            skipped_short += 1
            continue
        vec = embed_fn(seg)
        norm_vec = _l2_norm(vec) if vec is not None else None
        if norm_vec is None:
            skipped_short += 1
            continue
        if dur_s >= MIN_LEARN_SECS:
            learn_items.append((spec, norm_vec))
        else:
            match_only_items.append((spec, norm_vec))

    assignments: list[tuple[str, str, str, float, int]] = []
    new_speakers = 0
    match_only_miss = 0
    used_lids: set[int] = set()

    def _best_match(vec: np.ndarray) -> tuple[int | None, float, float]:
        best_lid: int | None = None
        best_score = -1.0
        second_score = -1.0
        for lid, cinfo in centroids.items():
            cvec = cinfo['vec']
            if cvec.shape != vec.shape:
                continue
            sc = float(np.dot(vec, cvec))
            if sc > best_score:
                second_score = best_score
                best_score = sc
                best_lid = lid
            elif sc > second_score:
                second_score = sc
        if second_score < -0.5:
            second_score = 0.0
        return best_lid, best_score, second_score

    # Pass 1: MatchAndLearn (>= 2.0s)
    for spec, vec in learn_items:
        best_lid, best_score, second_score = _best_match(vec)
        if best_lid is not None and best_score >= match_threshold:
            lid = best_lid
            conf = round(min(0.99, max(0.50, best_score)), 4)
            cinfo = centroids[lid]
            _, resolved_ref = _resolve_mobile_ref(device_id, lid, aliases)
            is_frozen = (
                (cinfo['speaker_ref'] in confirmed_refs or resolved_ref in confirmed_refs)
                and int(cinfo['sample_count']) >= CONFIRMED_FREEZE_MIN_SAMPLES
            )
            margin_ok = len(centroids) < 2 or (best_score - second_score) >= DEFAULT_MOBILE_UPDATE_MIN_MARGIN
            if best_score >= update_threshold and margin_ok and not is_frozen:
                w = min(int(cinfo['sample_count']), 20)
                updated = _l2_norm(cinfo['vec'] * w + vec)
                if updated is not None:
                    cinfo['vec'] = updated
                cinfo['sample_count'] += 1
                cinfo['dirty'] = True
        else:
            max_local_id += 1
            lid = max_local_id
            centroids[lid] = {
                'speaker_ref': f'spk:mobile:{device_id}:{lid}',
                'local_id': lid,
                'sample_count': 1,
                'vec': vec,
                'dirty': True,
                'is_new': True,
            }
            new_speakers += 1
            conf = 0.80
        raw_key, spk_ref = _resolve_mobile_ref(device_id, lid, aliases)
        assignments.append((str(spec['utterance_id']), raw_key, spk_ref, conf, 0))
        used_lids.add(lid)

    # Pass 2: MatchOnly (1.0s <= dur < 2.0s)
    for spec, vec in match_only_items:
        best_lid, best_score, _ = _best_match(vec)
        if best_lid is not None and best_score >= match_threshold:
            conf = round(min(0.99, max(0.50, best_score)), 4)
            raw_key, spk_ref = _resolve_mobile_ref(device_id, best_lid, aliases)
            assignments.append((str(spec['utterance_id']), raw_key, spk_ref, conf, 1))
            used_lids.add(best_lid)
        else:
            match_only_miss += 1

    now = _now_ms()
    dirty_centroids = [c for c in centroids.values() if c['dirty']]
    if assignments or dirty_centroids:
        has_registry = rfts.has_table(con, 'speaker_registry')
        outer_tx = con.in_transaction
        if not outer_tx:
            con.execute('BEGIN IMMEDIATE')
        try:
            for cinfo in dirty_centroids:
                con.execute(
                    'INSERT INTO speaker_voiceprints '
                    '(speaker_ref, device_id, local_id, dim, sample_count, embedding_blob, model_id, updated_at_ms) '
                    'VALUES (?,?,?,?,?,?,?,?) '
                    'ON CONFLICT(speaker_ref) DO UPDATE SET '
                    'sample_count=excluded.sample_count, embedding_blob=excluded.embedding_blob, '
                    'model_id=excluded.model_id, updated_at_ms=excluded.updated_at_ms',
                    (
                        cinfo['speaker_ref'], device_id, cinfo['local_id'],
                        int(cinfo['vec'].size), int(cinfo['sample_count']),
                        sqlite3.Binary(cinfo['vec'].tobytes()), MODEL_ID, now,
                    ),
                )
                if has_registry:
                    con.execute(
                        'INSERT OR IGNORE INTO speaker_registry '
                        "(speaker_ref, display_name, name_source, is_self, calibration_state, updated_at_ms) "
                        "VALUES (?, ?, 'diarization_label', 0, 'uncalibrated', ?)",
                        (cinfo['speaker_ref'], f'手机说话人 {cinfo["local_id"]}', now),
                    )
            for uid, raw_key, spk_ref, conf, prov in assignments:
                con.execute(
                    'UPDATE l0_utterances SET raw_speaker_id=?, speaker_ref=?, speaker_confidence=?, '
                    'speaker_provisional=?, updated_at_ms=? WHERE utterance_id=?',
                    (raw_key, spk_ref, conf, prov, now, uid),
                )
            if not outer_tx:
                con.commit()
        except BaseException:
            if not outer_tx and con.in_transaction:
                con.rollback()
            raise

    return {
        'ok': True,
        'total': len(utt_specs),
        'assigned': len(assignments),
        'skipped_short': skipped_short,
        'match_only_miss': match_only_miss,
        'new_speakers': new_speakers,
        'unique_speakers': len(used_lids),
        'took_ms': _now_ms() - t0,
    }


def _source_lines(source: ssrc.ScreenSource, col: str = 'utterance_id') -> tuple[list[str], list[Any], str] | None:
    """(SQL conditions, params, id-number expression) selecting the screen source's own transcript lines.

    None when the source has none. Its utterance ids are '<prefix><n>'; the expression gives n.
    """
    prefix = source.utterance_id_prefix
    if not source.utterance_adapter or not prefix:
        return None
    alias = col.rpartition('.')[0]
    adapter_col = f'{alias}.source_adapter' if alias else 'source_adapter'
    num = f'CAST(substr({col}, {len(prefix) + 1}) AS INTEGER)'
    return [f'{adapter_col} = ?', f'substr({col}, 1, {len(prefix)}) = ?'], [source.utterance_adapter, prefix], num


def _pending_backlog(pending_dir: str | None) -> int:
    if not pending_dir:
        return 0
    try:
        return len(os.listdir(pending_dir))
    except OSError:
        return 0


def backfill_media_diarization(
    con: sqlite3.Connection,
    *,
    media_id: str | None = None,
    device_id: str | None = None,
    limit: int | None = None,
    force: bool = False,
    decode_fn: Callable[[str], np.ndarray] | None = None,
    embed_fn: Callable[[np.ndarray], np.ndarray | None] | None = None,
    model_path: str | None = None,
    pending_dir: str | None = None,
    match_threshold: float = DEFAULT_MATCH_THRESHOLD,
    update_threshold: float = DEFAULT_UPDATE_THRESHOLD,
) -> dict[str, Any]:
    """Run CPU CAM++ diarization over existing imported `media` recordings in `reeng.db`."""
    t0 = _now_ms()
    ensure_voiceprint_schema(con)

    if embed_fn is None and not model_available(model_path):
        return {
            'ok': True,
            'skipped': 'camplus_unavailable',
            'missing': model_missing(model_path),
            'media_scanned': 0,
            'media_processed': 0,
            'assigned': 0,
            'took_ms': _now_ms() - t0,
        }

    if decode_fn is None:
        import reeng_ingest as _ri
        decode_fn = _ri.decode

    where = ["b.status = 'ready'"]
    params: list[Any] = []
    if media_id:
        where.append('m.media_id = ?')
        params.append(media_id)
    if device_id:
        where.append('m.device_id = ?')
        params.append(device_id)
    sql = (
        'SELECT m.media_id, m.batch_id, m.device_id, m.path, m.start_ms, b.manifest_json '
        'FROM media m JOIN ingest_batches b ON b.batch_id = m.batch_id '
        f"WHERE {' AND '.join(where)} ORDER BY m.start_ms ASC"
    )
    if limit is not None:
        sql += ' LIMIT ?'
        params.append(int(limit))
    media_rows = con.execute(sql, params).fetchall()

    totals = {
        'ok': True,
        'media_scanned': len(media_rows),
        'media_processed': 0,
        'media_skipped_missing': 0,
        'media_skipped_done': 0,
        'deferred': False,
        'utterances_total': 0,
        'assigned': 0,
        'skipped_short': 0,
        'match_only_miss': 0,
        'new_speakers': 0,
    }

    for mr in media_rows:
        if _pending_backlog(pending_dir) >= 4:
            totals['deferred'] = True
            break
        mpath = str(mr['path'] or '')
        if not mpath or not os.path.isfile(mpath):
            totals['media_skipped_missing'] += 1
            continue
        try:
            manifest = json.loads(mr['manifest_json'] or '{}')
            if not isinstance(manifest, dict):
                manifest = {}
        except ValueError:
            manifest = {}
        if not force and manifest.get('diarize_model') == MODEL_ID:
            totals['media_skipped_done'] += 1
            continue
        spk_filter = '' if force else "AND (speaker_ref IS NULL OR speaker_ref = 'spk:unknown')"
        utt_rows = con.execute(
            f'SELECT utterance_id, start_ms, end_ms, audio_ref_json '
            f'FROM l0_utterances WHERE ingest_batch_id = ? {spk_filter} ORDER BY start_ms ASC',
            (mr['batch_id'],),
        ).fetchall()
        if not utt_rows:
            totals['media_skipped_done'] += 1
            continue

        utt_specs: list[dict[str, Any]] = []
        m_start_ms = int(mr['start_ms'] or 0)
        for ur in utt_rows:
            off_ms = None
            dur_ms = None
            try:
                ref = json.loads(ur['audio_ref_json'] or '{}')
                if 'offset_ms' in ref:
                    off_ms = int(ref['offset_ms'])
                if 'dur_ms' in ref:
                    dur_ms = int(ref['dur_ms'])
            except (ValueError, TypeError):
                pass
            if off_ms is None:
                off_ms = max(0, int(ur['start_ms']) - m_start_ms)
            if dur_ms is None:
                dur_ms = max(0, int(ur['end_ms']) - int(ur['start_ms']))
            utt_specs.append({
                'utterance_id': str(ur['utterance_id']),
                'offset_ms': off_ms,
                'dur_ms': dur_ms,
            })

        # Decode outside any transaction
        samples = decode_fn(mpath)
        res = diarize_utterances(
            con,
            str(mr['device_id']),
            samples,
            utt_specs,
            embed_fn=embed_fn,
            model_path=model_path,
            match_threshold=match_threshold,
            update_threshold=update_threshold,
        )
        if not res.get('skipped'):
            manifest['diarize_model'] = MODEL_ID
            manifest['diarized_at_ms'] = _now_ms()
            outer_tx = con.in_transaction
            if not outer_tx:
                con.execute('BEGIN IMMEDIATE')
            try:
                con.execute(
                    'UPDATE ingest_batches SET manifest_json=? WHERE batch_id=?',
                    (json.dumps(manifest, ensure_ascii=False), mr['batch_id']),
                )
                if not outer_tx:
                    con.commit()
            except BaseException:
                if not outer_tx and con.in_transaction:
                    con.rollback()
                raise
        totals['media_processed'] += 1
        totals['utterances_total'] += int(res.get('total') or 0)
        totals['assigned'] += int(res.get('assigned') or 0)
        totals['skipped_short'] += int(res.get('skipped_short') or 0)
        totals['match_only_miss'] += int(res.get('match_only_miss') or 0)
        totals['new_speakers'] += int(res.get('new_speakers') or 0)

    totals['took_ms'] = _now_ms() - t0
    return totals


def _get_setting(con: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    if not rfts.has_table(con, 'settings'):
        return default
    row = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return str(row[0]) if row is not None and row[0] is not None else default


def _set_setting(con: sqlite3.Connection, key: str, value: str) -> None:
    if not rfts.has_table(con, 'settings'):
        return
    con.execute(
        'INSERT INTO settings (key, value) VALUES (?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (key, value),
    )


def _resolve_voiceprint_target(vp_ref: str, aliases: dict[str, str]) -> str:
    """Resolve a `speaker_voiceprints.speaker_ref` to its canonical `speaker_ref` via `speaker_aliases`.

    Supports dedicated `vp:<speaker_ref>` alias keys so auxiliary WIN voiceprint prototypes (e.g.
    `vp:spk:win:300 -> spk:mobile:iphone:33`) map to the canonical person without activating drifting
    screen-source `raw_speaker_id` aliases in L1.
    """
    cur = str(vp_ref)
    seen: set[str] = {cur}
    for _ in range(4):
        nxt = aliases.get(f'vp:{cur}') or aliases.get(cur)
        if not nxt and cur.startswith('spk:'):
            nxt = aliases.get(cur[4:])
        if not nxt or nxt in seen:
            break
        cur = str(nxt)
        seen.add(cur)
    return cur


def _load_win_prototypes(
    con: sqlite3.Connection,
    *,
    known_only: bool = True,
    min_vp_samples: int = 3,
) -> dict[str, list[np.ndarray]]:
    """Load L2-normalized CAM++ prototypes grouped by canonical person `speaker_ref`."""
    aliases = _load_aliases(con)
    registry: dict[str, dict[str, Any]] = {}
    if rfts.has_table(con, 'speaker_registry'):
        for r in con.execute(
            'SELECT speaker_ref, display_name, name_source, is_self, calibration_state FROM speaker_registry'
        ):
            registry[str(r['speaker_ref'])] = {
                'display_name': str(r['display_name'] or ''),
                'name_source': str(r['name_source'] or ''),
                'is_self': int(r['is_self'] or 0),
                'calibration_state': str(r['calibration_state'] or ''),
            }

    gallery: dict[str, list[np.ndarray]] = {}
    for r in con.execute(
        'SELECT speaker_ref, dim, sample_count, embedding_blob, model_id '
        'FROM speaker_voiceprints ORDER BY sample_count DESC, speaker_ref ASC'
    ):
        if str(r['model_id'] or MODEL_ID) != MODEL_ID:
            continue
        vp_ref = str(r['speaker_ref'])
        scnt = int(r['sample_count'] or 0)
        if vp_ref.startswith(f'spk:{WIN_CLUSTER_DEVICE}:') and scnt < WIN_CLUSTER_GALLERY_MIN_SAMPLES:
            continue  # thin batch-cluster centroids never act as prototypes, whoever they were bound to
        canonical = _resolve_voiceprint_target(vp_ref, aliases)
        reg = registry.get(canonical) or registry.get(vp_ref)
        cal_state = str(reg.get('calibration_state') or '') if reg else ''
        is_confirmed = cal_state == 'confirmed'
        if known_only:
            is_known = (
                canonical == 'spk:self'
                or (
                    reg is not None
                    and (
                        int(reg.get('is_self') or 0) == 1
                        or cal_state in ('claimed', 'confirmed')
                        or str(reg.get('name_source') or '') not in ('', 'diarization_label')
                    )
                )
            )
            if not is_known:
                continue
        if scnt < int(min_vp_samples) and not is_confirmed:
            continue

        vec = np.frombuffer(r['embedding_blob'], dtype=np.float32)
        norm_vec = _l2_norm(vec)
        if norm_vec is None or norm_vec.size != int(r['dim']):
            continue
        gallery.setdefault(canonical, []).append(norm_vec)
    return gallery


def _load_win_clusters(con: sqlite3.Connection, *, exclude_refs: set[str]) -> dict[int, dict[str, Any]]:
    """Load ReEng-owned WIN cluster centroids that are still anonymous and free to learn.

    Excludes centroids acting as gallery voiceprints, centroids redirected by an alias (approved claim or a
    user merge), and centroids the user named directly (even with too few samples for the gallery).
    """
    aliases = _load_aliases(con)
    named: set[str] = set()
    if rfts.has_table(con, 'speaker_registry'):
        named = {
            str(r[0]) for r in con.execute(
                "SELECT speaker_ref FROM speaker_registry WHERE is_self = 1 "
                "OR calibration_state IN ('claimed','confirmed') "
                "OR name_source IN ('claimed','context_inferred')"
            )
        }
    if rfts.has_table(con, 'speaker_claim_candidates'):
        # a centroid awaiting review is frozen: approving it must bind exactly what the user reviewed
        named |= {
            str(r[0]) for r in con.execute(
                "SELECT speaker_ref FROM speaker_claim_candidates WHERE status = 'pending' "
                "AND speaker_ref LIKE 'spk:wincl:%'"
            )
        }
    out: dict[int, dict[str, Any]] = {}
    for r in con.execute(
        'SELECT speaker_ref, local_id, dim, sample_count, embedding_blob, model_id '
        'FROM speaker_voiceprints WHERE device_id = ? ORDER BY local_id ASC',
        (WIN_CLUSTER_DEVICE,),
    ):
        if str(r['model_id'] or MODEL_ID) != MODEL_ID:
            continue
        ref = str(r['speaker_ref'])
        if ref in exclude_refs or ref in named or _resolve_voiceprint_target(ref, aliases) != ref:
            continue
        vec = _l2_norm(np.frombuffer(r['embedding_blob'], dtype=np.float32))
        if vec is None or vec.size != int(r['dim']):
            continue
        lid = int(r['local_id'])
        out[lid] = {
            'speaker_ref': ref,
            'local_id': lid,
            'sample_count': int(r['sample_count'] or 1),
            'vec': vec,
            'dirty': False,
            'is_new': False,
        }
    return out


def _persist_win_clusters(con: sqlite3.Connection, clusters: dict[int, dict[str, Any]], now: int) -> None:
    """Upsert dirty WIN cluster centroids + register new ones as unnamed (caller owns the transaction)."""
    has_registry = rfts.has_table(con, 'speaker_registry')
    for c in clusters.values():
        if not c['dirty']:
            continue
        con.execute(
            'INSERT INTO speaker_voiceprints '
            '(speaker_ref, device_id, local_id, dim, sample_count, embedding_blob, model_id, updated_at_ms) '
            'VALUES (?,?,?,?,?,?,?,?) '
            'ON CONFLICT(speaker_ref) DO UPDATE SET '
            'sample_count=excluded.sample_count, embedding_blob=excluded.embedding_blob, '
            'model_id=excluded.model_id, updated_at_ms=excluded.updated_at_ms',
            (
                c['speaker_ref'], WIN_CLUSTER_DEVICE, c['local_id'], int(c['vec'].size),
                int(c['sample_count']), sqlite3.Binary(c['vec'].tobytes()), MODEL_ID, now,
            ),
        )
        if has_registry and c['is_new']:
            con.execute(
                'INSERT OR IGNORE INTO speaker_registry '
                "(speaker_ref, display_name, name_source, is_self, calibration_state, updated_at_ms) "
                "VALUES (?, ?, 'diarization_label', 0, 'uncalibrated', ?)",
                (c['speaker_ref'], f'电脑说话人 {c["local_id"]}', now),
            )


def _score_against_gallery(
    vec: np.ndarray,
    gallery: dict[str, list[np.ndarray]],
) -> tuple[str | None, float, float]:
    """Return `(best_canonical_ref, best_score, second_best_score)` using max-prototype cosine per person."""
    best_ref: str | None = None
    best_score = -1.0
    second_score = -1.0
    for canonical_ref, protos in gallery.items():
        pscore = -1.0
        for p in protos:
            if p.shape != vec.shape:
                continue
            sc = float(np.dot(vec, p))
            if sc > pscore:
                pscore = sc
        if pscore > best_score:
            second_score = best_score
            best_score = pscore
            best_ref = canonical_ref
        elif pscore > second_score:
            second_score = pscore
    if second_score < -0.5:
        second_score = 0.0
    return best_ref, best_score, second_score


def diarize_source_utterances(
    con: sqlite3.Connection,
    *,
    source: ssrc.ScreenSource | None = None,
    audio_dir: str | None = None,
    pending_dir: str | None = None,
    max_chunks: int = 60,
    since_ms: int | None = None,
    until_ms: int | None = None,
    channels: tuple[str, ...] = ('mic', 'sys'),
    force: bool = False,
    use_watermark: bool = True,
    initial_lookback_hours: float | None = None,
    known_only: bool = True,
    min_vp_samples: int = 3,
    decode_fn: Callable[[str], np.ndarray] | None = None,
    embed_fn: Callable[[np.ndarray], np.ndarray | None] | None = None,
    model_path: str | None = None,
    match_threshold: float = DEFAULT_WIN_MATCH_THRESHOLD,
    short_match_threshold: float = DEFAULT_WIN_SHORT_MATCH_THRESHOLD,
    min_margin: float = DEFAULT_WIN_MIN_MARGIN,
    short_min_margin: float = DEFAULT_WIN_SHORT_MIN_MARGIN,
    sr: int = SR,
) -> dict[str, Any]:
    """Match daily WIN screen-source utterances against known CAM++ voiceprints (CPU-only, Match-Only).

    `source` defaults to the active screen source; `audio_dir` / `pending_dir` default to its folders.

    Gallery misses stay `spk:unknown`; `cluster_win_unknowns` later groups them per day into
    ReEng-owned `spk:wincl:<n>` speakers.

    Invariants:
    - Strictly CPU-only (0 VRAM) and backs off immediately if the source's pending ASR >= 4.
    - Decodes each unique `.mp4` chunk at most once, strictly outside any SQLite write transaction.
    - Never mutates `raw_speaker_id` (so the source's sync does not churn) and never drifts `speaker_voiceprints`.
    - Tracks incremental progress monotonically in `settings.win_diarize_max_id` without skipping
      interleaved chunks when `max_chunks` or ASR backoff stops a round early.
    """
    t0 = _now_ms()
    ensure_voiceprint_schema(con)
    source = source or ssrc.active()
    sel = _source_lines(source)
    if sel is None:
        return {'ok': True, 'skipped': 'no_screen_source', 'chunks_processed': 0, 'assigned': 0, 'took_ms': 0}
    src_where, src_params, id_num = sel
    audio_dir = audio_dir or source.audio_dir
    pending_dir = pending_dir or source.pending_dir

    if embed_fn is None:
        eff_model = model_path or DEFAULT_SPEAKER_MODEL
        if not model_available(eff_model):
            return {
                'ok': True,
                'skipped': 'camplus_unavailable',
                'missing': model_missing(eff_model),
                'chunks_processed': 0,
                'assigned': 0,
                'took_ms': _now_ms() - t0,
            }
        embed_fn = functools.partial(default_embed_fn, sr=sr, model_path=eff_model)

    if decode_fn is None:
        import reeng_ingest as _ri
        decode_fn = _ri.decode

    gallery = _load_win_prototypes(con, known_only=known_only, min_vp_samples=min_vp_samples)
    if not gallery:
        return {
            'ok': True,
            'skipped': 'no_voiceprints',
            'chunks_processed': 0,
            'assigned': 0,
            'took_ms': _now_ms() - t0,
        }

    if _pending_backlog(pending_dir) >= 4:
        return {
            'ok': True,
            'deferred': True,
            'chunks_processed': 0,
            'assigned': 0,
            'gallery_speakers': len(gallery),
            'took_ms': _now_ms() - t0,
        }

    wm_mode = bool(use_watermark and not force and since_ms is None and until_ms is None)
    wm0 = int(_get_setting(con, WIN_DIARIZE_WM_KEY, '0') or '0') if wm_mode else 0

    where = list(src_where)
    params: list[Any] = list(src_params)
    if channels:
        ph = ','.join('?' * len(channels))
        where.append(f'channel IN ({ph})')
        params.extend(channels)
    if wm_mode and wm0 > 0:
        where.append(f'{id_num} > ?')
        params.append(wm0)
    if since_ms is not None:
        where.append('start_ms >= ?')
        params.append(int(since_ms))
    elif wm_mode and wm0 == 0 and initial_lookback_hours is not None:
        where.append('start_ms >= ?')
        params.append(t0 - int(float(initial_lookback_hours) * 3_600_000))
    if until_ms is not None:
        where.append('start_ms < ?')
        params.append(int(until_ms))
    if not force:
        where.append("(speaker_ref IS NULL OR speaker_ref = 'spk:unknown')")

    sql = (
        f'SELECT utterance_id, {id_num} AS sp_id, '
        'start_ms, end_ms, audio_ref_json '
        f"FROM l0_utterances WHERE {' AND '.join(where)} "
        'ORDER BY sp_id ASC'
    )
    rows = con.execute(sql, params).fetchall()

    # Group eligible utterances by chunk_name while preserving min sp_id order
    chunks: dict[str, dict[str, Any]] = {}
    chunk_order: list[str] = []
    skipped_short = 0
    skipped_no_chunk = 0
    max_fetched_sp_id = wm0

    for r in rows:
        sp_id = int(r['sp_id'])
        if sp_id > max_fetched_sp_id:
            max_fetched_sp_id = sp_id
        try:
            ref = json.loads(r['audio_ref_json'] or '{}')
            if not isinstance(ref, dict):
                ref = {}
        except ValueError:
            ref = {}
        chunk_name = str(ref.get('chunk_name') or '').strip()
        if not chunk_name:
            skipped_no_chunk += 1
            continue
        off_ms = max(0, int(ref.get('offset_ms') or 0))
        dur_ms = int(
            ref.get('dur_ms') if ref.get('dur_ms') is not None else max(0, int(r['end_ms']) - int(r['start_ms']))
        )
        if dur_ms < int(MIN_IDENTIFY_SECS * 1000):
            skipped_short += 1
            continue
        if chunk_name not in chunks:
            chunks[chunk_name] = {'min_sp_id': sp_id, 'max_sp_id': sp_id, 'items': []}
            chunk_order.append(chunk_name)
        c = chunks[chunk_name]
        if sp_id < c['min_sp_id']:
            c['min_sp_id'] = sp_id
        if sp_id > c['max_sp_id']:
            c['max_sp_id'] = sp_id
        c['items'].append({
            'utterance_id': str(r['utterance_id']),
            'sp_id': sp_id,
            'offset_ms': off_ms,
            'dur_ms': dur_ms,
        })

    # Decode and embed strictly OUTSIDE any SQLite write transaction
    assignments: list[tuple[str, str, float, int]] = []
    reset_unknown_ids: list[str] = []
    by_speaker: dict[str, int] = {}
    chunks_processed = 0
    chunks_missing = 0
    chunks_error = 0
    unmatched = 0
    rejected_low_margin = 0
    deferred = False
    hit_cap = False
    stopped_idx: int | None = None
    multi_speaker = len(gallery) >= 2

    for idx, cname in enumerate(chunk_order):
        if max_chunks is not None and chunks_processed >= int(max_chunks):
            hit_cap = True
            stopped_idx = idx
            break
        if _pending_backlog(pending_dir) >= 4:
            deferred = True
            stopped_idx = idx
            break
        cpath = os.path.join(audio_dir, cname)
        if not os.path.isfile(cpath):
            chunks_missing += 1
            continue
        try:
            samples = decode_fn(cpath)
        except (RuntimeError, OSError):
            chunks_error += 1
            continue
        chunks_processed += 1
        n_samples = len(samples)
        for item in chunks[cname]['items']:
            off_ms = item['offset_ms']
            dur_ms = item['dur_ms']
            i0 = int(round(off_ms * sr / 1000.0))
            i1 = min(n_samples, int(round((off_ms + dur_ms) * sr / 1000.0)))
            if i1 - i0 < int(MIN_IDENTIFY_SECS * sr):
                skipped_short += 1
                continue
            seg = samples[i0:i1]
            vec = embed_fn(seg)
            norm_vec = _l2_norm(vec) if vec is not None else None
            if norm_vec is None:
                skipped_short += 1
                continue
            best_ref, best_score, second_score = _score_against_gallery(norm_vec, gallery)
            is_short = dur_ms < int(MIN_LEARN_SECS * 1000)
            thr = short_match_threshold if is_short else match_threshold
            m_req = short_min_margin if is_short else min_margin
            margin = best_score - second_score
            if best_ref is not None and best_score >= thr and (not multi_speaker or margin >= m_req):
                conf = round(min(0.99, max(0.50, best_score)), 4)
                prov = 1 if is_short else 0
                assignments.append((item['utterance_id'], best_ref, conf, prov))
                by_speaker[best_ref] = by_speaker.get(best_ref, 0) + 1
            elif best_ref is not None and best_score >= thr:
                rejected_low_margin += 1
                if force:
                    reset_unknown_ids.append(item['utterance_id'])
            else:
                unmatched += 1
                if force:
                    reset_unknown_ids.append(item['utterance_id'])

    new_wm = wm0
    if wm_mode:
        if stopped_idx is None:
            if rows:
                new_wm = max(wm0, max_fetched_sp_id)
            elif wm0 == 0 and initial_lookback_hours is not None:
                cur_max = con.execute(
                    f"SELECT MAX({id_num}) FROM l0_utterances WHERE {' AND '.join(src_where)}", src_params
                ).fetchone()[0]
                if cur_max is not None:
                    new_wm = max(wm0, int(cur_max))
        else:
            rem_min = min(chunks[cname]['min_sp_id'] for cname in chunk_order[stopped_idx:])
            new_wm = max(wm0, rem_min - 1)

    now = _now_ms()
    out: dict[str, Any] = {
        'ok': True,
        'gallery_speakers': len(gallery),
        'utterances_scanned': len(rows),
        'chunks_total': len(chunk_order),
        'chunks_processed': chunks_processed,
        'chunks_missing': chunks_missing,
        'chunks_error': chunks_error,
        'assigned': len(assignments),
        'unmatched': unmatched,
        'rejected_low_margin': rejected_low_margin,
        'skipped_short': skipped_short,
        'skipped_no_chunk': skipped_no_chunk,
        'deferred': deferred,
        'hit_cap': hit_cap,
        'by_speaker': by_speaker,
        'prev_max_id': wm0 if wm_mode else None,
        'max_id': new_wm if wm_mode else None,
        'took_ms': now - t0,
    }

    should_write = bool(assignments) or bool(reset_unknown_ids) or (wm_mode and new_wm > wm0) or bool(chunks_processed)
    if should_write:
        outer_tx = con.in_transaction
        if not outer_tx:
            con.execute('BEGIN IMMEDIATE')
        try:
            applied = 0
            for uid, spk_ref, conf, prov in assignments:
                if force:
                    cur = con.execute(
                        'UPDATE l0_utterances SET speaker_ref=?, speaker_confidence=?, '
                        'speaker_provisional=?, updated_at_ms=? WHERE utterance_id=?',
                        (spk_ref, conf, prov, now, uid),
                    )
                else:
                    cur = con.execute(
                        'UPDATE l0_utterances SET speaker_ref=?, speaker_confidence=?, '
                        'speaker_provisional=?, updated_at_ms=? '
                        "WHERE utterance_id=? AND (speaker_ref IS NULL OR speaker_ref = 'spk:unknown')",
                        (spk_ref, conf, prov, now, uid),
                    )
                applied += cur.rowcount
            reset_cnt = 0
            if force and reset_unknown_ids:
                for uid in reset_unknown_ids:
                    cur = con.execute(
                        "UPDATE l0_utterances SET speaker_ref='spk:unknown', speaker_confidence=NULL, "
                        'speaker_provisional=0, updated_at_ms=? WHERE utterance_id=? AND speaker_ref != ? '
                        "AND speaker_ref NOT LIKE 'spk:wincl:%'",  # batch-cluster results survive a forced rematch
                        (now, uid, 'spk:unknown'),
                    )
                    reset_cnt += cur.rowcount
            out['assigned'] = applied
            if force:
                out['reset_unknown'] = reset_cnt
            if wm_mode:
                db_wm = int(_get_setting(con, WIN_DIARIZE_WM_KEY, '0') or '0')
                final_wm = max(db_wm, new_wm)
                _set_setting(con, WIN_DIARIZE_WM_KEY, str(final_wm))
                out['max_id'] = final_wm
            _set_setting(con, WIN_DIARIZE_LAST_KEY, json.dumps({**out, 'at_ms': now}, ensure_ascii=False))
            if not outer_tx:
                con.commit()
        except BaseException:
            if not outer_tx and con.in_transaction:
                con.rollback()
            raise

    out['took_ms'] = _now_ms() - t0
    return out


def _text_signal_chars(text: Any) -> int:
    """Count CJK characters and ASCII letters/digits (punctuation-only or 1-word hallucinations score low)."""
    return sum(1 for ch in str(text or '') if ch.isalnum())


def _average_linkage_groups(emb: np.ndarray, threshold: float) -> list[list[int]]:
    """Agglomerative clustering (average linkage, cosine on L2-normalized rows); merges while avg sim >= threshold.

    Keeps the average-similarity matrix incrementally (only the merged row/column is recomputed per step).
    """
    n = int(emb.shape[0])
    if n == 0:
        return []
    sums = (emb @ emb.T).astype(np.float64)
    sizes = np.ones(n, dtype=np.float64)
    avg = sums.copy()
    np.fill_diagonal(avg, -np.inf)
    members: list[list[int]] = [[i] for i in range(n)]
    alive = n
    while alive > 1:
        k = int(np.argmax(avg))
        a, b = divmod(k, n)
        if not np.isfinite(avg[a, b]) or avg[a, b] < threshold:
            break
        if a > b:
            a, b = b, a
        sums[a, :] += sums[b, :]
        sums[:, a] = sums[a, :]
        sizes[a] += sizes[b]
        members[a].extend(members[b])
        members[b] = []
        avg[b, :] = -np.inf
        avg[:, b] = -np.inf
        row = sums[a, :] / (sizes[a] * sizes)
        dead = np.array([not m for m in members])
        row[dead] = -np.inf
        row[a] = -np.inf
        avg[a, :] = row
        avg[:, a] = row
        alive -= 1
    return [m for m in members if m]


def _insert_win_cluster_claim(
    con: sqlite3.Connection,
    *,
    cluster_ref: str,
    known_ref: str,
    known_name: str,
    score: float,
    margin: float,
    size: int,
    cohesion: float,
    examples: list[dict[str, Any]],
    now: int,
) -> bool:
    """Queue a pending 'this WIN cluster is <known person>' claim (never auto-applied)."""
    if not rfts.has_table(con, 'speaker_claim_candidates'):
        return False
    raw_key = cluster_ref[4:]
    cid = 'spkc_' + raw_key.replace(':', '_') + '_' + hashlib.sha1(known_ref.encode('utf-8')).hexdigest()[:10]
    evidence = [{
        'kind': 'win_voice_similarity',
        'suggest': known_name,
        'score': round(score, 4),
        'margin': round(margin, 4),
        'cluster_size': int(size),
        'cohesion': round(cohesion, 4),
        'examples': examples,
    }]
    # A cross-modal claim for the same (cluster, name) may already be pending without a target ref: give it
    # the voice evidence + target so approval binds the cluster to the existing person (no duplicate person).
    # Its own evidence is kept; only an older voice entry is replaced.
    prev = con.execute(
        "SELECT candidate_id, evidence_json FROM speaker_claim_candidates "
        "WHERE raw_speaker_key = ? AND suggested_name = ? AND status = 'pending'",
        (raw_key, known_name),
    ).fetchone()
    if prev is not None:
        try:
            old_ev = json.loads(prev[1] or '[]')
        except ValueError:
            old_ev = []
        if not isinstance(old_ev, list):
            old_ev = []
        merged = [
            ev for ev in old_ev if not (isinstance(ev, dict) and ev.get('kind') == 'win_voice_similarity')
        ] + evidence
        con.execute(
            'UPDATE speaker_claim_candidates SET suggested_ref = COALESCE(suggested_ref, ?), '
            "evidence_kind = 'multi_signal', confidence = MAX(confidence, ?), evidence_json = ?, updated_at_ms = ? "
            'WHERE candidate_id = ?',
            (known_ref, round(min(0.95, score), 4), json.dumps(merged, ensure_ascii=False), now, prev[0]),
        )
        return True
    cur = con.execute(
        'INSERT OR IGNORE INTO speaker_claim_candidates '
        '(candidate_id, raw_speaker_key, speaker_ref, suggested_name, suggested_ref, evidence_kind, confidence, '
        'supporting_scenes, evidence_json, status, created_at_ms, updated_at_ms) '
        "VALUES (?,?,?,?,?,'multi_signal',?,1,?,'pending',?,?)",
        (cid, raw_key, cluster_ref, known_name, known_ref, round(min(0.95, score), 4),
         json.dumps(evidence, ensure_ascii=False), now, now),
    )
    return cur.rowcount > 0


def _cluster_group_cohesion(vecs: np.ndarray) -> float:
    """Mean pairwise cosine within a group (1.0 for a singleton)."""
    k = int(vecs.shape[0])
    if k < 2:
        return 1.0
    sims = vecs @ vecs.T
    return float((sims.sum() - np.trace(sims)) / (k * (k - 1)))


def cluster_win_unknowns(
    con: sqlite3.Connection,
    *,
    since_ms: int,
    until_ms: int,
    source: ssrc.ScreenSource | None = None,
    audio_dir: str | None = None,
    pending_dir: str | None = None,
    decode_fn: Callable[[str], np.ndarray] | None = None,
    embed_fn: Callable[[np.ndarray], np.ndarray | None] | None = None,
    model_path: str | None = None,
    link_threshold: float = DEFAULT_WIN_CLUSTER_LINK_THRESHOLD,
    min_size: int = DEFAULT_WIN_CLUSTER_MIN_SIZE,
    join_threshold: float = DEFAULT_WIN_CLUSTER_JOIN_THRESHOLD,
    suggest_threshold: float = DEFAULT_WIN_CLUSTER_SUGGEST_THRESHOLD,
    suggest_margin: float = DEFAULT_WIN_CLUSTER_SUGGEST_MARGIN,
    suggest_min_samples: int = DEFAULT_WIN_CLUSTER_SUGGEST_MIN_SAMPLES,
    suggest_min_cohesion: float = DEFAULT_WIN_CLUSTER_SUGGEST_MIN_COHESION,
    match_threshold: float = DEFAULT_WIN_MATCH_THRESHOLD,
    min_margin: float = DEFAULT_WIN_MIN_MARGIN,
    max_items: int = 1200,
    dry_run: bool = False,
    sr: int = SR,
) -> dict[str, Any]:
    """Group still-unknown WIN utterances of one window into ReEng-owned `spk:wincl:<n>` speakers (batch, CPU-only).

    Only 2.5-20s utterances with real text, outside media/noise scenes and echo/media tracks, take part. Each
    is first re-tried against the known gallery; the rest are average-linkage clustered per channel. Groups of
    >= `min_size` join an unnamed wincl centroid from an EARLIER run (>= `join_threshold`, at most one group per
    centroid per run) or become a new one; smaller groups stay `spk:unknown`. A cohesive, big-enough cluster whose
    final centroid clearly resembles a known person gets a pending claim (never auto-applied). The whole day is
    all-or-nothing: an ASR backoff mid-way writes nothing. Gallery voiceprints and `raw_speaker_id` are never
    modified; centroid ids are allocated inside the write transaction. `source` defaults to the active screen
    source; `audio_dir` / `pending_dir` default to its folders.
    """
    t0 = _now_ms()
    ensure_voiceprint_schema(con)
    source = source or ssrc.active()
    sel = _source_lines(source, 'u.utterance_id')
    if sel is None:
        return {'ok': True, 'skipped': 'no_screen_source', 'took_ms': 0}
    audio_dir = audio_dir or source.audio_dir
    pending_dir = pending_dir or source.pending_dir
    if embed_fn is None:
        eff_model = model_path or DEFAULT_SPEAKER_MODEL
        if not model_available(eff_model):
            return {'ok': True, 'skipped': 'camplus_unavailable', 'missing': model_missing(eff_model),
                    'took_ms': _now_ms() - t0}
        embed_fn = functools.partial(default_embed_fn, sr=sr, model_path=eff_model)
    if decode_fn is None:
        import reeng_ingest as _ri
        decode_fn = _ri.decode
    if _pending_backlog(pending_dir) >= 4:
        return {'ok': True, 'deferred': True, 'took_ms': _now_ms() - t0}

    where = [
        *sel[0],
        "(u.speaker_ref IS NULL OR u.speaker_ref = 'spk:unknown')",
        'u.start_ms >= ?',
        'u.start_ms < ?',
    ]
    params: list[Any] = [*sel[1], int(since_ms), int(until_ms)]
    if rfts.has_table(con, 'l1_scene_utterances') and rfts.has_table(con, 'l1_scenes'):
        ph = ','.join('?' * len(WIN_CLUSTER_EXCLUDED_SCENE_TYPES))
        where.append(
            'NOT EXISTS (SELECT 1 FROM l1_scene_utterances su JOIN l1_scenes s ON s.scene_id = su.scene_id '
            "WHERE su.utterance_id = u.utterance_id AND s.lifecycle != 'tombstoned' "
            f"AND (s.scene_type IN ({ph}) OR su.track_role IN ('probable_echo', 'media')))"
        )
        params.extend(WIN_CLUSTER_EXCLUDED_SCENE_TYPES)
    rows = con.execute(
        'SELECT u.utterance_id, u.channel, u.start_ms, u.end_ms, u.audio_ref_json, u.text_clean FROM l0_utterances u '
        f"WHERE {' AND '.join(where)} ORDER BY u.start_ms ASC",
        params,
    ).fetchall()

    chunks: dict[str, list[dict[str, Any]]] = {}
    skip = {'no_chunk': 0, 'too_short': 0, 'too_long': 0, 'noise_text': 0, 'bad_ref': 0, 'short_audio': 0}
    for r in rows:
        try:
            ref = json.loads(r['audio_ref_json'] or '{}')
            if not isinstance(ref, dict):
                ref = {}
            cname = str(ref.get('chunk_name') or '').strip()
            raw_dur = ref.get('dur_ms')
            dur_ms = int(raw_dur) if raw_dur is not None else max(0, int(r['end_ms']) - int(r['start_ms']))
            off_ms = max(0, int(ref.get('offset_ms') or 0))
        except (ValueError, TypeError):
            skip['bad_ref'] += 1
            continue
        if not cname:
            skip['no_chunk'] += 1
            continue
        if dur_ms < WIN_CLUSTER_MIN_MS:
            skip['too_short'] += 1
            continue
        if dur_ms > WIN_CLUSTER_MAX_MS:
            skip['too_long'] += 1
            continue
        if _text_signal_chars(r['text_clean']) < WIN_CLUSTER_MIN_TEXT_CHARS:
            skip['noise_text'] += 1
            continue
        chunks.setdefault(cname, []).append({
            'utterance_id': str(r['utterance_id']),
            'channel': str(r['channel'] or 'mic'),
            'offset_ms': off_ms,
            'dur_ms': dur_ms,
            'text': str(r['text_clean'] or ''),
            'start_ms': int(r['start_ms']),
        })

    # Decode + embed strictly OUTSIDE any SQLite write transaction
    items: list[dict[str, Any]] = []
    chunks_missing = chunks_error = 0
    truncated = False
    for cname, specs in chunks.items():
        if len(items) >= max_items:
            truncated = True
            break
        if _pending_backlog(pending_dir) >= 4:
            # all-or-nothing per window: a half-processed day would split speakers across runs
            return {'ok': True, 'deferred': True, 'embedded': len(items), 'took_ms': _now_ms() - t0}
        cpath = os.path.join(audio_dir, cname)
        if not os.path.isfile(cpath):
            chunks_missing += 1
            continue
        try:
            samples = decode_fn(cpath)
        except (RuntimeError, OSError):
            chunks_error += 1
            continue
        for sp in specs:
            i0 = int(round(sp['offset_ms'] * sr / 1000.0))
            i1 = min(len(samples), int(round((sp['offset_ms'] + sp['dur_ms']) * sr / 1000.0)))
            if i1 - i0 < int(MIN_LEARN_SECS * sr):
                skip['short_audio'] += 1
                continue
            vec = embed_fn(samples[i0:i1])
            nv = _l2_norm(vec) if vec is not None else None
            if nv is not None:
                items.append({**sp, 'vec': nv})

    gallery = _load_win_prototypes(con)
    multi = len(gallery) >= 2
    known_assign: list[tuple[str, str, float]] = []
    pool_by_channel: dict[str, list[dict[str, Any]]] = {}
    ambiguous = 0
    for it in items:
        best_ref, best, second = _score_against_gallery(it['vec'], gallery) if gallery else (None, -1.0, 0.0)
        if best_ref is not None and best >= match_threshold:
            if not multi or (best - second) >= min_margin:
                known_assign.append((it['utterance_id'], best_ref, round(min(0.99, max(0.50, best)), 4)))
            else:
                ambiguous += 1  # torn between two known people: never seed an anonymous cluster
            continue
        pool_by_channel.setdefault(it['channel'], []).append(it)

    # Pure in-memory grouping (per channel: room mic and system loopback have different acoustics)
    groups: list[list[dict[str, Any]]] = []
    groups_total = 0
    for pool in pool_by_channel.values():
        mat = np.stack([it['vec'] for it in pool]).astype(np.float32)
        gs = _average_linkage_groups(mat, link_threshold)
        groups_total += len(gs)
        groups.extend([pool[i] for i in g] for g in gs if len(g) >= min_size)
    groups.sort(key=len, reverse=True)
    pool_size = sum(len(p) for p in pool_by_channel.values())

    reg_names: dict[str, str] = {}
    if rfts.has_table(con, 'speaker_registry'):
        reg_names = {
            str(r[0]): str(r[1] or '') for r in con.execute('SELECT speaker_ref, display_name FROM speaker_registry')
        }

    def _plan(still_unknown: set[str] | None) -> dict[str, Any]:
        """Join/create centroids + claims. Reads DB state; call inside the write tx when persisting."""
        clusters = _load_win_clusters(con, exclude_refs=set(gallery))
        frozen = {lid: c['vec'].copy() for lid, c in clusters.items()}  # earlier-run centroids, scored unmoved
        row = con.execute(
            'SELECT MAX(local_id) FROM speaker_voiceprints WHERE device_id = ?', (WIN_CLUSTER_DEVICE,)
        ).fetchone()
        max_id = int(row[0]) if row is not None and row[0] is not None else 0
        absorbed: set[int] = set()
        assign: list[tuple[str, str, float]] = []
        touched: dict[int, list[dict[str, Any]]] = {}
        joined = created = 0
        live: list[tuple[list[dict[str, Any]], np.ndarray]] = []
        for g in groups:
            members = [it for it in g if still_unknown is None or it['utterance_id'] in still_unknown]
            if len(members) < min_size:
                continue
            cen = _l2_norm(np.stack([it['vec'] for it in members]).mean(axis=0))
            if cen is not None:
                live.append((members, cen))
        # one-to-one, most similar (group, earlier centroid) pairs first
        pairs = sorted(
            ((float(np.dot(cen, fv)), gi, lid) for gi, (_m, cen) in enumerate(live)
             for lid, fv in frozen.items() if fv.shape == cen.shape),
            reverse=True,
        )
        match: dict[int, int] = {}
        for sc, gi, lid in pairs:
            if sc < join_threshold:
                break
            if gi in match or lid in absorbed:
                continue
            match[gi] = lid
            absorbed.add(lid)
        for gi, (members, cen) in enumerate(live):
            best_lid = match.get(gi)
            if best_lid is not None:
                c = clusters[best_lid]
                w = float(min(int(c['sample_count']), 50))
                upd = _l2_norm(c['vec'] * w + cen * float(len(members)))
                if upd is not None:
                    c['vec'] = upd
                c['sample_count'] = int(c['sample_count']) + len(members)
                c['dirty'] = True
                joined += 1
            else:
                max_id += 1
                best_lid = max_id
                clusters[best_lid] = {
                    'speaker_ref': f'spk:{WIN_CLUSTER_DEVICE}:{best_lid}',
                    'local_id': best_lid,
                    'sample_count': len(members),
                    'vec': cen,
                    'dirty': True,
                    'is_new': True,
                }
                created += 1
            cref = clusters[best_lid]['speaker_ref']
            touched.setdefault(best_lid, []).extend(members)
            for it in members:
                assign.append((it['utterance_id'], cref, round(min(0.99, max(0.50, float(np.dot(it['vec'], cen)))), 4)))

        summary: list[dict[str, Any]] = []
        claims: list[dict[str, Any]] = []
        for lid, members in touched.items():
            c = clusters[lid]
            gv = np.stack([it['vec'] for it in members])
            cohesion = _cluster_group_cohesion(gv)
            k_ref, k_best, k_second = _score_against_gallery(c['vec'], gallery) if gallery else (None, -1.0, 0.0)
            info = {
                'speaker_ref': c['speaker_ref'], 'added': len(members), 'sample_count': int(c['sample_count']),
                'joined_existing': not c['is_new'], 'cohesion': round(cohesion, 4),
                'nearest_known': reg_names.get(k_ref or '', k_ref), 'nearest_known_sim': round(k_best, 4),
            }
            summary.append(info)
            if (
                k_ref is not None
                and k_best >= suggest_threshold
                and (k_best - k_second) >= suggest_margin
                and int(c['sample_count']) >= suggest_min_samples
                and cohesion >= suggest_min_cohesion
            ):
                name = reg_names.get(k_ref) or ('我' if k_ref == 'spk:self' else '')
                if name:
                    ex = sorted(members, key=lambda it: -len(it['text']))[:3]
                    claims.append({
                        'cluster_ref': c['speaker_ref'], 'known_ref': k_ref, 'known_name': name, 'score': k_best,
                        'margin': k_best - k_second, 'size': int(c['sample_count']), 'cohesion': cohesion,
                        'examples': [
                            {
                                'utterance_id': it['utterance_id'], 'start_ms': it['start_ms'], 'text': it['text'][:60],
                            }
                            for it in ex
                        ],
                    })
        summary.sort(key=lambda x: -x['added'])
        return {'clusters': clusters, 'assign': assign, 'joined': joined, 'created': created,
                'summary': summary, 'claims': claims}

    now = _now_ms()
    applied = 0
    claims_created = 0
    if dry_run or not (known_assign or groups):
        plan = _plan(None)
    else:
        outer_tx = con.in_transaction
        if not outer_tx:
            con.execute('BEGIN IMMEDIATE')
        try:
            ids = [it['utterance_id'] for g in groups for it in g]
            still: set[str] = set()
            for i in range(0, len(ids), 500):
                part = ids[i:i + 500]
                still.update(str(r[0]) for r in con.execute(
                    f"SELECT utterance_id FROM l0_utterances WHERE utterance_id IN ({','.join('?' * len(part))}) "
                    "AND (speaker_ref IS NULL OR speaker_ref = 'spk:unknown')",
                    part,
                ))
            plan = _plan(still)
            _persist_win_clusters(con, plan['clusters'], now)
            for uid, ref, conf in known_assign + plan['assign']:
                cur = con.execute(
                    'UPDATE l0_utterances SET speaker_ref=?, speaker_confidence=?, speaker_provisional=0, '
                    'updated_at_ms=? '
                    "WHERE utterance_id=? AND (speaker_ref IS NULL OR speaker_ref = 'spk:unknown')",
                    (ref, conf, now, uid),
                )
                applied += cur.rowcount
            for cl in plan['claims']:
                if _insert_win_cluster_claim(con, now=now, **cl):
                    claims_created += 1
            if not outer_tx:
                con.commit()
        except BaseException:
            if not outer_tx and con.in_transaction:
                con.rollback()
            raise

    return {
        'ok': True,
        'dry_run': bool(dry_run),
        'candidates': len(rows),
        'filtered': skip,
        'embedded': len(items),
        'truncated': truncated,
        'gallery_assigned': len(known_assign),
        'ambiguous_known': ambiguous,
        'pool': pool_size,
        'groups_total': groups_total,
        'groups_kept': len(groups),
        'clustered_utterances': len(plan['assign']),
        'left_unknown': pool_size - len(plan['assign']),
        'joined_existing': plan['joined'],
        'new_clusters': plan['created'],
        'claims_planned': len(plan['claims']),
        'claims_created': claims_created,
        'applied': applied,
        'chunks_missing': chunks_missing,
        'chunks_error': chunks_error,
        'deferred': False,
        'clusters': plan['summary'],
        'took_ms': _now_ms() - t0,
    }
