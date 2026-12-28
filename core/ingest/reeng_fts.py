"""reeng_fts.py — Chinese text normalization, zero-dep CJK Bigram FTS5, and l0_screen_spans DDL.

Solves two empirically verified Chinese capture/search failures on WIN:
1. Windows.Media.Ocr inserts spaces between every adjacent CJK character (e.g. "调 研 中").
   `normalize_cjk_text()` removes spurious spaces between CJK characters and CJK punctuation
   while preserving ASCII/English word spacing and newlines.
2. SQLite FTS5 `unicode61` treats unspaced Chinese sentences as single giant tokens, returning 0 hits
   for normal 2+ char Chinese queries. `tokenize_for_fts()` generates overlapping CJK 2-grams
   alongside ASCII/alphanumeric tokens, storing them in `l0_utterances_fts` and `l0_screen_fts`
   with zero external C extensions or DLL dependencies.
"""
from __future__ import annotations

import re
import sqlite3
import time
import unicodedata

FTS_SCHEMA_VERSION = '4'

_CJK_CHARS = r'\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff'
_WORD_CHARS = r'0-9A-Za-z_\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f\u1e00-\u1eff'
_CJK_PUNCT = '，。！？；：（）【】《》、' '“”‘’…—·「」『』'
_CJK_SPACED_RE = re.compile(rf'([{_CJK_CHARS}])[ \t]+(?=[{_CJK_CHARS}])')
_CJK_BEFORE_PUNCT_RE = re.compile(rf'([{_CJK_CHARS}])[ \t]+([{re.escape(_CJK_PUNCT)}])')
_PUNCT_BEFORE_CJK_RE = re.compile(rf'([{re.escape(_CJK_PUNCT)}])[ \t]+(?=[{_CJK_CHARS}])')
_PUNCT_BETWEEN_RE = re.compile(rf'([{re.escape(_CJK_PUNCT)}])[ \t]+(?=[{re.escape(_CJK_PUNCT)}])')
_HSPACE_RUN_RE = re.compile(r'[ \t]{2,}')

_TOKEN_RUN_RE = re.compile(rf'[{_CJK_CHARS}]+|[{_WORD_CHARS}]+')
_CJK_ONLY_RE = re.compile(rf'^[{_CJK_CHARS}]+$')

# Screen hits are looked up by rowid only, so their index keeps no second copy of the tokens (it was 28% of the
# database). Deleting rows from such a table needs SQLite 3.43; an older one keeps the copy.
_SCREEN_FTS_CONTENT = ", content='', contentless_delete=1" if sqlite3.sqlite_version_info >= (3, 43) else ''

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS l0_screen_spans (
      span_id          TEXT PRIMARY KEY,
      source_adapter   TEXT NOT NULL,
      device_id        TEXT NOT NULL,
      ingest_batch_id  TEXT REFERENCES ingest_batches(batch_id),
      capture_kind     TEXT NOT NULL CHECK (capture_kind IN ('frame', 'ui_event')),
      start_ms         INTEGER NOT NULL,
      end_ms           INTEGER NOT NULL,
      app_name         TEXT NOT NULL,
      window_title     TEXT NOT NULL,
      domain           TEXT,
      category         TEXT NOT NULL,
      text_source      TEXT,
      text_raw         TEXT NOT NULL DEFAULT '',
      text_clean       TEXT NOT NULL DEFAULT '',
      redacted         INTEGER NOT NULL DEFAULT 0,
      meta_json        TEXT NOT NULL DEFAULT '{}',
      updated_at_ms    INTEGER NOT NULL
    )
    """,
    'CREATE INDEX IF NOT EXISTS idx_l0_screen_time ON l0_screen_spans(device_id, start_ms, end_ms)',
    'CREATE INDEX IF NOT EXISTS idx_l0_screen_app ON l0_screen_spans(app_name, start_ms)',
    'CREATE INDEX IF NOT EXISTS idx_l0_screen_kind ON l0_screen_spans(capture_kind, start_ms)',
    'CREATE INDEX IF NOT EXISTS idx_l0_screen_kind_end ON l0_screen_spans(capture_kind, end_ms DESC)',
    # Time ranges. `redacted` is in it because in the table it lies behind the long texts
    'CREATE INDEX IF NOT EXISTS idx_l0_screen_end ON l0_screen_spans(end_ms, start_ms, redacted)',
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS l0_utterances_fts USING fts5(
      utterance_id UNINDEXED,
      tokens,
      tokenize='unicode61'
    )
    """,
    # span_id and app_name stay empty: they let version 3 of this module write here again after a rollback
    f"""
    CREATE VIRTUAL TABLE IF NOT EXISTS l0_screen_fts USING fts5(
      tokens,
      span_id UNINDEXED,
      app_name UNINDEXED,
      tokenize='unicode61'{_SCREEN_FTS_CONTENT}
    )
    """,
)


def _set_fts_settings(con: sqlite3.Connection) -> None:
    if not has_table(con, 'settings'):
        return
    con.executemany(
        'INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        [
            ('fts_schema_version', FTS_SCHEMA_VERSION),
            ('fts_utterances_ready', '1'),
            ('fts_screen_ready', '1'),
        ],
    )


def ensure_fts_schema(con: sqlite3.Connection, *, _migrate: bool = True) -> None:
    """Create l0_screen_spans and FTS5 tables idempotently without committing caller transactions."""
    for stmt in _SCHEMA_STATEMENTS:
        con.execute(stmt)
    if not _migrate or not has_table(con, 'settings'):
        return
    row = con.execute("SELECT value FROM settings WHERE key = 'fts_schema_version'").fetchone()
    cur_ver = row[0] if row else None
    if cur_ver != FTS_SCHEMA_VERSION:
        has_utt = has_table(con, 'l0_utterances') and (
            con.execute('SELECT 1 FROM l0_utterances LIMIT 1').fetchone() is not None
        )
        has_scr = con.execute('SELECT 1 FROM l0_screen_spans LIMIT 1').fetchone() is not None
        if has_utt or has_scr:
            rebuild_fts(con)
        else:
            started_tx = not con.in_transaction
            if started_tx:
                con.execute('BEGIN IMMEDIATE')
            try:
                _set_fts_settings(con)
                if started_tx:
                    con.commit()
            except BaseException:
                if started_tx and con.in_transaction:
                    con.rollback()
                raise


def fts_is_ready(con: sqlite3.Connection, kind: str) -> bool:
    """Return True only if FTS schema is migrated/ready and the FTS index is populated."""
    if kind == 'utterances':
        flag_key, table = 'fts_utterances_ready', 'l0_utterances_fts'
    elif kind == 'screen':
        flag_key, table = 'fts_screen_ready', 'l0_screen_fts'
    else:
        raise ValueError(f'unknown FTS kind: {kind!r}')
    if not has_table(con, 'settings') or not has_table(con, table):
        return False
    ver = con.execute("SELECT value FROM settings WHERE key = 'fts_schema_version'").fetchone()
    ready = con.execute('SELECT value FROM settings WHERE key = ?', (flag_key,)).fetchone()
    if not ver or ver[0] != FTS_SCHEMA_VERSION or not ready or ready[0] != '1':
        return False
    return con.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() is not None


def is_single_cjk_token(term: str) -> bool:
    """Return True if term is a single CJK/Kana character requiring LIKE fallback verification."""
    return len(term) == 1 and _CJK_ONLY_RE.match(term) is not None


def query_has_unindexed_chars(query: str) -> bool:
    """Return True if normalized query contains letters/digits/symbols our FTS index won't match cleanly."""
    nfkc = unicodedata.normalize('NFKC', query or '')
    for run in _TOKEN_RUN_RE.findall(nfkc):
        if not _CJK_ONLY_RE.match(run) and not any(ch.isalnum() for ch in run):
            return True
    remainder = _TOKEN_RUN_RE.sub('', nfkc)
    for ch in remainder:
        cat = unicodedata.category(ch)
        if (cat and cat[0] in ('L', 'N')) or ch in ('×', '÷'):
            return True
    return False


def has_table(con: sqlite3.Connection, name: str) -> bool:
    """Return True if a table or virtual table exists in sqlite_master."""
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def normalize_cjk_text(text: str) -> str:
    """Remove spurious spaces between CJK characters/punctuation while keeping English spaces & newlines."""
    if not text:
        return ''
    s = text.replace('\r\n', '\n').replace('\r', '\n')
    s = _CJK_SPACED_RE.sub(r'\1', s)
    s = _CJK_BEFORE_PUNCT_RE.sub(r'\1\2', s)
    s = _PUNCT_BETWEEN_RE.sub(r'\1', s)
    s = _PUNCT_BEFORE_CJK_RE.sub(r'\1', s)
    lines = [_HSPACE_RUN_RE.sub(' ', ln).strip() for ln in s.split('\n')]
    return '\n'.join(ln for ln in lines if ln)


def tokenize_for_fts(text: str) -> str:
    """Convert mixed CN/EN text into space-separated CJK bigrams and lowercased ASCII/Latin tokens."""
    if not text:
        return ''
    cleaned = normalize_cjk_text(unicodedata.normalize('NFKC', text))
    if not cleaned:
        return ''
    out: list[str] = []
    for run in _TOKEN_RUN_RE.findall(cleaned):
        if _CJK_ONLY_RE.match(run):
            if len(run) == 1:
                out.append(run)
            else:
                out.extend(run[i : i + 2] for i in range(len(run) - 1))
        elif any(ch.isalnum() for ch in run):
            low = run.lower()
            out.append(low)
            if '_' in low:
                for part in low.split('_'):
                    if len(part) > 1 and any(ch.isalnum() for ch in part):
                        out.append(part)
    return ' '.join(out)


def build_fts_query(query: str) -> tuple[str | None, list[str]]:
    """Build a safe FTS5 MATCH expression and fallback LIKE terms from a user query.

    - CJK/Kana runs of length >= 2 become contiguous FTS5 bigram phrases (`"报 价 单"` -> `'"报价 价单"'`).
    - CJK/Kana runs of length == 1 are kept in `like_terms` only (cannot phrase-match inside multi-char runs).
    - ASCII/Latin runs become quoted prefix FTS5 tokens (`"pay"*`) so prefix queries (`pay` -> `payment`)
      work and FTS5 operators (`AND`, `-`) never break syntax.
    """
    if not query:
        return None, []
    cleaned = normalize_cjk_text(unicodedata.normalize('NFKC', query))
    if not cleaned:
        return None, []
    fts_parts: list[str] = []
    like_terms: list[str] = []
    for run in _TOKEN_RUN_RE.findall(cleaned):
        if _CJK_ONLY_RE.match(run):
            like_terms.append(run)
            if len(run) >= 2:
                bigrams = [run[i : i + 2] for i in range(len(run) - 1)]
                fts_parts.append('"' + ' '.join(bigrams) + '"')
        elif any(ch.isalnum() for ch in run):
            low = run.lower()
            like_terms.append(low)
            fts_parts.append(f'"{low}"*')
    expr = ' '.join(fts_parts) if fts_parts else None
    return expr, like_terms


def upsert_utterance_fts(con: sqlite3.Connection, utterance_id: str, text_clean: str) -> None:
    """Insert or replace one utterance row in l0_utterances_fts (O(log N) via source rowid)."""
    if not has_table(con, 'l0_utterances_fts'):
        return
    src = con.execute('SELECT rowid FROM l0_utterances WHERE utterance_id = ?', (utterance_id,)).fetchone()
    tokens = tokenize_for_fts(text_clean)
    if src is not None:
        rid = int(src[0])
        con.execute('DELETE FROM l0_utterances_fts WHERE rowid = ?', (rid,))
        if tokens:
            con.execute(
                'INSERT INTO l0_utterances_fts (rowid, utterance_id, tokens) VALUES (?, ?, ?)',
                (rid, utterance_id, tokens),
            )
    else:
        con.execute('DELETE FROM l0_utterances_fts WHERE utterance_id = ?', (utterance_id,))
        if tokens:
            con.execute('INSERT INTO l0_utterances_fts (utterance_id, tokens) VALUES (?, ?)', (utterance_id, tokens))


def delete_utterance_fts(con: sqlite3.Connection, utterance_id: str) -> None:
    """Delete one utterance row from l0_utterances_fts (O(log N) via source rowid when present)."""
    if not has_table(con, 'l0_utterances_fts'):
        return
    src = con.execute('SELECT rowid FROM l0_utterances WHERE utterance_id = ?', (utterance_id,)).fetchone()
    if src is not None:
        con.execute('DELETE FROM l0_utterances_fts WHERE rowid = ?', (int(src[0]),))
    else:
        con.execute('DELETE FROM l0_utterances_fts WHERE utterance_id = ?', (utterance_id,))


def _screen_fts_tokens(app_name: str, window_title: str, domain: str | None, text_clean: str) -> str:
    parts = [app_name or '', window_title or '', domain or '', text_clean or '']
    return tokenize_for_fts('\n'.join(p for p in parts if p))


def upsert_screen_fts(
    con: sqlite3.Connection,
    span_id: str,
    app_name: str,
    window_title: str,
    domain: str | None,
    text_clean: str,
) -> None:
    """Insert or replace the index entry of one stored screen span (keyed by its rowid)."""
    if not has_table(con, 'l0_screen_fts'):
        return
    src = con.execute('SELECT rowid FROM l0_screen_spans WHERE span_id = ?', (span_id,)).fetchone()
    if src is None:
        return
    con.execute('DELETE FROM l0_screen_fts WHERE rowid = ?', (src[0],))
    tokens = _screen_fts_tokens(app_name, window_title, domain, text_clean)
    if tokens:
        con.execute('INSERT INTO l0_screen_fts (rowid, tokens) VALUES (?, ?)', (src[0], tokens))


def delete_screen_fts(con: sqlite3.Connection, span_id: str) -> None:
    """Delete the index entry of one screen span; the span itself must still be stored."""
    if has_table(con, 'l0_screen_fts'):
        con.execute(
            'DELETE FROM l0_screen_fts WHERE rowid = (SELECT rowid FROM l0_screen_spans WHERE span_id = ?)', (span_id,)
        )


def rebuild_fts(con: sqlite3.Connection, *, batch_size: int = 1000) -> dict:
    """Rebuild l0_utterances_fts and l0_screen_fts keyed by source rowid inside a single transaction."""
    t0 = int(time.time() * 1000)
    started_tx = not con.in_transaction
    if started_tx:
        con.execute('BEGIN IMMEDIATE')
    utt_count = 0
    scr_count = 0
    try:
        con.execute('DROP TABLE IF EXISTS l0_screen_fts')  # an older version made it with other columns and options
        ensure_fts_schema(con, _migrate=False)
        con.execute('DELETE FROM l0_utterances_fts')
        if has_table(con, 'l0_utterances'):
            cur = con.execute('SELECT rowid, utterance_id, text_clean FROM l0_utterances')
            while True:
                chunk = cur.fetchmany(batch_size)
                if not chunk:
                    break
                rows = []
                for rid, uid, text_clean in chunk:
                    toks = tokenize_for_fts(text_clean or '')
                    if toks:
                        rows.append((rid, uid, toks))
                if rows:
                    con.executemany(
                        'INSERT INTO l0_utterances_fts (rowid, utterance_id, tokens) VALUES (?, ?, ?)',
                        rows,
                    )
                    utt_count += len(rows)

        if has_table(con, 'l0_screen_spans'):
            cur = con.execute(
                'SELECT rowid, app_name, window_title, domain, text_clean FROM l0_screen_spans WHERE redacted = 0'
            )
            while True:
                chunk = cur.fetchmany(batch_size)
                if not chunk:
                    break
                rows = []
                for rid, app_name, window_title, domain, text_clean in chunk:
                    toks = _screen_fts_tokens(app_name, window_title, domain, text_clean or '')
                    if toks:
                        rows.append((rid, toks))
                if rows:
                    con.executemany('INSERT INTO l0_screen_fts (rowid, tokens) VALUES (?, ?)', rows)
                    scr_count += len(rows)

        _set_fts_settings(con)
        if started_tx:
            con.commit()
    except BaseException:
        if started_tx and con.in_transaction:
            con.rollback()
        raise

    return {
        'ok': True,
        'utterances_indexed': utt_count,
        'screen_indexed': scr_count,
        'took_ms': int(time.time() * 1000) - t0,
    }
