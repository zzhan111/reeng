"""scout_import.py — Offline `.rcap` v1 bundle validator, importer, and workflow trace adapter for ReEng Scout.

Implements the ReEng side of `docs/specs/rcap-v1-spec.md`:
1. Strict fail-closed archive validation (`validate_rcap_archive`):
   - Path whitelist, zip-slip / drive-letter / symlink rejection, duplicate-entry rejection
   - Streamed uncompressed quota enforcement (zip-bomb protection)
   - Bidirectional SHA-256 + byte-length verification against `manifest.json`
2. Zero-destruction ReEng ingestion (`import_rcap_bundle`):
   - Registers device (`kind='scout'`), records `clock_observations`, creates idempotent `ingest_batches`
   - Re-runs defense-in-depth `reeng_screen.redact_and_classify` + password/excluded-app blocking
     BEFORE writing any screenshot to disk (redacted frames NEVER hit ReEng storage)
   - Indexes keyframes into `l0_screen_spans` + `l0_screen_fts` (CJK Bigram FTS5) and coalesced focus
     windows into `l1_screen_spans`
   - Persists ordered click/scroll/focus/popup/clipboard_meta/bookmark events into `l0_ui_actions`
   - Feeds `mic`/`sys` audio tracks through `reeng_ingest.ingest_file` (SenseVoice + CAM++ + xcorr)
   - Optionally runs CPU-only RapidOCR (`reeng_ocr.py`, 0 MB GPU VRAM) on UIA-sparse frames, with
     post-OCR redaction and automatic disk deletion if sensitive content is discovered
3. Workflow trace reconstruction (`query_scout_trace`) + golden fixture builder (`build_rcap_bundle`).
"""
from __future__ import annotations

import contextlib
import functools
import gzip
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable
from typing import Any


def _ensure_paths() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    adapters_root = os.path.abspath(os.path.join(here, '..'))
    repo_root = os.path.abspath(os.path.join(here, '..', '..'))
    for cand in (
        os.path.join(repo_root, 'core', 'ingest'),
        os.path.join(repo_root, 'core'),
        repo_root,
        adapters_root,
        os.path.join(repo_root, 'adapters'),
    ):
        if os.path.isdir(cand) and cand not in sys.path:
            sys.path.insert(0, cand)


_ensure_paths()
import reeng_fts as rfts
import reeng_ingest as ring
import reeng_ocr as rocr
import reeng_screen as rss
from semantic import schema as sem_schema

RCAP_SCHEMA_VERSION = 'reeng.scout.v1'
ACCEPTED_RCAP_SCHEMA_VERSIONS = frozenset({'reeng.scout.v1', 'recall.scout.v1'})
RCAP_SPEC_VERSION = '1.0'
SCOUT_ADAPTER = 'scout_import'
SCOUT_FRAME_ADAPTER = 'scout_frames'
DEFAULT_PRIVACY_SCOPE = 'internal_discovery'

DEFAULT_MAX_FILES = 20_000
DEFAULT_MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
DEFAULT_MAX_MANIFEST_BYTES = 16 * 1024 * 1024            # 16 MiB
DEFAULT_MAX_FRAME_BYTES = 25 * 1024 * 1024               # 25 MiB
MAX_A11Y_BYTES = 256 * 1024 * 1024                       # 256 MiB, unpacked
FOCUS_MAX_SPAN_MS = 900_000                              # 15 min
CLIPBOARD_HANDOFF_WINDOW_MS = 60_000                     # 60 s copy -> paste edge window

_SESSION_ID_RE = re.compile(r'^[A-Za-z0-9_-]{8,64}$')
_DEVICE_ID_RE = re.compile(r'^[a-z0-9_-]{1,32}$')
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:')
_AUDIO_REL_RE = re.compile(r'^audio/[A-Za-z0-9._-]+\.(?:ogg|opus|wav|m4a|mp3|flac|aac)$', re.IGNORECASE)
_FRAME_REL_RE = re.compile(r'^frames/[A-Za-z0-9._-]+\.(?:webp|png|jpg|jpeg)$', re.IGNORECASE)
_RECIPIENT_ZH_RE = re.compile(r'发给([^\s_./\\:*?"<>|()（）\[\]【】]{1,24})')
_RECIPIENT_EN_RE = re.compile(r'(?:^|[_-])to[_-]([A-Za-z0-9_-]{1,24})(?:$|[_.-])', re.IGNORECASE)

VALID_ACTION_TYPES = frozenset({
    'click',
    'scroll',
    'focus',
    'app_switch',
    'popup',
    'clipboard_meta',
    'bookmark',
    'frame',
    'pause',
    'resume',
    'redacted',
})
VALID_AUDIO_CHANNELS = frozenset({'mic', 'sys', 'mixed'})
_ALLOWED_DIRS = frozenset({'audio/', 'frames/'})

_SCOUT_DDL = (
    """
    CREATE TABLE IF NOT EXISTS l0_ui_actions (
      action_id        TEXT PRIMARY KEY,
      session_id       TEXT NOT NULL,
      source_adapter   TEXT NOT NULL,
      device_id        TEXT NOT NULL,
      ingest_batch_id  TEXT REFERENCES ingest_batches(batch_id),
      seq              INTEGER NOT NULL,
      utc_ms           INTEGER NOT NULL,
      rel_ms           INTEGER NOT NULL DEFAULT 0,
      action_type      TEXT NOT NULL CHECK (action_type IN (
                          'click', 'scroll', 'focus', 'app_switch', 'popup',
                          'clipboard_meta', 'bookmark', 'frame', 'pause', 'resume', 'redacted'
                       )),
      app_name         TEXT NOT NULL,
      window_title     TEXT NOT NULL,
      domain           TEXT,
      category         TEXT NOT NULL,
      monitor_id       TEXT,
      px_x             INTEGER,
      px_y             INTEGER,
      norm_x           REAL,
      norm_y           REAL,
      element_role     TEXT,
      element_name     TEXT,
      element_id       TEXT,
      frame_span_id    TEXT,
      a11y_tree_id     TEXT,
      note             TEXT NOT NULL DEFAULT '',
      redacted         INTEGER NOT NULL DEFAULT 0,
      privacy_scope    TEXT NOT NULL DEFAULT 'internal_discovery',
      payload_json     TEXT NOT NULL DEFAULT '{}',
      updated_at_ms    INTEGER NOT NULL
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_ui_actions_session ON l0_ui_actions(session_id, seq)',
    'CREATE INDEX IF NOT EXISTS idx_ui_actions_time ON l0_ui_actions(device_id, utc_ms)',
    'CREATE INDEX IF NOT EXISTS idx_ui_actions_type ON l0_ui_actions(action_type, utc_ms)',
    'CREATE INDEX IF NOT EXISTS idx_ui_actions_frame ON l0_ui_actions(frame_span_id)',
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ensure_scout_schema(con: sqlite3.Connection) -> None:
    """Create `l0_ui_actions` table and indexes idempotently without committing caller transactions."""
    for stmt in _SCOUT_DDL:
        con.execute(stmt)


def derive_device_id(session_id: str, device_id_hint: str | None = None) -> str:
    """Return a valid ReEng `device_id` (`^[a-z0-9_-]{1,32}$`) for a Scout session."""
    if device_id_hint:
        cand = str(device_id_hint).strip().lower()
        if _DEVICE_ID_RE.fullmatch(cand):
            return cand
    digest = hashlib.sha256(str(session_id).encode('utf-8')).hexdigest()[:12]
    return f'scout_{digest}'


def parse_scout_filename_recipient(filename: str) -> str | None:
    """Extract optional DingTalk recipient name from filename conventions (`*_发给吴工.exe` / `*_to_alice.exe`)."""
    base = os.path.basename(filename or '')
    stem = os.path.splitext(base)[0]
    m_zh = _RECIPIENT_ZH_RE.search(stem)
    if m_zh:
        return m_zh.group(1).strip()
    m_en = _RECIPIENT_EN_RE.search(stem)
    if m_en:
        return m_en.group(1).strip()
    return None


def _is_safe_member_path(name: str) -> tuple[bool, str | None]:
    """Validate a single `.rcap` ZIP member path against strict whitelist & traversal guards."""
    if not name or '\x00' in name:
        return False, f'empty or NUL member path: {name!r}'
    if '\\' in name or name.startswith('/') or _WIN_DRIVE_RE.match(name):
        return False, f'unsafe absolute/backslash path: {name!r}'
    parts = name.split('/')
    if any(p in ('..', '.') for p in parts):
        return False, f'path traversal segment in member: {name!r}'
    norm = posixpath.normpath(name)
    if norm != name:
        return False, f'non-canonical member path: {name!r}'
    if name in ('manifest.json', 'events.jsonl', 'a11y_trees.jsonl.gz'):
        return True, None
    if _AUDIO_REL_RE.fullmatch(name) or _FRAME_REL_RE.fullmatch(name):
        return True, None
    return False, f'path outside rcap-v1 whitelist: {name!r}'


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_entry_bytes: int,
    remaining_total: int,
) -> tuple[bytes | None, int, str, str | None]:
    """Stream-read a ZIP entry while enforcing real uncompressed size bounds and computing SHA-256."""
    limit = min(max_entry_bytes, remaining_total)
    h = hashlib.sha256()
    buf = bytearray()
    total = 0
    with zf.open(info, 'r') as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                return None, total, '', f'uncompressed size exceeds quota for {info.filename!r}'
            h.update(chunk)
            buf.extend(chunk)
    return bytes(buf), total, h.hexdigest(), None


def _stream_hash_zip_member(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_entry_bytes: int,
    remaining_total: int,
) -> tuple[int, str, str | None]:
    """Stream-hash a ZIP entry without buffering the entire file in memory."""
    limit = min(max_entry_bytes, remaining_total)
    h = hashlib.sha256()
    total = 0
    with zf.open(info, 'r') as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                return total, '', f'uncompressed size exceeds quota for {info.filename!r}'
            h.update(chunk)
    return total, h.hexdigest(), None


def validate_rcap_archive(
    rcap_path: str,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
    max_manifest_bytes: int = DEFAULT_MAX_MANIFEST_BYTES,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> dict[str, Any]:
    """Fail-closed integrity, schema, and security validation for a `.rcap` v1 ZIP bundle."""
    path = os.path.abspath(rcap_path)
    errors: list[str] = []
    if not os.path.isfile(path):
        return {'ok': False, 'path': path, 'errors': [f'rcap file not found: {path}'], 'manifest': None}

    try:
        with zipfile.ZipFile(path, 'r') as zf:
            infos = zf.infolist()
            if len(infos) > int(max_files):
                return {
                    'ok': False,
                    'path': path,
                    'errors': [f'archive entry count {len(infos)} exceeds max_files={max_files}'],
                    'manifest': None,
                }

            seen_names: set[str] = set()
            file_infos: dict[str, zipfile.ZipInfo] = {}
            for info in infos:
                name = info.filename
                if name in seen_names:
                    errors.append(f'duplicate ZIP member detected: {name!r}')
                    continue
                seen_names.add(name)

                mode = (info.external_attr >> 16) & 0o170000
                if stat.S_ISLNK(mode):
                    errors.append(f'symlink entry forbidden in rcap archive: {name!r}')
                    continue

                if info.is_dir():
                    if name not in _ALLOWED_DIRS:
                        errors.append(f'unexpected directory entry in rcap archive: {name!r}')
                    continue

                ok_path, err = _is_safe_member_path(name)
                if not ok_path:
                    errors.append(err or f'unsafe path: {name!r}')
                    continue
                file_infos[name] = info

            if 'manifest.json' not in file_infos:
                errors.append('missing required manifest.json')
            if 'events.jsonl' not in file_infos:
                errors.append('missing required events.jsonl')
            if errors:
                return {'ok': False, 'path': path, 'errors': errors, 'manifest': None}

            remaining = int(max_uncompressed_bytes)
            raw_manifest, m_size, _, m_err = _read_zip_member_bounded(
                zf, file_infos['manifest.json'], max_entry_bytes=int(max_manifest_bytes), remaining_total=remaining,
            )
            if m_err or raw_manifest is None:
                return {
                    'ok': False, 'path': path, 'errors': [m_err or 'failed to read manifest.json'], 'manifest': None,
                }
            remaining -= m_size

            try:
                manifest = json.loads(raw_manifest.decode('utf-8'))
            except (UnicodeDecodeError, ValueError) as exc:
                return {'ok': False, 'path': path, 'errors': [f'invalid manifest.json: {exc}'], 'manifest': None}

            if not isinstance(manifest, dict):
                return {
                    'ok': False, 'path': path, 'errors': ['manifest.json root must be a JSON object'], 'manifest': None,
                }

            if manifest.get('schema_version') not in ACCEPTED_RCAP_SCHEMA_VERSIONS:
                errors.append(
                    f"unsupported schema_version: {manifest.get('schema_version')!r} (expected {RCAP_SCHEMA_VERSION!r})"
                )

            spec_ver = str(manifest.get('spec_version') or '')
            spec_parts = spec_ver.split('.')
            if len(spec_parts) < 2 or not all(p.isdigit() for p in spec_parts[:2]) or int(spec_parts[0]) != 1:
                errors.append(f'unsupported spec_version: {spec_ver!r} (expected 1.x)')

            session_id = str(manifest.get('session_id') or '')
            if not _SESSION_ID_RE.fullmatch(session_id):
                errors.append(f'invalid session_id: {session_id!r}')

            try:
                started_ms = int(manifest['started_utc_ms'])
                ended_ms = int(manifest['ended_utc_ms'])
                if started_ms <= 0 or ended_ms < started_ms:
                    errors.append(f'invalid session time bounds: started={started_ms}, ended={ended_ms}')
            except (KeyError, TypeError, ValueError):
                errors.append('manifest.json requires integer started_utc_ms and ended_utc_ms')

            declared_files = manifest.get('files')
            if not isinstance(declared_files, list) or not declared_files:
                errors.append('manifest.json requires a non-empty files[] integrity list')
                return {'ok': False, 'path': path, 'errors': errors, 'manifest': manifest}

            declared_map: dict[str, dict[str, Any]] = {}
            for idx, entry in enumerate(declared_files):
                if not isinstance(entry, dict):
                    errors.append(f'manifest.files[{idx}] must be an object')
                    continue
                rel = str(entry.get('rel_path') or '')
                sha = str(entry.get('sha256') or '').lower()
                ok_p, p_err = _is_safe_member_path(rel)
                if not ok_p or rel == 'manifest.json':
                    errors.append(p_err or f'invalid manifest.files[{idx}].rel_path: {rel!r}')
                    continue
                if rel in declared_map:
                    errors.append(f'duplicate rel_path in manifest.files: {rel!r}')
                    continue
                if not _SHA256_RE.fullmatch(sha):
                    errors.append(f'invalid sha256 in manifest.files for {rel!r}')
                    continue
                try:
                    nbytes = int(entry['bytes'])
                    if nbytes < 0:
                        raise ValueError('negative')
                except (KeyError, TypeError, ValueError):
                    errors.append(f'invalid byte length in manifest.files for {rel!r}')
                    continue
                declared_map[rel] = {'sha256': sha, 'bytes': nbytes}

            archive_non_manifest = {k for k in file_infos if k != 'manifest.json'}
            undeclared = sorted(archive_non_manifest - set(declared_map.keys()))
            for ghost in undeclared:
                errors.append(f'undeclared file in archive (missing from manifest.files): {ghost!r}')

            missing_declared = sorted(set(declared_map.keys()) - archive_non_manifest)
            for miss in missing_declared:
                errors.append(f'declared file missing from archive: {miss!r}')

            for idx, tr in enumerate(manifest.get('audio_tracks') or []):
                if not isinstance(tr, dict):
                    errors.append(f'manifest.audio_tracks[{idx}] must be an object')
                    continue
                ch = str(tr.get('channel') or '')
                rel = str(tr.get('rel_path') or '')
                if ch not in VALID_AUDIO_CHANNELS:
                    errors.append(f'invalid audio track channel: {ch!r}')
                if not _AUDIO_REL_RE.fullmatch(rel) or rel not in declared_map:
                    errors.append(f'audio track rel_path missing or invalid: {rel!r}')

            if errors:
                return {'ok': False, 'path': path, 'errors': errors, 'manifest': manifest}

            # Stream-verify every declared file's SHA-256 and real uncompressed size
            total_verified_bytes = m_size
            verified_files = 0
            for rel, expected in sorted(declared_map.items()):
                info = file_infos[rel]
                entry_cap = int(max_frame_bytes) if rel.startswith('frames/') else remaining
                actual_size, actual_sha, r_err = _stream_hash_zip_member(
                    zf, info, max_entry_bytes=entry_cap, remaining_total=remaining,
                )
                if r_err:
                    errors.append(r_err)
                    break
                remaining -= actual_size
                total_verified_bytes += actual_size
                if actual_size != expected['bytes']:
                    errors.append(
                        f'byte size mismatch for {rel!r}: expected={expected["bytes"]} actual={actual_size}'
                    )
                    continue
                if actual_sha != expected['sha256']:
                    errors.append(
                        f'sha256 mismatch for {rel!r}: expected={expected["sha256"][:16]} actual={actual_sha[:16]}'
                    )
                    continue
                verified_files += 1

            return {
                'ok': len(errors) == 0,
                'path': path,
                'session_id': session_id,
                'spec_version': spec_ver,
                'files_verified': verified_files,
                'total_uncompressed_bytes': total_verified_bytes,
                'errors': errors,
                'manifest': manifest,
            }
    except zipfile.BadZipFile as exc:
        return {'ok': False, 'path': path, 'errors': [f'corrupt zip archive: {exc}'], 'manifest': None}
    except OSError as exc:
        return {'ok': False, 'path': path, 'errors': [f'failed reading archive: {exc}'], 'manifest': None}


def _load_a11y_trees(zf: zipfile.ZipFile) -> dict[str, dict[str, Any]]:
    trees: dict[str, dict[str, Any]] = {}
    if 'a11y_trees.jsonl.gz' not in zf.namelist():
        return trees
    raw_gz = zf.read('a11y_trees.jsonl.gz')
    with gzip.GzipFile(fileobj=io.BytesIO(raw_gz), mode='rb') as gz:
        data = gz.read(MAX_A11Y_BYTES + 1)
        if len(data) > MAX_A11Y_BYTES:
            raise ValueError(f'a11y_trees.jsonl.gz unpacks to more than {MAX_A11Y_BYTES} bytes')
        for raw_line in data.splitlines():
            s = raw_line.decode('utf-8', errors='replace').strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get('tree_id'):
                trees[str(obj['tree_id'])] = obj
    return trees


def _load_events(zf: zipfile.ZipFile) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    raw = zf.read('events.jsonl').decode('utf-8')
    for line_no, ln in enumerate(raw.splitlines(), 1):
        s = ln.strip()
        if not s:
            continue
        obj = json.loads(s)
        if not isinstance(obj, dict):
            raise ValueError(f'events.jsonl line {line_no} is not a JSON object')
        events.append(obj)
    events.sort(key=lambda e: (int(e.get('utc_ms') or 0), int(e.get('seq') or 0)))
    return events


def _sanitize_event(
    ev: dict[str, Any],
    *,
    excluded_apps: frozenset[str],
    a11y_trees: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Apply ReEng defense-in-depth redaction & normalization to one raw `.rcap` event."""
    action_type = str(ev.get('event_type') or 'frame').strip().lower()
    if action_type not in VALID_ACTION_TYPES:
        action_type = 'frame'

    raw_app = str(ev.get('app_name') or '').strip() or 'unknown'
    raw_title = str(ev.get('window_title') or '').strip()
    raw_url = ev.get('browser_url')
    element = ev.get('element') if isinstance(ev.get('element'), dict) else {}
    frame = ev.get('frame') if isinstance(ev.get('frame'), dict) else {}
    data = ev.get('data') if isinstance(ev.get('data'), dict) else {}

    tree_id = str(frame.get('a11y_tree_id') or '').strip() or None
    tree_obj = a11y_trees.get(tree_id) if tree_id else None
    a11y_parts: list[str] = []
    for cand in (frame.get('a11y_text'), tree_obj.get('text_flat') if isinstance(tree_obj, dict) else None):
        txt = str(cand or '').strip()
        if txt and txt not in a11y_parts:
            a11y_parts.append(txt)
    raw_a11y = '\n'.join(a11y_parts)

    el_name_raw = str(element.get('name') or '').strip()
    el_role = str(element.get('role') or '').strip() or None
    el_id = str(element.get('automation_id') or '').strip() or None
    is_password = bool(element.get('is_password'))
    note_raw = str(data.get('note') or '').strip()

    # Check both client redaction flags and ReEng's own redaction ruleset
    client_redacted = bool(ev.get('redacted')) or action_type == 'redacted'
    app_excluded = raw_app.lower() in excluded_apps
    rc = rss.redact_and_classify(raw_app, raw_title, raw_url, raw_a11y)
    note_rc = rss.redact_and_classify(raw_app, raw_title, raw_url, note_raw) if note_raw else {'redacted': 0}

    is_redacted = bool(client_redacted or app_excluded or is_password or rc['redacted'] or note_rc['redacted'])

    if is_redacted:
        red_title = rc['window_title'] if rc['redacted'] else (
            '[redacted_password]' if is_password else (
                '[excluded_app]' if app_excluded else '[redacted_scout]'
            )
        )
        safe_payload: dict[str, Any] = {'redacted_reason': (
            'password_field' if is_password else (
                'excluded_app' if app_excluded else (
                    str(data.get('reason') or 'privacy_shield')
                )
            )
        )}
        return {
            'action_type': action_type,
            'app_name': rc['app_name'],
            'window_title': red_title,
            'domain': None if (is_password or app_excluded or rc['redacted']) else rc['domain'],
            'category': 'other' if (is_password or app_excluded) else rc['category'],
            'text_raw': '',
            'text_clean': '',
            'element_role': el_role if not is_password else 'PasswordField',
            'element_name': None,
            'element_id': None,
            'note': '',
            'redacted': 1,
            'a11y_tree_id': None,
            'frame': None,  # Never persist redacted screenshots
            'payload': safe_payload,
        }

    clean_el_name = rss._scrub_secrets(rfts.normalize_cjk_text(el_name_raw))[:200] if el_name_raw else None
    clean_note = rss._scrub_secrets(rfts.normalize_cjk_text(note_raw))[:500] if note_raw else ''

    # Strip any potentially sensitive value_hint or unknown raw text from payload
    clean_payload = dict(data)
    clean_payload.pop('note', None)
    clean_payload.pop('raw_text', None)
    clean_payload.pop('clipboard_text', None)
    if element:
        clean_el = {
            k: v for k, v in element.items()
            if k in ('role', 'automation_id', 'class_name', 'bounds', 'is_password')
        }
        if clean_el_name:
            clean_el['name'] = clean_el_name
        clean_payload['element'] = clean_el

    # Combine UIA text with element/bookmark metadata for full Chinese FTS5 recall
    text_pieces: list[str] = []
    if rc['text_clean']:
        text_pieces.append(rc['text_clean'])
    if clean_el_name and clean_el_name not in rc['text_clean']:
        text_pieces.append(f'[{el_role or "UI"}] {clean_el_name}')
    if clean_note and clean_note not in rc['text_clean']:
        text_pieces.append(f'[重点] {clean_note}')
    merged_clean = '\n'.join(text_pieces)
    merged_raw = rc['text_raw'] or merged_clean

    frame_out = None
    if frame and frame.get('rel_path'):
        frame_out = {
            'frame_id': str(frame.get('frame_id') or os.path.splitext(os.path.basename(str(frame['rel_path'])))[0]),
            'rel_path': str(frame['rel_path']),
            'trigger': str(frame.get('trigger') or action_type),
            'width': frame.get('width'),
            'height': frame.get('height'),
            'monitor_id': frame.get('monitor_id') or ev.get('monitor_id'),
            'grid_changed_tiles': frame.get('grid_changed_tiles'),
            'a11y_tree_id': tree_id,
            'has_a11y': bool(rc['text_clean']),
        }

    return {
        'action_type': action_type,
        'app_name': rc['app_name'],
        'window_title': rc['window_title'],
        'domain': rc['domain'],
        'category': rc['category'],
        'text_raw': merged_raw,
        'text_clean': merged_clean,
        'element_role': el_role,
        'element_name': clean_el_name,
        'element_id': el_id,
        'note': clean_note,
        'redacted': 0,
        'a11y_tree_id': tree_id,
        'frame': frame_out,
        'payload': clean_payload,
    }


def _coalesce_focus_spans(
    sanitized_events: list[dict[str, Any]],
    *,
    session_id: str,
    device_id: str,
    ended_utc_ms: int,
) -> list[dict[str, Any]]:
    """Collapse granular scout events into clean `l1_screen_spans` focused windows."""
    spans: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None

    def _close(end_ms: int) -> None:
        nonlocal active
        if active is None:
            return
        active['end_ms'] = max(active['start_ms'], int(end_ms))
        raw_key = f"{SCOUT_ADAPTER}|{session_id}|{active['start_ms']}|{active['app_name']}|{active['window_title']}"
        active['span_id'] = f"scout_foc_{hashlib.sha256(raw_key.encode('utf-8')).hexdigest()[:16]}"
        spans.append(active)
        active = None

    for item in sanitized_events:
        utc_ms = int(item['utc_ms'])
        atype = item['action_type']
        if atype == 'pause':
            _close(utc_ms)
            continue
        if atype == 'resume':
            continue
        key = (item['app_name'], item['window_title'], item['domain'] or '', item['category'], int(item['redacted']))
        if active is not None:
            cur_key = (
                active['app_name'],
                active['window_title'],
                active['domain'] or '',
                active['category'],
                int(active['redacted']),
            )
            if cur_key == key and (utc_ms - int(active['start_ms'])) <= FOCUS_MAX_SPAN_MS:
                active['end_ms'] = max(int(active['end_ms']), utc_ms)
                continue
            _close(utc_ms)

        active = {
            'device_id': device_id,
            'adapter': SCOUT_ADAPTER,
            'span_kind': 'focused',
            'start_ms': utc_ms,
            'end_ms': utc_ms,
            'app_name': item['app_name'],
            'window_title': item['window_title'],
            'domain': item['domain'],
            'category': item['category'],
            'platform': None,
            'redacted': int(item['redacted']),
        }

    _close(ended_utc_ms)
    return spans


def _detect_clipboard_handoffs(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect cross-app `copy/cut -> paste` manual-glue workflows from clipboard metadata events."""
    handoffs: list[dict[str, Any]] = []
    last_copy: dict[str, Any] | None = None
    for act in actions:
        if act.get('redacted') or act.get('action_type') != 'clipboard_meta':
            continue
        payload = act.get('payload') or {}
        op = str(payload.get('op') or '').lower()
        if op in ('copy', 'cut'):
            last_copy = act
        elif op == 'paste' and last_copy is not None:
            gap_ms = int(act['utc_ms']) - int(last_copy['utc_ms'])
            if 0 <= gap_ms <= CLIPBOARD_HANDOFF_WINDOW_MS and last_copy['app_name'] != act['app_name']:
                copy_p = last_copy.get('payload') or {}
                handoffs.append({
                    'from_app': last_copy['app_name'],
                    'from_window': last_copy['window_title'],
                    'to_app': act['app_name'],
                    'to_window': act['window_title'],
                    'gap_ms': gap_ms,
                    'format': copy_p.get('format') or payload.get('format') or 'unknown',
                    'char_len': copy_p.get('char_len'),
                    'line_count': copy_p.get('line_count'),
                    'copy_action_id': last_copy['action_id'],
                    'paste_action_id': act['action_id'],
                    'at_utc_ms': int(act['utc_ms']),
                })
    return handoffs


def enrich_scout_frames_ocr(
    con: sqlite3.Connection,
    session_id: str,
    *,
    ocr_fn: Callable[[str], tuple[list[str], dict[str, Any]]] | None = None,
    min_a11y_cjk: int = 40,
    limit: int = 200,
    min_score: float = rocr.DEFAULT_MIN_SCORE,
    pending_dir: str | None = None,
) -> dict[str, Any]:
    """Run CPU-only RapidOCR on UIA-sparse non-redacted frames of a Scout session (0 MB GPU VRAM).

    If OCR discovers sensitive auth/finance content, redacts the span AND deletes the screenshot file.
    """
    t0 = _now_ms()
    if rocr._pending_backlog(pending_dir) >= 4:
        return {'ok': True, 'deferred': 'asr_backlog', 'candidates': 0, 'enriched': 0, 'took_ms': 0}

    if ocr_fn is None:
        if not rocr.is_available():
            return {'ok': True, 'skipped': 'rapidocr_unavailable', 'candidates': 0, 'enriched': 0, 'took_ms': 0}
        ocr_fn = functools.partial(rocr.default_ocr_fn, min_score=min_score)

    rows = con.execute(
        "SELECT span_id, app_name, window_title, domain, text_source, text_raw, text_clean, meta_json "
        "FROM l0_screen_spans "
        "WHERE source_adapter = ? AND capture_kind = 'frame' AND redacted = 0 "
        "AND json_extract(meta_json, '$.session_id') = ? "
        "AND COALESCE(json_extract(meta_json, '$.snapshot_path'), '') != '' "
        "AND COALESCE(json_extract(meta_json, '$.rapidocr_done'), 0) = 0 "
        "ORDER BY start_ms ASC",
        (SCOUT_FRAME_ADAPTER, session_id),
    ).fetchall()

    candidates = [r for r in rows if rocr._cjk_len(str(r['text_clean'] or '')) < int(min_a11y_cjk)][:int(limit)]
    stats: dict[str, Any] = {
        'ok': True,
        'session_id': session_id,
        'scanned': len(rows),
        'candidates': len(candidates),
        'enriched': 0,
        'redacted_by_ocr': 0,
        'empty_ocr': 0,
        'skipped_missing_file': 0,
        'errors': 0,
        'total_new_cjk': 0,
    }
    if not candidates:
        stats['took_ms'] = _now_ms() - t0
        return stats

    # Run CPU ONNX OCR strictly OUTSIDE SQLite write transactions
    computed: list[dict[str, Any]] = []
    for r in candidates:
        try:
            meta = json.loads(r['meta_json'] or '{}')
        except ValueError:
            meta = {}
        snap_path = str(meta.get('snapshot_path') or '').strip()
        if not snap_path or not os.path.isfile(snap_path):
            stats['skipped_missing_file'] += 1
            meta['rapidocr_missing_file'] = True
            computed.append({'kind': 'missing', 'span_id': r['span_id'], 'meta': meta})
            continue
        try:
            lines, ometa = ocr_fn(snap_path)
            computed.append({
                'kind': 'ok',
                'row': r,
                'meta': meta,
                'snap_path': snap_path,
                'lines': lines or [],
                'ometa': ometa or {},
            })
        except Exception as exc:  # noqa: BLE001
            stats['errors'] += 1
            meta['rapidocr_errors'] = int(meta.get('rapidocr_errors') or 0) + 1
            meta['rapidocr_last_error'] = str(exc)[:200]
            computed.append({'kind': 'error', 'span_id': r['span_id'], 'meta': meta})

    now = _now_ms()
    outer_tx = con.in_transaction
    if not outer_tx:
        con.execute('BEGIN IMMEDIATE')
    files_to_delete: list[str] = []
    try:
        for item in computed:
            if item['kind'] in ('missing', 'error'):
                con.execute(
                    'UPDATE l0_screen_spans SET meta_json=?, updated_at_ms=? WHERE span_id=? AND redacted=0',
                    (json.dumps(item['meta'], ensure_ascii=False), now, item['span_id']),
                )
                continue

            r = item['row']
            meta = item['meta']
            snap_path = item['snap_path']
            ocr_raw = '\n'.join(str(ln).strip() for ln in item['lines'] if str(ln).strip())
            dom = r['domain']
            synth_url = f'https://{dom}' if dom and dom != '[redacted]' else None
            rc = rss.redact_and_classify(r['app_name'], r['window_title'], synth_url, ocr_raw)

            meta['rapidocr_done'] = True
            meta['rapidocr_engine'] = str(item['ometa'].get('engine') or 'rapidocr')
            meta['rapidocr_ms'] = int(item['ometa'].get('elapsed_ms') or 0)

            if rc['redacted'] or (ocr_raw and rss._FINANCE_RE.search(ocr_raw)):
                for key in ('snapshot_path', 'element_name', 'bookmark_note'):
                    meta.pop(key, None)
                files_to_delete.append(snap_path)
                red_title = rc['window_title'] if rc['redacted'] else '[redacted_sensitive]'
                red_dom = rc['domain'] if rc['redacted'] else '[redacted]'
                con.execute(
                    "UPDATE l0_screen_spans SET window_title=?, domain=?, category='other', text_raw='', "
                    "text_clean='', "
                    'redacted=1, meta_json=?, updated_at_ms=? WHERE span_id=?',
                    (red_title, red_dom, json.dumps(meta, ensure_ascii=False), now, r['span_id']),
                )
                con.execute(
                    "UPDATE l0_ui_actions SET window_title=?, domain=?, category='other', element_name=NULL, note='', "
                    "payload_json='{}', redacted=1, updated_at_ms=? WHERE frame_span_id=?",
                    (red_title, red_dom, now, r['span_id']),
                )
                rfts.delete_screen_fts(con, r['span_id'])
                stats['redacted_by_ocr'] += 1
                continue

            ocr_clean = rc['text_clean']
            if not ocr_clean:
                con.execute(
                    'UPDATE l0_screen_spans SET meta_json=?, updated_at_ms=? WHERE span_id=?',
                    (json.dumps(meta, ensure_ascii=False), now, r['span_id']),
                )
                stats['empty_ocr'] += 1
                continue

            prev_clean = str(r['text_clean'] or '')
            prev_raw = str(r['text_raw'] or '')
            merged_clean = rss._append_new_lines(prev_clean, ocr_clean) if prev_clean else ocr_clean
            merged_raw = rss._append_new_lines(prev_raw, rc['text_raw']) if prev_raw else rc['text_raw']
            new_source = 'hybrid_rapidocr' if prev_clean else 'rapidocr'
            meta['rapidocr_cjk'] = rocr._cjk_len(merged_clean)

            con.execute(
                'UPDATE l0_screen_spans SET text_source=?, text_raw=?, text_clean=?, meta_json=?, updated_at_ms=? '
                'WHERE span_id=? AND redacted=0',
                (new_source, merged_raw, merged_clean, json.dumps(meta, ensure_ascii=False), now, r['span_id']),
            )
            rfts.upsert_screen_fts(con, r['span_id'], r['app_name'], rc['window_title'], rc['domain'], merged_clean)
            stats['enriched'] += 1
            stats['total_new_cjk'] += rocr._cjk_len(ocr_clean)

        if not outer_tx:
            con.commit()
    except BaseException:
        if not outer_tx and con.in_transaction:
            con.rollback()
        raise

    for p in files_to_delete:
        with contextlib.suppress(OSError):
            os.remove(p)

    stats['took_ms'] = _now_ms() - t0
    return stats


def import_rcap_bundle(
    con: sqlite3.Connection,
    rcap_path: str,
    *,
    media_root: str | None = None,
    dry_run: bool = False,
    ingest_audio: bool = True,
    run_ocr: bool = False,
    ocr_fn: Callable[[str], tuple[list[str], dict[str, Any]]] | None = None,
    ocr_min_a11y_cjk: int = 40,
    ocr_limit: int = 200,
    audio_ingest_fn: Callable[..., dict[str, Any]] | None = None,
    clock_offset_override_ms: int | None = None,
    pending_dir: str | None = None,
) -> dict[str, Any]:
    """Validate and import a ReEng Scout `.rcap` v1 bundle idempotently into `reeng.db`."""
    if con.in_transaction:
        raise RuntimeError('import_rcap_bundle() requires a connection with no open transaction')

    t0 = _now_ms()
    val = validate_rcap_archive(rcap_path)
    if not val['ok']:
        raise ValueError('invalid .rcap archive: ' + '; '.join(val['errors']))

    manifest = val['manifest']
    session_id = str(manifest['session_id'])
    device_id = derive_device_id(session_id, manifest.get('device_id_hint'))
    source_ref = f'scout:{session_id}'
    started_ms = int(manifest['started_utc_ms'])
    ended_ms = int(manifest['ended_utc_ms'])
    title = str(manifest.get('title') or session_id).strip()
    project = str(manifest.get('project') or '').strip() or None
    stakeholder = str(manifest.get('stakeholder_name') or '').strip() or None
    recipient = str(manifest.get('recipient_name') or '').strip() or parse_scout_filename_recipient(rcap_path)
    privacy_scope = str(manifest.get('privacy_scope') or DEFAULT_PRIVACY_SCOPE).strip() or DEFAULT_PRIVACY_SCOPE

    clock_meta = manifest.get('clock') if isinstance(manifest.get('clock'), dict) else {}
    clock_method = str(clock_meta.get('method') or 'local_rtc')
    clock_offset_ms = (
        int(clock_offset_override_ms)
        if clock_offset_override_ms is not None
        else int(clock_meta.get('offset_ms') or 0)
    )
    clock_unc_ms = int(clock_meta.get('uncertainty_ms') or 5000)

    red_policy = manifest.get('redaction_policy') if isinstance(manifest.get('redaction_policy'), dict) else {}
    excluded_apps = frozenset(
        str(a).strip().lower() for a in (red_policy.get('excluded_apps') or []) if str(a).strip()
    )

    if not dry_run:
        rfts.ensure_fts_schema(con)
        sem_schema.ensure_semantic_schema(con)
        ensure_scout_schema(con)
        if con.in_transaction:
            con.commit()
        existing = con.execute(
            "SELECT batch_id FROM ingest_batches WHERE source_ref = ? AND status = 'ready' LIMIT 1",
            (source_ref,),
        ).fetchone()
        if existing is not None:
            return {
                'ok': True,
                'skipped': 'already_ingested',
                'session_id': session_id,
                'device_id': device_id,
                'source_ref': source_ref,
                'batch_id': existing['batch_id'],
                'took_ms': _now_ms() - t0,
            }

    # Parse events & a11y trees and run defense-in-depth redaction BEFORE any disk/DB writes
    with zipfile.ZipFile(val['path'], 'r') as zf:
        archive_members = frozenset(zf.namelist())
        a11y_trees = _load_a11y_trees(zf)
        raw_events = _load_events(zf)

    prepared_actions: list[dict[str, Any]] = []
    prepared_frames: dict[str, dict[str, Any]] = {}
    redacted_frame_rels: set[str] = set()
    redacted_count = 0
    bookmarks_count = 0

    for idx, ev in enumerate(raw_events, 1):
        event_id = str(ev.get('event_id') or f'ev_{idx:06d}')
        seq = int(ev.get('seq') or idx)
        utc_ms = int(ev.get('utc_ms') or started_ms) - clock_offset_ms
        rel_ms = int(ev['rel_ms'] if ev.get('rel_ms') is not None else max(0, utc_ms + clock_offset_ms - started_ms))
        san = _sanitize_event(ev, excluded_apps=excluded_apps, a11y_trees=a11y_trees)
        raw_frame = ev.get('frame') if isinstance(ev.get('frame'), dict) else {}
        if san['redacted']:
            redacted_count += 1
            if raw_frame.get('rel_path'):
                redacted_frame_rels.add(str(raw_frame['rel_path']))
        elif san['action_type'] == 'bookmark':
            bookmarks_count += 1

        data = ev.get('data') if isinstance(ev.get('data'), dict) else {}
        px_x = int(data['x']) if isinstance(data.get('x'), (int, float)) and not san['redacted'] else None
        px_y = int(data['y']) if isinstance(data.get('y'), (int, float)) and not san['redacted'] else None
        norm_x = float(data['norm_x']) if isinstance(data.get('norm_x'), (int, float)) and not san['redacted'] else None
        norm_y = float(data['norm_y']) if isinstance(data.get('norm_y'), (int, float)) and not san['redacted'] else None

        frame_span_id: str | None = None
        finfo = san['frame']
        if finfo is not None and not san['redacted']:
            rel_p = finfo['rel_path']
            if rel_p not in archive_members:
                raise ValueError(f'event {event_id!r} references missing frame member: {rel_p!r}')
            fid = finfo['frame_id']
            frame_span_id = f'scout_frame:{session_id}:{fid}'
            if frame_span_id not in prepared_frames:
                prepared_frames[frame_span_id] = {
                    'span_id': frame_span_id,
                    'frame_id': fid,
                    'rel_path': rel_p,
                    'start_ms': utc_ms,
                    'end_ms': utc_ms,
                    'app_name': san['app_name'],
                    'window_title': san['window_title'],
                    'domain': san['domain'],
                    'category': san['category'],
                    'text_source': 'accessibility' if finfo['has_a11y'] else 'scout_frame',
                    'text_raw': san['text_raw'],
                    'text_clean': san['text_clean'],
                    'meta': {
                        'session_id': session_id,
                        'frame_id': fid,
                        'trigger': finfo['trigger'],
                        'width': finfo['width'],
                        'height': finfo['height'],
                        'monitor_id': finfo['monitor_id'],
                        'grid_changed_tiles': finfo['grid_changed_tiles'],
                        'a11y_tree_id': finfo['a11y_tree_id'],
                        'privacy_scope': privacy_scope,
                        'click_xy': [px_x, px_y] if px_x is not None and px_y is not None else None,
                        'norm_xy': [norm_x, norm_y] if norm_x is not None and norm_y is not None else None,
                        'element_role': san['element_role'],
                        'element_name': san['element_name'],
                        'bookmark_note': san['note'] if san['action_type'] == 'bookmark' else None,
                    },
                }
            else:
                existing_f = prepared_frames[frame_span_id]
                existing_f['end_ms'] = max(existing_f['end_ms'], utc_ms)
                if san['action_type'] == 'bookmark' and san['note']:
                    existing_f['meta']['bookmark_note'] = san['note']
                    existing_f['text_clean'] = rss._append_new_lines(existing_f['text_clean'], f"[重点] {san['note']}")
                    existing_f['text_raw'] = rss._append_new_lines(existing_f['text_raw'], f"[重点] {san['note']}")

        prepared_actions.append({
            'action_id': f'sact:{session_id}:{event_id}',
            'session_id': session_id,
            'seq': seq,
            'utc_ms': utc_ms,
            'rel_ms': rel_ms,
            'action_type': san['action_type'],
            'app_name': san['app_name'],
            'window_title': san['window_title'],
            'domain': san['domain'],
            'category': san['category'],
            'monitor_id': str(ev.get('monitor_id') or '') or None,
            'px_x': px_x,
            'px_y': px_y,
            'norm_x': norm_x,
            'norm_y': norm_y,
            'element_role': san['element_role'],
            'element_name': san['element_name'],
            'element_id': san['element_id'],
            'frame_span_id': frame_span_id,
            'a11y_tree_id': san['a11y_tree_id'],
            'note': san['note'],
            'redacted': san['redacted'],
            'privacy_scope': privacy_scope,
            'payload': san['payload'],
        })

    # Never allow any frame marked redacted anywhere in the session to be extracted
    if redacted_frame_rels:
        purged_spans = {sid for sid, fsp in prepared_frames.items() if fsp['rel_path'] in redacted_frame_rels}
        for sid in purged_spans:
            prepared_frames.pop(sid, None)
        if purged_spans:
            for act in prepared_actions:
                if act['frame_span_id'] in purged_spans:
                    act['frame_span_id'] = None
                    act['redacted'] = 1
                    act['element_name'] = None
                    act['note'] = ''
                    act['payload'] = {}

    focus_spans = _coalesce_focus_spans(
        prepared_actions,
        session_id=session_id,
        device_id=device_id,
        ended_utc_ms=ended_ms - clock_offset_ms,
    )
    clipboard_handoffs = _detect_clipboard_handoffs(prepared_actions)
    audio_tracks = [tr for tr in (manifest.get('audio_tracks') or []) if isinstance(tr, dict)]

    if dry_run:
        return {
            'ok': True,
            'dry_run': True,
            'session_id': session_id,
            'device_id': device_id,
            'source_ref': source_ref,
            'title': title,
            'project': project,
            'stakeholder_name': stakeholder,
            'recipient_name': recipient,
            'privacy_scope': privacy_scope,
            'actions_count': len(prepared_actions),
            'frames_count': len(prepared_frames),
            'focus_spans_count': len(focus_spans),
            'bookmarks_count': bookmarks_count,
            'redacted_count': redacted_count,
            'clipboard_handoffs_count': len(clipboard_handoffs),
            'audio_tracks_count': len(audio_tracks),
            'took_ms': _now_ms() - t0,
        }

    # Extract ONLY non-redacted frame images to ReEng media storage
    eff_media_root = os.path.abspath(media_root or ring.MEDIA_DIR)
    session_frames_dir = os.path.join(eff_media_root, 'scout', session_id, 'frames')
    extracted_frame_paths: list[str] = []
    if prepared_frames:
        os.makedirs(session_frames_dir, exist_ok=True)
        with zipfile.ZipFile(val['path'], 'r') as zf:
            for fspan in prepared_frames.values():
                rel = fspan['rel_path']
                fname = os.path.basename(rel)
                dest_path = os.path.join(session_frames_dir, fname)
                with zf.open(rel, 'r') as src, open(dest_path, 'wb') as dst:
                    shutil.copyfileobj(src, dst, 1 << 16)
                fspan['meta']['snapshot_path'] = dest_path
                extracted_frame_paths.append(dest_path)

    now = _now_ms()
    batch_id = 'scb_' + uuid.uuid4().hex[:16]
    device_label = f'ReEng Scout ({stakeholder or title})'[:120]
    batch_manifest = {
        'schema_version': RCAP_SCHEMA_VERSION,
        'spec_version': val['spec_version'],
        'session_id': session_id,
        'title': title,
        'project': project,
        'stakeholder_name': stakeholder,
        'recipient_name': recipient,
        'privacy_scope': privacy_scope,
        'tz_offset_min': int(manifest.get('tz_offset_min') or 480),
        'host': manifest.get('host') or {},
        'monitors': manifest.get('monitors') or [],
        'redaction_policy': red_policy,
        'clipboard_handoffs_count': len(clipboard_handoffs),
        'frames_written': len(prepared_frames),
        'actions_written': len(prepared_actions),
        'bookmarks_count': bookmarks_count,
        'redacted_count': redacted_count,
        'rcap_filename': os.path.basename(val['path']),
    }

    con.execute('BEGIN IMMEDIATE')
    try:
        con.execute(
            'INSERT OR IGNORE INTO devices (device_id, label, kind, created_at_ms) VALUES (?, ?, ?, ?)',
            (device_id, device_label, 'scout', now),
        )
        con.execute(
            'INSERT INTO clock_observations (device_id, at_utc_ms, offset_ms, uncertainty_ms, method, detail_json) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (device_id, started_ms - clock_offset_ms, clock_offset_ms, clock_unc_ms, f'scout:{clock_method}',
             json.dumps({'session_id': session_id, 'clock': clock_meta}, ensure_ascii=False)),
        )
        con.execute(
            'INSERT INTO ingest_batches (batch_id, source_adapter, device_id, ingested_at_ms, '
            'range_start_ms, range_end_ms, clock_offset_ms, status, manifest_json, source_ref) '
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?)",
            (
                batch_id, SCOUT_ADAPTER, device_id, now,
                started_ms - clock_offset_ms, ended_ms - clock_offset_ms,
                clock_offset_ms, json.dumps(batch_manifest, ensure_ascii=False), source_ref,
            ),
        )

        for fspan in prepared_frames.values():
            con.execute(
                'INSERT INTO l0_screen_spans (span_id, source_adapter, device_id, ingest_batch_id, '
                'capture_kind, start_ms, end_ms, app_name, window_title, domain, category, '
                'text_source, text_raw, text_clean, redacted, meta_json, updated_at_ms) '
                "VALUES (?, ?, ?, ?, 'frame', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?) "
                'ON CONFLICT(span_id) DO UPDATE SET '
                'text_source=excluded.text_source, text_raw=excluded.text_raw, text_clean=excluded.text_clean, '
                'meta_json=excluded.meta_json, updated_at_ms=excluded.updated_at_ms',
                (
                    fspan['span_id'], SCOUT_FRAME_ADAPTER, device_id, batch_id,
                    fspan['start_ms'], fspan['end_ms'], fspan['app_name'], fspan['window_title'],
                    fspan['domain'], fspan['category'], fspan['text_source'],
                    fspan['text_raw'], fspan['text_clean'],
                    json.dumps(fspan['meta'], ensure_ascii=False), now,
                ),
            )
            rfts.upsert_screen_fts(
                con, fspan['span_id'], fspan['app_name'], fspan['window_title'], fspan['domain'], fspan['text_clean'],
            )

        for foc in focus_spans:
            con.execute(
                'INSERT INTO l1_screen_spans (span_id, device_id, adapter, span_kind, start_ms, end_ms, '
                'app_name, window_title, domain, category, platform, redacted) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(span_id) DO UPDATE SET '
                'end_ms=MAX(l1_screen_spans.end_ms, excluded.end_ms), window_title=excluded.window_title, '
                'domain=excluded.domain, category=excluded.category, redacted=excluded.redacted',
                (
                    foc['span_id'], foc['device_id'], foc['adapter'], foc['span_kind'],
                    foc['start_ms'], foc['end_ms'], foc['app_name'], foc['window_title'],
                    foc['domain'], foc['category'], foc['platform'], foc['redacted'],
                ),
            )

        for act in prepared_actions:
            con.execute(
                'INSERT INTO l0_ui_actions (action_id, session_id, source_adapter, device_id, ingest_batch_id, '
                'seq, utc_ms, rel_ms, action_type, app_name, window_title, domain, category, monitor_id, '
                'px_x, px_y, norm_x, norm_y, element_role, element_name, element_id, frame_span_id, '
                'a11y_tree_id, note, redacted, privacy_scope, payload_json, updated_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(action_id) DO UPDATE SET '
                'window_title=excluded.window_title, domain=excluded.domain, category=excluded.category, '
                'element_name=excluded.element_name, note=excluded.note, redacted=excluded.redacted, '
                'payload_json=excluded.payload_json, updated_at_ms=excluded.updated_at_ms',
                (
                    act['action_id'], act['session_id'], SCOUT_ADAPTER, device_id, batch_id,
                    act['seq'], act['utc_ms'], act['rel_ms'], act['action_type'],
                    act['app_name'], act['window_title'], act['domain'], act['category'], act['monitor_id'],
                    act['px_x'], act['px_y'], act['norm_x'], act['norm_y'],
                    act['element_role'], act['element_name'], act['element_id'], act['frame_span_id'],
                    act['a11y_tree_id'], act['note'], act['redacted'], act['privacy_scope'],
                    json.dumps(act['payload'], ensure_ascii=False), now,
                ),
            )
        con.commit()
    except BaseException:
        con.rollback()
        for p in extracted_frame_paths:
            with contextlib.suppress(OSError):
                os.remove(p)
        raise

    # Ingest audio tracks strictly OUTSIDE SQLite write transactions
    audio_results: list[dict[str, Any]] = []
    audio_errors: list[dict[str, Any]] = []
    if ingest_audio and audio_tracks:
        do_ingest = audio_ingest_fn or ring.ingest_file
        with tempfile.TemporaryDirectory(prefix=f'scout_audio_{session_id[:16]}_') as tmp_dir, \
                zipfile.ZipFile(val['path'], 'r') as zf:
            for tr in audio_tracks:
                ch = str(tr['channel'])
                rel = str(tr['rel_path'])
                ext = os.path.splitext(rel)[1].lower() or '.ogg'
                tmp_audio = os.path.join(tmp_dir, f'{session_id}_{ch}{ext}')
                with zf.open(rel, 'r') as src, open(tmp_audio, 'wb') as dst:
                    shutil.copyfileobj(src, dst, 1 << 16)
                tr_start = int(tr.get('start_utc_ms') or started_ms) - clock_offset_ms
                tr_dur = int(tr.get('duration_ms') or max(0, ended_ms - started_ms))
                tr_ref = f'scout:{session_id}:audio:{ch}'
                try:
                    ares = do_ingest(
                        con,
                        tmp_audio,
                        device_id,
                        f'scout_audio_{ch}',
                        tr_ref,
                        title=f'{title} ({ch})',
                        upload_utc_ms=tr_start + tr_dur,
                        manifest={
                            'session_id': session_id,
                            'channel': ch,
                            'privacy_scope': privacy_scope,
                            'project': project,
                            'stakeholder_name': stakeholder,
                            'device_name': tr.get('device_name'),
                        },
                        hint=f'@{tr_start}',
                        channel=ch,
                    )
                    audio_results.append({'channel': ch, 'source_ref': tr_ref, 'result': ares})
                except Exception as exc:  # noqa: BLE001
                    audio_errors.append({'channel': ch, 'source_ref': tr_ref, 'error': str(exc)})

    # Optional CPU-only RapidOCR enrichment (strictly 0 MB GPU VRAM)
    ocr_res: dict[str, Any] | None = None
    if run_ocr and prepared_frames:
        ocr_res = enrich_scout_frames_ocr(
            con,
            session_id,
            ocr_fn=ocr_fn,
            min_a11y_cjk=ocr_min_a11y_cjk,
            limit=ocr_limit,
            pending_dir=pending_dir,
        )

    return {
        'ok': len(audio_errors) == 0,
        'session_id': session_id,
        'device_id': device_id,
        'source_ref': source_ref,
        'batch_id': batch_id,
        'title': title,
        'project': project,
        'stakeholder_name': stakeholder,
        'recipient_name': recipient,
        'privacy_scope': privacy_scope,
        'frames_written': len(prepared_frames),
        'focus_spans_written': len(focus_spans),
        'actions_written': len(prepared_actions),
        'bookmarks_count': bookmarks_count,
        'redacted_count': redacted_count,
        'clipboard_handoffs': clipboard_handoffs,
        'audio_results': audio_results,
        'audio_errors': audio_errors,
        'ocr': ocr_res,
        'took_ms': _now_ms() - t0,
    }


def query_scout_trace(con: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Read-only workflow trace view for an imported Scout session (foundation for L2 discovery_prd & MCP)."""
    if not rfts.has_table(con, 'l0_ui_actions'):
        return {'ok': False, 'error': 'l0_ui_actions table not initialized', 'session_id': session_id}

    batch = con.execute(
        'SELECT batch_id, device_id, range_start_ms, range_end_ms, manifest_json '
        "FROM ingest_batches WHERE source_ref = ? AND status = 'ready' LIMIT 1",
        (f'scout:{session_id}',),
    ).fetchone()
    if batch is None:
        return {'ok': False, 'error': f'scout session not found: {session_id}', 'session_id': session_id}

    try:
        manifest = json.loads(batch['manifest_json'] or '{}')
    except ValueError:
        manifest = {}

    action_rows = con.execute(
        'SELECT a.*, s.text_clean AS frame_text, s.meta_json AS frame_meta_json '
        'FROM l0_ui_actions a '
        'LEFT JOIN l0_screen_spans s ON s.span_id = a.frame_span_id '
        'WHERE a.session_id = ? ORDER BY a.seq ASC, a.utc_ms ASC',
        (session_id,),
    ).fetchall()

    actions: list[dict[str, Any]] = []
    bookmarks: list[dict[str, Any]] = []
    apps_map: dict[str, dict[str, Any]] = {}
    for r in action_rows:
        try:
            payload = json.loads(r['payload_json'] or '{}')
        except ValueError:
            payload = {}
        try:
            fmeta = json.loads(r['frame_meta_json'] or '{}')
        except ValueError:
            fmeta = {}
        snap_path = None if r['redacted'] else fmeta.get('snapshot_path')
        item = {
            'action_id': r['action_id'],
            'seq': int(r['seq']),
            'utc_ms': int(r['utc_ms']),
            'rel_ms': int(r['rel_ms']),
            'action_type': r['action_type'],
            'app_name': r['app_name'],
            'window_title': r['window_title'],
            'domain': r['domain'],
            'category': r['category'],
            'px_x': r['px_x'],
            'px_y': r['px_y'],
            'norm_x': r['norm_x'],
            'norm_y': r['norm_y'],
            'element_role': r['element_role'],
            'element_name': r['element_name'],
            'frame_span_id': r['frame_span_id'],
            'snapshot_path': snap_path,
            'frame_text': '' if r['redacted'] else (r['frame_text'] or ''),
            'note': r['note'],
            'redacted': bool(r['redacted']),
            'payload': payload,
        }
        actions.append(item)
        if not item['redacted']:
            astat = apps_map.setdefault(item['app_name'], {'app_name': item['app_name'], 'actions': 0, 'frames': 0})
            astat['actions'] += 1
            if item['frame_span_id']:
                astat['frames'] += 1
            if item['action_type'] == 'bookmark':
                bookmarks.append({
                    'action_id': item['action_id'],
                    'utc_ms': item['utc_ms'],
                    'rel_ms': item['rel_ms'],
                    'app_name': item['app_name'],
                    'window_title': item['window_title'],
                    'note': item['note'],
                    'frame_span_id': item['frame_span_id'],
                    'snapshot_path': snap_path,
                })

    handoffs = _detect_clipboard_handoffs(actions)

    utterances: list[dict[str, Any]] = []
    if rfts.has_table(con, 'l0_utterances'):
        urows = con.execute(
            'SELECT utterance_id, channel, start_ms, end_ms, text_clean, speaker_ref, lang, emotion '
            'FROM l0_utterances WHERE device_id = ? AND start_ms >= ? AND start_ms <= ? ORDER BY start_ms ASC',
            (batch['device_id'], int(batch['range_start_ms'] or 0) - 60_000, int(batch['range_end_ms'] or 0) + 60_000),
        ).fetchall()
        utterances = [dict(u) for u in urows]

    return {
        'ok': True,
        'session_id': session_id,
        'device_id': batch['device_id'],
        'batch_id': batch['batch_id'],
        'range_start_ms': batch['range_start_ms'],
        'range_end_ms': batch['range_end_ms'],
        'manifest': manifest,
        'apps_summary': sorted(apps_map.values(), key=lambda x: (-x['actions'], x['app_name'])),
        'bookmarks': bookmarks,
        'clipboard_handoffs': handoffs,
        'actions': actions,
        'utterances': utterances,
    }


def build_rcap_bundle(
    out_path: str,
    manifest_fields: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    frames: dict[str, bytes] | None = None,
    audio_files: dict[str, bytes] | None = None,
    a11y_trees: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a spec-compliant `.rcap` v1 ZIP archive with exact SHA-256 manifest entries (golden fixture helper)."""
    members: dict[str, bytes] = {}
    events_bytes = '\n'.join(json.dumps(e, ensure_ascii=False, separators=(',', ':')) for e in events).encode('utf-8')
    if events_bytes:
        events_bytes += b'\n'
    members['events.jsonl'] = events_bytes

    if a11y_trees is not None:
        buf = io.BytesIO()
        with gzip.GzipFile(filename='', mode='wb', fileobj=buf, mtime=0) as gz:
            for tree in a11y_trees:
                gz.write((json.dumps(tree, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))
        members['a11y_trees.jsonl.gz'] = buf.getvalue()

    for rel, raw in sorted((frames or {}).items()):
        members[rel] = raw
    for rel, raw in sorted((audio_files or {}).items()):
        members[rel] = raw

    files_list = [
        {'rel_path': rel, 'sha256': _sha256_bytes(raw), 'bytes': len(raw)}
        for rel, raw in sorted(members.items())
    ]

    manifest = {
        'schema_version': RCAP_SCHEMA_VERSION,
        'spec_version': RCAP_SPEC_VERSION,
        'privacy_scope': DEFAULT_PRIVACY_SCOPE,
        **manifest_fields,
        'files': files_list,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode('utf-8')

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with zipfile.ZipFile(out_path, 'w') as zf:
        zf.writestr('manifest.json', manifest_bytes, compress_type=zipfile.ZIP_DEFLATED)
        for rel, raw in sorted(members.items()):
            ctype = (
                zipfile.ZIP_STORED
                if rel.endswith(('.webp', '.png', '.jpg', '.jpeg', '.ogg', '.opus', '.gz', '.m4a', '.mp3'))
                else zipfile.ZIP_DEFLATED
            )
            zf.writestr(rel, raw, compress_type=ctype)

    return {'path': os.path.abspath(out_path), 'manifest': manifest, 'member_count': len(members) + 1}
