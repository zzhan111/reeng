"""sovereign_vault.py — ReEng Sovereign Vault v1 (export / verify / cold restore).

Design goals (Architecture C Phase 4):
- Portable, deterministic export layout:
    vault.manifest.json  — version, schema versions, table format, per-file SHA-256,
                           logical parity digests across all memory domains
    events.jsonl         — immutable human-auditable event log (user_overrides,
                           speaker_registry, speaker_aliases, tombstones,
                           vocab_candidates decisions, twin persona/audit, recompute_runs)
    parquet/             — all physical tables in FK-safe order; writes real Apache Parquet
                           when `pyarrow` is installed, or canonical gzipped JSONL
                           (`*.jsonl.gz`) in zero-dependency mode (self-described in manifest)
    media/               — optional original media copies (plaintext or authenticated-encrypted)
- Strictly read-only (`?mode=ro`) source DB export so live WIN recording never blocks.
- Atomic cold restore into a fresh SQLite DB (WAL + all 4 CJK Bigram FTS5 indexes rebuilt)
  with 100% logical parity verification across scenes, user overrides, speakers, commitments,
  and L3 bi-temporal memory graph.
"""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import gzip
import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import struct
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from typing import Any


def _ensure_paths() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    core_dir = os.path.abspath(os.path.join(here, '..'))
    ingest_dir = os.path.abspath(os.path.join(core_dir, 'ingest'))
    for cand in (core_dir, ingest_dir):
        if os.path.isdir(cand) and cand not in sys.path:
            sys.path.insert(0, cand)


_ensure_paths()
import reeng_fts as rfts
import reeng_ingest as ring
import reeng_query as rq
from semantic import people_sync as sem_people
from semantic import schema as sem_schema

VAULT_VERSION = 'reeng.vault.v1'
ACCEPTED_VAULT_VERSIONS = frozenset({'reeng.vault.v1', 'recall.vault.v1'})
MANIFEST_FILENAME = 'vault.manifest.json'
EVENTS_FILENAME = 'events.jsonl'
PARQUET_DIRNAME = 'parquet'
MEDIA_DIRNAME = 'media'

# Strict FK-safe topological order covering every physical table in reeng.db.
# Virtual FTS5 tables are deterministically rebuilt on restore, never serialized raw.
VAULT_TABLES: tuple[str, ...] = (
    'settings',
    'devices',
    'clock_observations',
    'ingest_batches',
    'media',
    'media_overlaps',
    'l0_utterances',
    'l0_screen_spans',
    'l0_ui_actions',
    'speaker_voiceprints',
    'l1_screen_spans',
    'speaker_registry',
    'speaker_aliases',
    'l1_scenes',
    'l1_scene_utterances',
    'l1_scene_redirects',
    'l2_extractions',
    'user_overrides',
    'job_queue',
    'memory_facts',
    'memory_edges',
    'speaker_claim_candidates',
    'person_overrides',
    'l3_distill_runs',
    'twin_persona_profile',
    'twin_action_audit',
    'proactive_dispatches',
    'tombstones',
    'vocab_candidates',
    'recompute_runs',
)

# Left out of a vault because the next worker tick rebuilds them from the exported tables.
DERIVED_TABLES: frozenset[str] = frozenset({'person_directory', 'person_mentions', 'semantic_embeddings'})
# Progress markers of those tables: restoring them without the table would leave it empty forever.
_DERIVED_STATE_SETTINGS: tuple[str, ...] = (sem_people.WATERMARK_KEY, sem_people.CURSOR_KEY, sem_people.INPUTS_KEY)

# Subset exported when `--l0-only` is requested for clean cold recomputation on a new model.
L0_CORE_TABLES: tuple[str, ...] = (
    'settings',
    'devices',
    'clock_observations',
    'ingest_batches',
    'media',
    'media_overlaps',
    'l0_utterances',
    'l0_screen_spans',
    'l0_ui_actions',
    'speaker_voiceprints',
    'l1_screen_spans',
)

# Primary ordering keys per table for deterministic canonical digests and exports.
_TABLE_ORDER_BY: dict[str, str] = {
    'settings': 'key ASC',
    'devices': 'device_id ASC',
    'clock_observations': 'obs_id ASC',
    'ingest_batches': 'batch_id ASC',
    'media': 'media_id ASC',
    'media_overlaps': 'media_id ASC, other_source ASC',
    'l0_utterances': 'utterance_id ASC',
    'l0_screen_spans': 'span_id ASC',
    'l0_ui_actions': 'action_id ASC',
    'speaker_voiceprints': 'speaker_ref ASC',
    'l1_screen_spans': 'span_id ASC',
    'speaker_registry': 'speaker_ref ASC',
    'speaker_aliases': 'raw_speaker_key ASC',
    'l1_scenes': 'scene_id ASC',
    'l1_scene_utterances': 'scene_id ASC, local_idx ASC',
    'l1_scene_redirects': 'from_scene_id ASC',
    'l2_extractions': 'scene_id ASC, l2_cache_key ASC',
    'user_overrides': 'created_at_ms ASC, override_id ASC',
    'job_queue': 'job_id ASC',
    'memory_facts': 'fact_id ASC',
    'memory_edges': 'edge_id ASC',
    'speaker_claim_candidates': 'candidate_id ASC',
    'person_overrides': 'kind ASC, subject ASC',
    'l3_distill_runs': 'scene_id ASC, l2_cache_key ASC, distill_ver ASC',
    'twin_persona_profile': 'profile_key ASC',
    'twin_action_audit': 'created_at_ms ASC, action_id ASC',
    'proactive_dispatches': 'created_at_ms ASC, dispatch_id ASC',
    'tombstones': 'entity_type ASC, entity_id ASC',
    'vocab_candidates': 'candidate_id ASC',
    'recompute_runs': 'started_at_ms ASC, run_id ASC',
}

# Tables that support date-based slicing when `--since` is provided.
_SINCE_DATE_COLUMN: dict[str, tuple[str, str]] = {
    'l0_utterances': ('ms', 'end_ms'),
    'l0_screen_spans': ('ms', 'end_ms'),
    'l0_ui_actions': ('ms', 'utc_ms'),
    'l1_screen_spans': ('ms', 'end_ms'),
    'l1_scenes': ('ms', 'end_ms'),
    'memory_facts': ('ms', 'valid_from_ms'),
    'memory_edges': ('ms', 'valid_from_ms'),
}

_ENC_MAGIC_STDLIB = b'RENG1\x00'
_ENC_MAGIC_AESGCM = b'RNGG1\x00'
_LEGACY_ENC_MAGIC_STDLIB = b'RECV1\x00'
_LEGACY_ENC_MAGIC_AESGCM = b'RECG1\x00'
_KDF_ITERATIONS = 200_000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _iso_utc(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc).isoformat(timespec='milliseconds')


def _has_pyarrow() -> bool:
    try:
        import pyarrow.parquet  # noqa: F401
        return True
    except ImportError:
        return False


def _has_cryptography() -> bool:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return True
    except ImportError:
        return False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _safe_rel_path(vault_dir: str, rel_path: str) -> str:
    """Resolve a manifest relative path and guard against path traversal."""
    if not rel_path or os.path.isabs(rel_path) or rel_path.startswith(('\\', '/')):
        raise ValueError(f'unsafe vault relative path: {rel_path!r}')
    norm = os.path.normpath(rel_path.replace('\\', '/'))
    parts = norm.split(os.sep)
    if '..' in parts:
        raise ValueError(f'path traversal detected in vault path: {rel_path!r}')
    root_abs = os.path.abspath(vault_dir)
    full_abs = os.path.abspath(os.path.join(root_abs, norm))
    if os.path.commonpath([root_abs, full_abs]) != root_abs:
        raise ValueError(f'path escapes vault root: {rel_path!r}')
    return full_abs


def _encode_cell(val: Any) -> Any:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return {'__bytes_b64__': base64.b64encode(bytes(val)).decode('ascii')}
    return val


def _decode_cell(val: Any) -> Any:
    if isinstance(val, dict) and len(val) == 1 and '__bytes_b64__' in val:
        return base64.b64decode(val['__bytes_b64__'].encode('ascii'))
    return val


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


# ---------------------------------------------------------------------------
# Authenticated Media Encryption (AES-256-GCM if cryptography present, else
# PBKDF2-HMAC-SHA256 + SHA-256 CTR + Encrypt-then-MAC HMAC-SHA256 stdlib)
# ---------------------------------------------------------------------------


def _derive_keys(passphrase: str, salt: bytes, iterations: int = _KDF_ITERATIONS) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac('sha256', passphrase.encode('utf-8'), salt, iterations, dklen=64)
    return dk[:32], dk[32:]


def _sha256_ctr_xor(data: bytes, enc_key: bytes, nonce: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b''
    out = bytearray(n)
    mv = memoryview(data)
    counter = 0
    pos = 0
    while pos < n:
        block = hashlib.sha256(enc_key + nonce + struct.pack('>Q', counter)).digest()
        take = min(32, n - pos)
        x = int.from_bytes(mv[pos : pos + take], 'big') ^ int.from_bytes(block[:take], 'big')
        out[pos : pos + take] = x.to_bytes(take, 'big')
        pos += take
        counter += 1
    return bytes(out)


def encrypt_media_bytes(plaintext: bytes, passphrase: str) -> tuple[bytes, str]:
    """Encrypt bytes with authenticated encryption. Returns (ciphertext_blob, cipher_name)."""
    if not passphrase:
        raise ValueError('passphrase must be non-empty for encryption')
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    enc_key, mac_key = _derive_keys(passphrase, salt, _KDF_ITERATIONS)

    if _has_cryptography():
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        aad = _ENC_MAGIC_AESGCM + struct.pack('>I', _KDF_ITERATIONS) + salt + nonce
        ct = AESGCM(enc_key).encrypt(nonce, plaintext, aad)
        return aad + ct, 'aes-256-gcm'

    header = _ENC_MAGIC_STDLIB + struct.pack('>I', _KDF_ITERATIONS) + salt + nonce
    ct = _sha256_ctr_xor(plaintext, enc_key, nonce)
    tag = hmac.new(mac_key, header + ct, hashlib.sha256).digest()
    return header + ct + tag, 'sha256-ctr-hmac-sha256'


def decrypt_media_bytes(blob: bytes, passphrase: str) -> bytes:
    """Authenticate and decrypt an encrypted vault media blob (fail-closed on bad key/tamper)."""
    if not passphrase:
        raise ValueError('passphrase required to decrypt encrypted vault media')
    if len(blob) < 6 + 4 + 16 + 12:
        raise ValueError('corrupted encrypted media blob: truncated header')

    magic = blob[:6]
    iterations = struct.unpack('>I', blob[6:10])[0]
    if iterations < 10_000 or iterations > 10_000_000:
        raise ValueError(f'invalid KDF iteration count: {iterations}')
    salt = blob[10:26]
    nonce = blob[26:38]
    header = blob[:38]
    enc_key, mac_key = _derive_keys(passphrase, salt, iterations)

    if magic in (_ENC_MAGIC_AESGCM, _LEGACY_ENC_MAGIC_AESGCM):
        if not _has_cryptography():
            raise RuntimeError('vault media uses aes-256-gcm; install `cryptography` to decrypt')
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        try:
            return AESGCM(enc_key).decrypt(nonce, blob[38:], header)
        except Exception as exc:
            raise ValueError('media decryption failed (wrong passphrase or tampered ciphertext)') from exc

    if magic in (_ENC_MAGIC_STDLIB, _LEGACY_ENC_MAGIC_STDLIB):
        if len(blob) < 38 + 32:
            raise ValueError('corrupted encrypted media blob: missing auth tag')
        ct = blob[38:-32]
        tag = blob[-32:]
        expected_tag = hmac.new(mac_key, header + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            raise ValueError('media authentication failed (wrong passphrase or tampered ciphertext)')
        return _sha256_ctr_xor(ct, enc_key, nonce)

    raise ValueError(f'unrecognized encrypted media magic header: {magic!r}')


# ---------------------------------------------------------------------------
# Tabular Writers / Readers (Parquet via pyarrow OR zero-dep canonical jsonl.gz)
# ---------------------------------------------------------------------------


def _table_columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [str(r[1]) for r in con.execute(f'PRAGMA table_info("{table}")')]


def _iter_table_rows(con: sqlite3.Connection, table: str, *, since_ms: int | None = None) -> Iterator[dict[str, Any]]:
    """The rows of one table in a fixed order, one at a time: all screen texts together take a gigabyte of memory."""
    if not rfts.has_table(con, table):
        return
    cols = _table_columns(con, table)
    order_by = _TABLE_ORDER_BY.get(table, 'rowid ASC')
    where = ''
    params: list[Any] = []
    if since_ms is not None and table in _SINCE_DATE_COLUMN:
        _, col = _SINCE_DATE_COLUMN[table]
        if col in cols:
            where = f' WHERE "{col}" >= ?'
            params.append(int(since_ms))
    for raw in con.execute(f'SELECT * FROM "{table}"{where} ORDER BY {order_by}', params):
        yield dict(zip(cols, raw, strict=True))


def _write_table_jsonl_gz(path: str, cols: list[str], rows: Iterable[dict[str, Any]]) -> int:
    n = 0
    # Use deterministic mtime=0 in gzip header so repeated exports of identical DB are bit-identical
    with open(path, 'wb') as raw_f, gzip.GzipFile(filename='', mode='wb', fileobj=raw_f, mtime=0) as gz:
        header = _canonical_json({'__reeng_table_schema__': cols}) + '\n'
        gz.write(header.encode('utf-8'))
        for row in rows:
            encoded = {c: _encode_cell(row.get(c)) for c in cols}
            gz.write((_canonical_json(encoded) + '\n').encode('utf-8'))
            n += 1
    return n


def _read_table_jsonl_gz(path: str) -> tuple[list[str], list[dict[str, Any]]]:
    cols: list[str] = []
    rows: list[dict[str, Any]] = []
    with gzip.open(path, 'rb') as gz:
        for idx, line in enumerate(gz):
            text = line.decode('utf-8').strip()
            if not text:
                continue
            obj = json.loads(text)
            if idx == 0 and isinstance(obj, dict):
                schema_cols = obj.get('__reeng_table_schema__') or obj.get('__recall_table_schema__')
                if schema_cols is not None:
                    cols = [str(c) for c in schema_cols]
                    continue
            if not isinstance(obj, dict):
                raise ValueError(f'corrupted row in {path}: expected JSON object')
            if not cols:
                cols = list(obj.keys())
            rows.append({k: _decode_cell(v) for k, v in obj.items()})
    return cols, rows


def _write_table_parquet(path: str, cols: list[str], rows: Iterable[dict[str, Any]]) -> int:
    import pyarrow as pa
    import pyarrow.parquet as pq

    col_data: dict[str, list[Any]] = {c: [] for c in cols}
    n = 0
    for r in rows:
        n += 1
        for c in cols:
            col_data[c].append(r.get(c))
    if n:
        tbl = pa.Table.from_pydict(col_data)
    else:
        tbl = pa.Table.from_arrays([pa.array([], type=pa.string()) for _ in cols], names=cols)
    pq.write_table(tbl, path, compression='zstd')
    return n


def _read_table_parquet(path: str) -> tuple[list[str], list[dict[str, Any]]]:
    import pyarrow.parquet as pq

    tbl = pq.read_table(path)
    cols = list(tbl.column_names)
    pydict = tbl.to_pydict()
    n = tbl.num_rows
    rows = [{c: pydict[c][i] for c in cols} for i in range(n)]
    return cols, rows


# ---------------------------------------------------------------------------
# Logical Parity Fingerprints (100% Cold-Restore Acceptance Gate)
# ---------------------------------------------------------------------------


def _digest_rows(rows: Iterable[dict[str, Any]]) -> tuple[int, str]:
    h = hashlib.sha256()
    n = 0
    for row in rows:
        encoded = {k: _encode_cell(v) for k, v in row.items()}
        h.update(_canonical_json(encoded).encode('utf-8'))
        h.update(b'\n')
        n += 1
    return n, h.hexdigest()


def _extract_l2_commitments_canonical(con: sqlite3.Connection) -> list[dict[str, Any]]:
    if not rfts.has_table(con, 'l2_extractions'):
        return []
    rows = con.execute(
        'SELECT scene_id, l2_cache_key, extraction_mode, extraction_status, is_active, payload_json '
        'FROM l2_extractions ORDER BY scene_id ASC, l2_cache_key ASC'
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            pl = json.loads(r['payload_json'] or '{}')
        except ValueError:
            pl = {}
        out.append({
            'scene_id': r['scene_id'],
            'l2_cache_key': r['l2_cache_key'],
            'extraction_mode': r['extraction_mode'],
            'extraction_status': r['extraction_status'],
            'is_active': int(r['is_active']),
            'commitments': pl.get('commitments') or [],
            'decisions': pl.get('decisions') or [],
            'action_items': pl.get('action_items') or [],
        })
    return out


def compute_db_parity(con: sqlite3.Connection) -> dict[str, Any]:
    """Compute deterministic domain counts and SHA-256 digests for 100% parity checks."""
    def multi_digest(tables: tuple[str, ...]) -> dict[str, Any]:
        h = hashlib.sha256()
        counts: dict[str, int] = {}
        total = 0
        for t in tables:
            cnt, dg = _digest_rows(_iter_table_rows(con, t))
            counts[t] = cnt
            total += cnt
            h.update(f'{t}:{cnt}:{dg}\n'.encode())
        return {'count': total, 'tables': counts, 'sha256': h.hexdigest()}

    # Commitments & L2 active semantic extractions
    l2_cnt, l2_dg = _digest_rows(_iter_table_rows(con, 'l2_extractions'))
    l2_items = _extract_l2_commitments_canonical(con)
    commitments_cnt = sum(len(x['commitments']) for x in l2_items if x['is_active'] == 1)
    decisions_cnt = sum(len(x['decisions']) for x in l2_items if x['is_active'] == 1)
    actions_cnt = sum(len(x['action_items']) for x in l2_items if x['is_active'] == 1)
    l2_combined = hashlib.sha256(f'{l2_cnt}:{l2_dg}:{_digest_rows(l2_items)[1]}'.encode()).hexdigest()

    fts_counts: dict[str, int] = {}
    for fts_tbl in ('l0_utterances_fts', 'l0_screen_fts', 'l2_extractions_fts', 'memory_facts_fts'):
        if rfts.has_table(con, fts_tbl):
            fts_counts[fts_tbl] = int(con.execute(f'SELECT COUNT(*) FROM "{fts_tbl}"').fetchone()[0])
        else:
            fts_counts[fts_tbl] = 0

    domains = {
        'l0_timeline': multi_digest((
            'devices', 'clock_observations', 'ingest_batches', 'media_overlaps', 'l0_utterances', 'l0_screen_spans',
            'l1_screen_spans',
        )),
        'scenes': multi_digest(('l1_scenes', 'l1_scene_utterances', 'l1_scene_redirects')),
        'user_overrides': multi_digest(('user_overrides', 'tombstones')),
        'speakers': multi_digest(
            ('speaker_registry', 'speaker_aliases', 'speaker_voiceprints', 'speaker_claim_candidates')
        ),
        'commitments_and_l2': {
            'count': l2_cnt,
            'commitments_active': commitments_cnt,
            'decisions_active': decisions_cnt,
            'action_items_active': actions_cnt,
            'tables': {'l2_extractions': l2_cnt},
            'sha256': l2_combined,
        },
        'memory_graph': multi_digest(('memory_facts', 'memory_edges', 'l3_distill_runs')),
        'twin_and_vocab': multi_digest(
            ('twin_persona_profile', 'twin_action_audit', 'vocab_candidates', 'recompute_runs')
        ),
        # A domain of its own, so vaults written before these tables were exported still verify.
        'people_and_dispatches': multi_digest(('person_overrides', 'proactive_dispatches')),
    }

    overall_h = hashlib.sha256()
    for dname in sorted(domains):
        overall_h.update(f"{dname}:{domains[dname]['sha256']}\n".encode())

    return {
        'overall_sha256': overall_h.hexdigest(),
        'domains': domains,
        'fts_counts': fts_counts,
    }


# ---------------------------------------------------------------------------
# Immutable Events Log (events.jsonl)
# ---------------------------------------------------------------------------


def _collect_immutable_events(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Build deterministic immutable event stream for overrides, speakers, tombstones, vocab, twin, recompute."""
    events: list[dict[str, Any]] = []

    def emit(event_type: str, ts_ms: int, entity_id: str, table: str, row: dict[str, Any]) -> None:
        encoded_row = {k: _encode_cell(v) for k, v in row.items()}
        rec_core = {
            'event_type': event_type,
            'ts_ms': int(ts_ms),
            'entity_id': str(entity_id),
            'table': table,
            'data': encoded_row,
        }
        rec_core['event_sha256'] = _sha256_bytes(_canonical_json(rec_core).encode('utf-8'))
        events.append(rec_core)

    for row in _iter_table_rows(con, 'speaker_registry'):
        emit('speaker_register', int(row.get('updated_at_ms') or 0), str(row['speaker_ref']), 'speaker_registry', row)
    for row in _iter_table_rows(con, 'speaker_aliases'):
        emit('speaker_alias', int(row.get('bound_at_ms') or 0), str(row['raw_speaker_key']), 'speaker_aliases', row)
    for row in _iter_table_rows(con, 'user_overrides'):
        emit('user_override', int(row.get('created_at_ms') or 0), str(row['override_id']), 'user_overrides', row)
    for row in _iter_table_rows(con, 'person_overrides'):
        emit('person_override', int(row['created_at_ms']), f"{row['kind']}:{row['subject']}", 'person_overrides', row)
    for row in _iter_table_rows(con, 'tombstones'):
        emit(
            'tombstone', int(row.get('purged_at_ms') or 0), f"{row['entity_type']}:{row['entity_id']}", 'tombstones',
            row,
        )
    for row in _iter_table_rows(con, 'vocab_candidates'):
        if str(row.get('status') or '') in ('approved', 'rejected', 'pinned', 'archived'):
            emit(
                'vocab_decision', int(row.get('updated_at_ms') or 0), str(row['candidate_id']), 'vocab_candidates', row
            )
    for row in _iter_table_rows(con, 'twin_persona_profile'):
        emit('twin_persona', int(row.get('updated_at_ms') or 0), str(row['profile_key']), 'twin_persona_profile', row)
    for row in _iter_table_rows(con, 'twin_action_audit'):
        emit('twin_action_audit', int(row.get('created_at_ms') or 0), str(row['action_id']), 'twin_action_audit', row)
    for row in _iter_table_rows(con, 'recompute_runs'):
        emit('recompute_run', int(row.get('started_at_ms') or 0), str(row['run_id']), 'recompute_runs', row)

    events.sort(key=lambda e: (e['ts_ms'], e['event_type'], e['entity_id']))
    return events


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def unexported_tables(con: sqlite3.Connection) -> dict[str, int]:
    """Tables with rows that a vault neither carries nor can rebuild: name -> row count."""
    tables = {
        str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    } - set(VAULT_TABLES) - DERIVED_TABLES
    virtual = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE sql LIKE 'CREATE VIRTUAL TABLE%'")}
    out: dict[str, int] = {}
    for name in sorted(tables):
        if name.startswith('sqlite_') or any(name == v or name.startswith(v + '_') for v in virtual):
            continue
        rows = int(con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
        if rows:
            out[name] = rows
    return out


def export_vault(
    db_path: str,
    out_dir: str,
    *,
    table_format: str = 'auto',
    include_media: bool = False,
    media_root: str | None = None,
    encrypt_passphrase: str | None = None,
    l0_only: bool = False,
    since_iso: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Export reeng.db into a self-verifying ReEng Sovereign Vault v1 directory.

    Opens `db_path` strictly read-only (`?mode=ro`) so live ingestion never blocks.
    """
    if table_format not in ('auto', 'parquet', 'jsonl.gz'):
        raise ValueError(f'unsupported table_format: {table_format}')
    if table_format == 'parquet' and not _has_pyarrow():
        raise RuntimeError('table_format="parquet" requested but `pyarrow` is not installed')
    eff_format = 'parquet' if (table_format == 'parquet' or (table_format == 'auto' and _has_pyarrow())) else 'jsonl.gz'
    if encrypt_passphrase and not include_media:
        raise ValueError('encrypt_passphrase requires include_media=True')

    out_abs = os.path.abspath(out_dir)
    if os.path.exists(out_abs) and os.listdir(out_abs) and not overwrite:
        raise FileExistsError(f'vault output directory already exists and is non-empty: {out_abs}')

    since_ms: int | None = None
    if since_iso:
        since_ms = rq.parse_iso_ms(since_iso, dt.timezone.utc)

    t0 = _now_ms()
    con = rq.open_ro(db_path)
    try:
        # One read snapshot for the parity digests and every table: a worker tick that commits in between
        # would leave digests that do not match the files, or rows that point to missing parents.
        con.execute('BEGIN')
        # Open & validate source DB BEFORE removing any existing directory when overwrite=True
        parity = compute_db_parity(con)
        skipped = unexported_tables(con)
        if overwrite and os.path.isdir(out_abs):
            shutil.rmtree(out_abs)
        os.makedirs(os.path.join(out_abs, PARQUET_DIRNAME), exist_ok=True)
        settings_map: dict[str, str] = {}
        if rfts.has_table(con, 'settings'):
            settings_map = {str(r[0]): str(r[1]) for r in con.execute('SELECT key, value FROM settings')}

        selected_tables = L0_CORE_TABLES if l0_only else VAULT_TABLES
        table_entries: list[dict[str, Any]] = []
        file_hashes: dict[str, str] = {}
        total_rows = 0
        kept_utt_ids: set[str] | None = None
        kept_scene_ids: set[str] | None = None

        for table in selected_tables:
            if not rfts.has_table(con, table):
                continue
            cols = _table_columns(con, table)
            rows: Iterable[dict[str, Any]] = _iter_table_rows(con, table, since_ms=since_ms)
            # Keep FK consistency on --since partial slices
            if since_ms is not None:
                rows = list(rows)
                if table == 'l0_utterances':
                    kept_utt_ids = {str(r['utterance_id']) for r in rows}
                elif table == 'l1_scenes':
                    kept_scene_ids = {str(r['scene_id']) for r in rows}
                elif table == 'l1_scene_utterances' and kept_scene_ids is not None and kept_utt_ids is not None:
                    rows = [
                        r for r in rows
                        if str(r.get('scene_id')) in kept_scene_ids and str(r.get('utterance_id')) in kept_utt_ids
                    ]
                elif table == 'l1_scene_redirects' and kept_scene_ids is not None:
                    rows = [r for r in rows if str(r.get('to_scene_id')) in kept_scene_ids]
                elif table in ('l2_extractions', 'l3_distill_runs') and kept_scene_ids is not None:
                    rows = [r for r in rows if str(r.get('scene_id')) in kept_scene_ids]
                elif table in ('memory_facts', 'memory_edges') and kept_scene_ids is not None:
                    for r in rows:
                        if r.get('source_scene_id') and str(r['source_scene_id']) not in kept_scene_ids:
                            r['source_scene_id'] = None
                    if table == 'memory_facts':
                        kept_fids = {str(r['fact_id']) for r in rows}
                        for r in rows:
                            if r.get('superseded_by') and str(r['superseded_by']) not in kept_fids:
                                r['superseded_by'] = None
            ext = 'parquet' if eff_format == 'parquet' else 'jsonl.gz'
            rel_path = f'{PARQUET_DIRNAME}/{table}.{ext}'
            abs_path = os.path.join(out_abs, rel_path)
            write_table = _write_table_parquet if eff_format == 'parquet' else _write_table_jsonl_gz
            row_count = write_table(abs_path, cols, rows)
            fsha = _sha256_file(abs_path)
            fsize = os.path.getsize(abs_path)
            file_hashes[rel_path] = fsha
            total_rows += row_count
            table_entries.append({
                'table': table,
                'rel_path': rel_path,
                'format': eff_format,
                'columns': cols,
                'row_count': row_count,
                'bytes': fsize,
                'sha256': fsha,
            })

        events = _collect_immutable_events(con)
        events_abs = os.path.join(out_abs, EVENTS_FILENAME)
        with open(events_abs, 'wb') as ef:
            for ev in events:
                ef.write((_canonical_json(ev) + '\n').encode('utf-8'))
        events_sha = _sha256_file(events_abs)
        file_hashes[EVENTS_FILENAME] = events_sha

        # Optional media export (plaintext or authenticated encryption)
        media_entries: list[dict[str, Any]] = []
        media_missing: list[dict[str, Any]] = []
        media_cipher: str | None = None
        if include_media and rfts.has_table(con, 'media'):
            media_dir_abs = os.path.join(out_abs, MEDIA_DIRNAME)
            os.makedirs(media_dir_abs, exist_ok=True)
            for mrow in _iter_table_rows(con, 'media'):
                mid = str(mrow['media_id'])
                orig_path = str(mrow.get('path') or '')
                cand_paths = [orig_path]
                if media_root and orig_path:
                    cand_paths.append(os.path.join(media_root, os.path.basename(orig_path)))
                src_file = next((p for p in cand_paths if p and os.path.isfile(p)), None)
                if src_file is None:
                    media_missing.append({'media_id': mid, 'path': orig_path})
                    continue
                base_ext = os.path.splitext(src_file)[1] or '.bin'
                with open(src_file, 'rb') as sf:
                    raw_bytes = sf.read()
                plain_sha = _sha256_bytes(raw_bytes)
                if encrypt_passphrase:
                    blob, cipher_name = encrypt_media_bytes(raw_bytes, encrypt_passphrase)
                    media_cipher = cipher_name
                    rel_m = f'{MEDIA_DIRNAME}/{mid}{base_ext}.enc'
                    out_m = os.path.join(out_abs, rel_m)
                    with open(out_m, 'wb') as mf:
                        mf.write(blob)
                    stored_sha = _sha256_bytes(blob)
                    stored_bytes = len(blob)
                else:
                    rel_m = f'{MEDIA_DIRNAME}/{mid}{base_ext}'
                    out_m = os.path.join(out_abs, rel_m)
                    with open(out_m, 'wb') as mf:
                        mf.write(raw_bytes)
                    stored_sha = plain_sha
                    stored_bytes = len(raw_bytes)
                file_hashes[rel_m] = stored_sha
                media_entries.append({
                    'media_id': mid,
                    'orig_path': orig_path,
                    'rel_path': rel_m,
                    'encrypted': bool(encrypt_passphrase),
                    'plaintext_sha256': plain_sha,
                    'plaintext_bytes': len(raw_bytes),
                    'stored_sha256': stored_sha,
                    'stored_bytes': stored_bytes,
                })

        exported_at_ms = _now_ms()
        manifest = {
            'vault_version': VAULT_VERSION,
            'exported_at_ms': exported_at_ms,
            'exported_at_utc': _iso_utc(exported_at_ms),
            'source_db_name': os.path.basename(os.path.abspath(db_path)),
            'schema_versions': {
                'semantic_schema_version': settings_map.get(
                    'semantic_schema_version', sem_schema.SEMANTIC_SCHEMA_VERSION
                ),
                'fts_schema_version': settings_map.get('fts_schema_version', rfts.FTS_SCHEMA_VERSION),
                'l2_fts_schema_version': settings_map.get('l2_fts_schema_version', sem_schema.L2_FTS_SCHEMA_VERSION),
                'facts_fts_schema_version': settings_map.get(
                    'facts_fts_schema_version', sem_schema.FACTS_FTS_SCHEMA_VERSION
                ),
            },
            'options': {
                'table_format': eff_format,
                'l0_only': bool(l0_only),
                'since_ms': since_ms,
                'include_media': bool(include_media),
                'media_encrypted': bool(encrypt_passphrase),
                'media_cipher': media_cipher,
            },
            'tables': table_entries,
            'events': {
                'rel_path': EVENTS_FILENAME,
                'count': len(events),
                'sha256': events_sha,
            },
            'media': {
                'included': bool(include_media),
                'encrypted': bool(encrypt_passphrase),
                'cipher': media_cipher,
                'count': len(media_entries),
                'missing_count': len(media_missing),
                'entries': media_entries,
                'missing': media_missing,
            },
            'file_hashes': file_hashes,
            'parity': parity,
        }
        manifest_abs = os.path.join(out_abs, MANIFEST_FILENAME)
        with open(manifest_abs, 'w', encoding='utf-8') as mf:
            json.dump(manifest, mf, ensure_ascii=False, indent=2, sort_keys=True)
    finally:
        con.close()

    return {
        'ok': True,
        'vault_version': VAULT_VERSION,
        'vault_dir': out_abs,
        'manifest_path': os.path.join(out_abs, MANIFEST_FILENAME),
        'table_format': eff_format,
        'tables_exported': len(table_entries),
        'total_rows': total_rows,
        'events_count': len(events),
        'media_exported': len(media_entries),
        'media_missing': len(media_missing),
        'media_encrypted': bool(encrypt_passphrase),
        'overall_parity_sha256': parity['overall_sha256'],
        'unexported_tables': skipped,
        'took_ms': _now_ms() - t0,
    }


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


def verify_vault(
    vault_dir: str,
    *,
    db_path: str | None = None,
    encrypt_passphrase: str | None = None,
    verify_rows: bool = True,
    fts_just_rebuilt: bool = False,
) -> dict[str, Any]:
    """Verify vault file checksums, events log integrity, optional media crypto, and optional DB 100% parity.

    `fts_just_rebuilt`: the DB's indexes were built from its own tables a moment ago, so a row count that differs
    from the exported DB's index means that index had drifted. That is a warning, not a damaged restore.
    """
    t0 = _now_ms()
    vdir = os.path.abspath(vault_dir)
    manifest_abs = os.path.join(vdir, MANIFEST_FILENAME)
    errors: list[str] = []
    warnings: list[str] = []

    if not os.path.isfile(manifest_abs):
        return {'ok': False, 'vault_dir': vdir, 'errors': [f'missing {MANIFEST_FILENAME}'], 'took_ms': _now_ms() - t0}

    try:
        with open(manifest_abs, encoding='utf-8') as f:
            manifest = json.load(f)
    except (OSError, ValueError) as exc:
        return {'ok': False, 'vault_dir': vdir, 'errors': [f'invalid manifest JSON: {exc}'], 'took_ms': _now_ms() - t0}

    if manifest.get('vault_version') not in ACCEPTED_VAULT_VERSIONS:
        errors.append(f"unsupported vault_version: {manifest.get('vault_version')!r}")

    # 1. File hash verification
    file_hashes = manifest.get('file_hashes') or {}
    files_checked = 0
    for rel_path, expected_sha in sorted(file_hashes.items()):
        try:
            full_path = _safe_rel_path(vdir, str(rel_path))
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if not os.path.isfile(full_path):
            errors.append(f'missing vault file: {rel_path}')
            continue
        actual_sha = _sha256_file(full_path)
        files_checked += 1
        if actual_sha != expected_sha:
            errors.append(f'sha256 mismatch for {rel_path}: expected={expected_sha[:16]} actual={actual_sha[:16]}')

    # 2. Events log verification
    ev_meta = manifest.get('events') or {}
    ev_rel = str(ev_meta.get('rel_path') or EVENTS_FILENAME)
    events_verified = 0
    try:
        ev_abs = _safe_rel_path(vdir, ev_rel)
        if os.path.isfile(ev_abs):
            with open(ev_abs, encoding='utf-8') as ef:
                for line_no, raw in enumerate(ef, 1):
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        rec = json.loads(s)
                    except ValueError as exc:
                        errors.append(f'events.jsonl line {line_no} invalid JSON: {exc}')
                        continue
                    saved_sha = rec.get('event_sha256')
                    rec_copy = {k: v for k, v in rec.items() if k != 'event_sha256'}
                    calc_sha = _sha256_bytes(_canonical_json(rec_copy).encode('utf-8'))
                    if saved_sha != calc_sha:
                        errors.append(f'events.jsonl line {line_no} tampered event_sha256')
                    else:
                        events_verified += 1
            if events_verified != int(ev_meta.get('count') or 0):
                errors.append(f"events count mismatch: manifest={ev_meta.get('count')} actual={events_verified}")
        else:
            errors.append(f'missing events file: {ev_rel}')
    except ValueError as exc:
        errors.append(str(exc))

    # 3. Table artifact readability & row count verification
    tables_checked = 0
    if verify_rows:
        for entry in manifest.get('tables') or []:
            rel = str(entry.get('rel_path') or '')
            fmt = str(entry.get('format') or 'jsonl.gz')
            expected_rows = int(entry.get('row_count') or 0)
            try:
                tpath = _safe_rel_path(vdir, rel)
                if not os.path.isfile(tpath):
                    errors.append(f'missing table file: {rel}')
                    continue
                if fmt == 'parquet':
                    if not _has_pyarrow():
                        errors.append(f'cannot read parquet table {rel}: pyarrow not installed')
                        continue
                    _, rows = _read_table_parquet(tpath)
                else:
                    _, rows = _read_table_jsonl_gz(tpath)
                tables_checked += 1
                if len(rows) != expected_rows:
                    errors.append(f'row count mismatch for {rel}: manifest={expected_rows} actual={len(rows)}')
            except Exception as exc:  # noqa: BLE001
                errors.append(f'failed reading table {rel}: {exc}')

    # 4. Media verification (including decryption auth tag check when passphrase given)
    media_verified = 0
    media_meta = manifest.get('media') or {}
    for mentry in media_meta.get('entries') or []:
        mrel = str(mentry.get('rel_path') or '')
        try:
            mpath = _safe_rel_path(vdir, mrel)
            if not os.path.isfile(mpath):
                errors.append(f'missing media file: {mrel}')
                continue
            with open(mpath, 'rb') as mf:
                blob = mf.read()
            if _sha256_bytes(blob) != mentry.get('stored_sha256'):
                errors.append(f'media stored_sha256 mismatch: {mrel}')
                continue
            if mentry.get('encrypted') and encrypt_passphrase:
                plain = decrypt_media_bytes(blob, encrypt_passphrase)
                if _sha256_bytes(plain) != mentry.get('plaintext_sha256'):
                    errors.append(f'media decrypted plaintext_sha256 mismatch: {mrel}')
                    continue
            media_verified += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f'media verify failed ({mrel}): {exc}')

    # 5. Optional live/restored DB 100% parity comparison
    parity_report: dict[str, Any] | None = None
    if db_path:
        con = rq.open_ro(db_path)
        try:
            actual_parity = compute_db_parity(con)
        finally:
            con.close()
        expected_parity = manifest.get('parity') or {}
        exp_domains = expected_parity.get('domains') or {}
        act_domains = actual_parity.get('domains') or {}
        domain_results: dict[str, Any] = {}
        matched = 0
        total_domains = len(exp_domains)
        for dname, exp_d in sorted(exp_domains.items()):
            act_d = act_domains.get(dname) or {}
            same = (exp_d.get('sha256') == act_d.get('sha256')) and (exp_d.get('count') == act_d.get('count'))
            if same:
                matched += 1
            else:
                errors.append(
                    f"parity mismatch in domain '{dname}': "
                    f"expected(count={exp_d.get('count')}, sha={str(exp_d.get('sha256'))[:12]}) != "
                    f"actual(count={act_d.get('count')}, sha={str(act_d.get('sha256'))[:12]})"
                )
            domain_results[dname] = {
                'match': same,
                'expected_count': exp_d.get('count'),
                'actual_count': act_d.get('count'),
                'expected_sha256': exp_d.get('sha256'),
                'actual_sha256': act_d.get('sha256'),
            }

        exp_fts = expected_parity.get('fts_counts') or {}
        act_fts = actual_parity.get('fts_counts') or {}
        fts_match = exp_fts == act_fts
        if not fts_match:
            (warnings if fts_just_rebuilt else errors).append(
                f'FTS5 row count mismatch: expected={exp_fts} actual={act_fts}'
            )

        parity_rate = (matched / total_domains) if total_domains else 1.0
        parity_report = {
            'parity_rate': parity_rate,
            'parity_pct': round(parity_rate * 100.0, 2),
            # over the domains the vault knows: the overall digest changes whenever a version adds a domain
            'overall_match': matched == total_domains and fts_match,
            'domains': domain_results,
            'fts_match': fts_match,
            'expected_fts': exp_fts,
            'actual_fts': act_fts,
        }

    return {
        'ok': len(errors) == 0,
        'vault_version': manifest.get('vault_version'),
        'vault_dir': vdir,
        'files_checked': files_checked,
        'tables_checked': tables_checked,
        'events_verified': events_verified,
        'media_verified': media_verified,
        'parity': parity_report,
        'errors': errors,
        'warnings': warnings,
        'took_ms': _now_ms() - t0,
    }


# ---------------------------------------------------------------------------
# Cold Restore
# ---------------------------------------------------------------------------


def _upsert_rows(con: sqlite3.Connection, table: str, cols: list[str], rows: list[dict[str, Any]]) -> int:
    if not rows or not cols:
        return 0
    table_cols = set(_table_columns(con, table))
    use_cols = [c for c in cols if c in table_cols]
    if not use_cols:
        return 0
    col_sql = ', '.join(f'"{c}"' for c in use_cols)
    ph_sql = ', '.join('?' for _ in use_cols)
    sql = f'INSERT OR REPLACE INTO "{table}" ({col_sql}) VALUES ({ph_sql})'
    tuples = [tuple(r.get(c) for c in use_cols) for r in rows]
    con.executemany(sql, tuples)
    return len(tuples)


def _replay_events_log(con: sqlite3.Connection, events_path: str) -> int:
    """Idempotently replay events.jsonl records into their respective tables."""
    allowed_tables = {
        'speaker_registry',
        'speaker_aliases',
        'user_overrides',
        'person_overrides',
        'tombstones',
        'vocab_candidates',
        'twin_persona_profile',
        'twin_action_audit',
        'recompute_runs',
    }
    replayed = 0
    with open(events_path, encoding='utf-8') as ef:
        for raw in ef:
            s = raw.strip()
            if not s:
                continue
            rec = json.loads(s)
            tbl = str(rec.get('table') or '')
            if tbl not in allowed_tables or not rfts.has_table(con, tbl):
                continue
            data = rec.get('data') or {}
            if not isinstance(data, dict):
                continue
            decoded = {k: _decode_cell(v) for k, v in data.items()}
            _upsert_rows(con, tbl, list(decoded.keys()), [decoded])
            replayed += 1
    return replayed


def restore_vault(
    vault_dir: str,
    target_db: str,
    *,
    target_media_dir: str | None = None,
    encrypt_passphrase: str | None = None,
    replay_events: bool = True,
    rebuild_fts: bool = True,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Deterministically cold-restore a ReEng Sovereign Vault v1 into `target_db`.

    Atomic: writes into a temporary SQLite DB in the target directory, verifies FK integrity
    and rebuilds all 4 FTS5 indexes, atomically replaces `target_db`, and verifies 100% parity.
    """
    t0 = _now_ms()
    vdir = os.path.abspath(vault_dir)
    tdb_abs = os.path.abspath(target_db)

    if os.path.exists(tdb_abs) and not overwrite:
        raise FileExistsError(f'target DB already exists (pass overwrite=True to replace): {tdb_abs}')

    # Fail-closed pre-flight integrity verification
    pre = verify_vault(vdir, encrypt_passphrase=encrypt_passphrase, verify_rows=True)
    if not pre['ok']:
        raise ValueError(f"vault integrity check failed before restore: {'; '.join(pre['errors'][:5])}")

    with open(os.path.join(vdir, MANIFEST_FILENAME), encoding='utf-8') as mf:
        manifest = json.load(mf)

    media_meta = manifest.get('media') or {}
    if media_meta.get('included') and media_meta.get('encrypted') and target_media_dir and not encrypt_passphrase:
        raise ValueError('vault media is encrypted; provide encrypt_passphrase to restore media')

    os.makedirs(os.path.dirname(tdb_abs) or '.', exist_ok=True)
    fd, tmp_db = tempfile.mkstemp(prefix='.reeng_restore_', suffix='.db', dir=os.path.dirname(tdb_abs) or '.')
    os.close(fd)
    with contextlib.suppress(OSError):
        os.remove(tmp_db)

    restored_tables: dict[str, int] = {}
    events_replayed = 0
    media_restored = 0
    fts_res: dict[str, Any] = {}

    try:
        con = sqlite3.connect(tmp_db, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            con.execute('PRAGMA journal_mode = WAL')
            con.execute('PRAGMA synchronous = NORMAL')
            con.execute('PRAGMA foreign_keys = OFF')
            ring.ensure_schema(con)
            sem_schema.ensure_semantic_schema(con)
            if con.in_transaction:
                con.commit()

            # Build table lookup from manifest and restore in strict topological order
            manifest_tables = {str(e['table']): e for e in (manifest.get('tables') or [])}
            con.execute('BEGIN IMMEDIATE')
            try:
                for table in VAULT_TABLES:
                    entry = manifest_tables.get(table)
                    if not entry or not rfts.has_table(con, table):
                        continue
                    tpath = _safe_rel_path(vdir, str(entry['rel_path']))
                    fmt = str(entry.get('format') or 'jsonl.gz')
                    if fmt == 'parquet':
                        cols, rows = _read_table_parquet(tpath)
                    else:
                        cols, rows = _read_table_jsonl_gz(tpath)
                    inserted = _upsert_rows(con, table, cols, rows)
                    restored_tables[table] = inserted

                if replay_events:
                    ev_rel = str((manifest.get('events') or {}).get('rel_path') or EVENTS_FILENAME)
                    ev_abs = _safe_rel_path(vdir, ev_rel)
                    if os.path.isfile(ev_abs):
                        events_replayed = _replay_events_log(con, ev_abs)

                con.executemany('DELETE FROM settings WHERE key = ?', [(k,) for k in _DERIVED_STATE_SETTINGS])

                # Restore optional media files and remap media.path when target_media_dir is requested
                if target_media_dir and media_meta.get('entries'):
                    os.makedirs(target_media_dir, exist_ok=True)
                    for mentry in media_meta['entries']:
                        mrel = str(mentry['rel_path'])
                        msrc = _safe_rel_path(vdir, mrel)
                        with open(msrc, 'rb') as mf:
                            raw_blob = mf.read()
                        out_name = os.path.basename(mrel)
                        if mentry.get('encrypted') and out_name.endswith('.enc'):
                            out_name = out_name[:-4]
                        if not out_name or out_name in ('.', '..'):
                            raise ValueError(f'unsafe media filename in manifest: {mrel!r}')
                        data = (
                            decrypt_media_bytes(raw_blob, str(encrypt_passphrase))
                            if mentry.get('encrypted')
                            else raw_blob
                        )
                        if _sha256_bytes(data) != mentry.get('plaintext_sha256'):
                            raise ValueError(f'restored media checksum mismatch: {mrel}')
                        dest_media = os.path.abspath(os.path.join(target_media_dir, out_name))
                        with open(dest_media, 'wb') as outf:
                            outf.write(data)
                        con.execute(
                            'UPDATE media SET path = ? WHERE media_id = ?', (dest_media, str(mentry['media_id']))
                        )
                        media_restored += 1

                # Enforce FK integrity before committing
                fk_violations = con.execute('PRAGMA foreign_key_check').fetchall()
                if fk_violations:
                    raise ValueError(f'foreign key check failed after restore: {len(fk_violations)} violations')
                con.commit()
            except BaseException:
                if con.in_transaction:
                    con.rollback()
                raise

            con.execute('PRAGMA foreign_keys = ON')
            if rebuild_fts:
                fts_res['l0'] = rfts.rebuild_fts(con)
                fts_res['l2'] = sem_schema.rebuild_l2_fts(con)
                fts_res['facts'] = sem_schema.rebuild_facts_fts(con)
            con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            con.close()

        # Remove stale WAL/SHM sidecars if replacing an existing DB
        for suffix in ('-wal', '-shm'):
            with contextlib.suppress(OSError):
                os.remove(tdb_abs + suffix)
            with contextlib.suppress(OSError):
                os.remove(tmp_db + suffix)
        os.replace(tmp_db, tdb_abs)
    except BaseException:
        for p in (tmp_db, tmp_db + '-wal', tmp_db + '-shm'):
            with contextlib.suppress(OSError):
                os.remove(p)
        raise

    # Post-restore 100% parity verification (skip strict parity error only when l0_only/since partial export)
    opts = manifest.get('options') or {}
    is_full_export = not bool(opts.get('l0_only')) and opts.get('since_ms') is None
    post_verify = verify_vault(
        vdir,
        db_path=tdb_abs,
        encrypt_passphrase=encrypt_passphrase,
        verify_rows=False,
        fts_just_rebuilt=rebuild_fts,
    ) if is_full_export else None

    return {
        'ok': post_verify is None or bool(post_verify['ok']),
        'vault_version': VAULT_VERSION,
        'vault_dir': vdir,
        'target_db': tdb_abs,
        'restored_tables': restored_tables,
        'events_replayed': events_replayed,
        'media_restored': media_restored,
        'fts_rebuilt': fts_res,
        'parity': post_verify['parity'] if post_verify else None,
        'verify_errors': post_verify['errors'] if post_verify else [],
        'verify_warnings': post_verify['warnings'] if post_verify else [],
        'took_ms': _now_ms() - t0,
    }
